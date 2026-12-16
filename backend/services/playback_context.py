"""
In-memory registry of *why* a track is playing, for webhook attribution.

The JellyDJ mobile app reports playback to Jellyfin through JellyDJ
(/api/mobile/playback/*).  Jellyfin then fires its normal webhook, which has
no idea whether the play came from "Your Mix" or a search.  The app tells us
the context at start time; we remember it here for a few hours and the
webhook handler stamps it onto the PlaybackEvent as source_context.

Context strings look like "jellydj:mix:your_mix", "jellydj:radio:artist",
"jellydj:album", "jellydj:search".  Anything starting with "jellydj:mix" or
"jellydj:radio" counts as JellyDJ-served for exposure discounting.
"""
from __future__ import annotations

import threading
import time
from typing import Optional

_TTL_SECS = 6 * 3600
_lock = threading.Lock()
_ctx: dict[tuple[str, str], tuple[float, str]] = {}


def _norm(s: str) -> str:
    return (s or "").replace("-", "").lower()


def set_context(user_id: str, item_id: str, context: Optional[str]) -> None:
    if not context:
        return
    now = time.time()
    with _lock:
        _ctx[(_norm(user_id), _norm(item_id))] = (now, context[:120])
        if len(_ctx) > 5000:
            cutoff = now - _TTL_SECS
            for k in [k for k, (ts, _) in _ctx.items() if ts < cutoff]:
                del _ctx[k]


def get_context(user_id: str, item_id: str) -> Optional[str]:
    with _lock:
        v = _ctx.get((_norm(user_id), _norm(item_id)))
    if not v:
        return None
    ts, c = v
    if time.time() - ts > _TTL_SECS:
        return None
    return c


def is_served_context(context: Optional[str]) -> bool:
    return bool(context) and (context.startswith("jellydj:mix") or context.startswith("jellydj:radio"))


def clear() -> None:
    with _lock:
        _ctx.clear()
