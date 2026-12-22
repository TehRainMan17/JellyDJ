"""
Disk cache for Jellyfin artwork (album covers, playlist covers, user avatars).

One Listen page shows 100+ covers.  Each used to be a fresh Jellyfin request on
every visit; now each image is fetched once and served from disk for a week.

  * Files live next to the database (/config/cache/artwork); override with
    ARTWORK_CACHE_DIR.  Safe to delete at any time.
  * ARTWORK_CACHE_MB caps the size (default 500, 0 disables the disk cache);
    the oldest images are dropped first.
  * Items without artwork are remembered for an hour, so they aren't re-asked.
  * The same image requested twice at once is fetched once, and at most
    MAX_PARALLEL fetches run together, leaving Jellyfin free to stream music.
  * If Jellyfin is down, an expired copy is still served.
"""
from __future__ import annotations

import asyncio
import hashlib
import logging
import os
import tempfile
import time
import weakref
from pathlib import Path
from typing import Awaitable, Callable, Optional

import httpx

from services import jellyfin_http

log = logging.getLogger(__name__)

FRESH_SECS = 7 * 24 * 3600
MISSING_SECS = 3600          # Jellyfin says: no artwork
ERROR_SECS = 30              # Jellyfin unreachable: don't pile on
MAX_PARALLEL = 6
MAX_IMAGE_BYTES = 10 * 1024 * 1024
PRUNE_EVERY = 100            # writes between size checks

Image = tuple[bytes, str]    # (content, media type)


def _default_dir() -> Path:
    override = os.getenv("ARTWORK_CACHE_DIR", "").strip()
    if override:
        return Path(override)
    url = os.getenv("DATABASE_URL", "sqlite:////config/jellydj.db")
    if url.startswith("sqlite:///") and ":memory:" not in url:
        return Path(url[len("sqlite:///"):]).parent / "cache" / "artwork"
    return Path(tempfile.gettempdir()) / "jellydj-artwork"


def _default_max_bytes() -> int:
    try:
        return max(0, int(os.getenv("ARTWORK_CACHE_MB", "") or 500)) * 1024 * 1024
    except ValueError:
        return 500 * 1024 * 1024


cache_dir = _default_dir()
max_bytes = _default_max_bytes()

_missing: dict[str, float] = {}
_inflight: dict[str, asyncio.Task] = {}
_slots: "weakref.WeakKeyDictionary[asyncio.AbstractEventLoop, asyncio.Semaphore]" = \
    weakref.WeakKeyDictionary()
_writes = 0


# ── Disk (runs in worker threads) ────────────────────────────────────────────

def _file(key: str) -> Path:
    return cache_dir / key[:2] / key


def _read(key: str) -> Optional[tuple[Image, bool]]:
    """(image, is_fresh) or None.  File format: media type, newline, bytes."""
    if not max_bytes:
        return None
    try:
        f = _file(key)
        age = time.time() - f.stat().st_mtime
        media_type, content = f.read_bytes().split(b"\n", 1)
        return (content, media_type.decode("ascii")), age < FRESH_SECS
    except (OSError, ValueError):
        return None


def _write(key: str, image: Image) -> None:
    global _writes
    if not max_bytes:
        return
    f = _file(key)
    tmp = None
    try:
        f.parent.mkdir(parents=True, exist_ok=True)
        fd, tmp = tempfile.mkstemp(dir=f.parent, suffix=".tmp")
        with os.fdopen(fd, "wb") as out:
            out.write(image[1].encode("ascii") + b"\n" + image[0])
        os.replace(tmp, f)     # atomic: readers never see half an image
    except (OSError, ValueError) as exc:
        log.info("artwork cache: could not store image: %s", exc)
        if tmp:
            Path(tmp).unlink(missing_ok=True)
        return
    _writes += 1
    if _writes % PRUNE_EVERY == 1:
        prune()


def prune() -> None:
    """Drop the oldest images once over the size cap, down to 90 % of it."""
    files = []
    for f in cache_dir.glob("??/*"):
        try:
            st = f.stat()
            files.append((st.st_mtime, st.st_size, f))
        except OSError:
            pass
    total = sum(size for _, size, _ in files)
    if total <= max_bytes:
        return
    for _, size, f in sorted(files, key=lambda x: x[0]):
        if total <= max_bytes * 0.9:
            break
        try:
            f.unlink()
            total -= size
        except OSError:
            pass


# ── Lookup ───────────────────────────────────────────────────────────────────

async def _fetch(key: str, path: str, width: int, base_url: str, api_key: str) -> Optional[Image]:
    """Ask Jellyfin.  None = no artwork; raises httpx.HTTPError when it can't answer."""
    slots = _slots.setdefault(asyncio.get_running_loop(), asyncio.Semaphore(MAX_PARALLEL))
    async with slots:
        resp = await jellyfin_http.client().get(
            f"{base_url}/{path}/Images/Primary",
            params={"maxWidth": width, "quality": 85},
            headers={"X-Emby-Token": api_key}, timeout=15.0)
    if resp.status_code in (400, 404):
        return None
    resp.raise_for_status()
    media_type = resp.headers.get("content-type", "image/jpeg")
    if resp.status_code != 200 or not media_type.startswith("image/"):
        return None
    image = (resp.content, media_type)
    if len(resp.content) <= MAX_IMAGE_BYTES:
        await asyncio.to_thread(_write, key, image)
    return image


async def get_artwork(path: str, width: int,
                      creds: Callable[[], Awaitable[tuple[str, str]]]) -> Optional[Image]:
    """
    Primary image of a Jellyfin object, or None when there isn't one.

    path:  "Items/<id>" or "Users/<id>" (the caller validates the id)
    creds: awaited only on a cache miss → (base_url, api_key)
    """
    key = hashlib.sha256(f"{path}|{width}".encode()).hexdigest()
    if _missing.get(key, 0) > time.monotonic():
        return None
    hit = await asyncio.to_thread(_read, key)
    if hit and hit[1]:
        return hit[0]

    base_url, api_key = await creds()
    task = _inflight.get(key)
    if task is None:
        task = asyncio.create_task(_fetch(key, path, width, base_url, api_key))
        _inflight[key] = task
        task.add_done_callback(lambda _t: _inflight.pop(key, None))
    try:
        # shield: one visitor leaving must not cancel the fetch for the others.
        image = await asyncio.shield(task)
        retry_in = MISSING_SECS
    except httpx.HTTPError as exc:
        log.info("artwork %s: Jellyfin didn't answer (%s)", path, type(exc).__name__)
        if hit:
            return hit[0]
        image, retry_in = None, ERROR_SECS
    if image is None:
        if len(_missing) > 20000:
            _missing.clear()
        _missing[key] = time.monotonic() + retry_in
    return image
