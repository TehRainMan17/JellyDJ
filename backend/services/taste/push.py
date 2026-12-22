"""
Push Smart Mixes into Jellyfin as regular playlists so every client
(Symfonium, Finamp, Jellyfin web) sees them too — not only the JellyDJ app.

Only a small set is pushed (PUSH_KEYS): this exists so third-party clients get a
couple of great playlists, not a wall of "Daily Mix N" entries. Every mix is
still available in the JellyDJ app and Android Auto. In-season holiday mixes are
pushed too, as one playlist for the whole household (push_user_mixes with
SHARED_USER), and it is removed when the season ends. A previously pushed mix that
is no longer in PUSH_KEYS has its Jellyfin playlist removed.

Jellyfin names are stable ("Daily Mix 1 - Ray") even when the in-app title
changes ("Motown Mix"), so playlists are updated in place instead of piling up.
"""
from __future__ import annotations

import asyncio
import json
import logging
from datetime import datetime

from sqlalchemy.orm import Session

from services.holiday import HOLIDAY_TITLES, active_playlist_holidays

log = logging.getLogger(__name__)

# Mixes mirrored into Jellyfin for other clients (Symfonium, Finamp, web).
PUSH_KEYS = frozenset({"your_mix", "discover_weekly"})


def should_push(mix_key: str) -> bool:
    return mix_key in PUSH_KEYS or mix_key.startswith("holiday_")


STABLE_LABELS = {
    "your_mix": "Your Mix",
    "on_repeat": "On Repeat",
    "rediscover": "Rediscover",
    "discover_weekly": "Discover Weekly",
    "new_arrivals": "New Arrivals",
}


def jellyfin_name(mix_key: str, username: str) -> str:
    if mix_key.startswith("daily_"):
        label = f"Daily Mix {mix_key.split('_', 1)[1]}"
    elif mix_key.startswith("holiday_"):
        slug = mix_key.split("_", 1)[1]
        return f"{HOLIDAY_TITLES.get(slug, slug.title())} Mix"     # one for everybody
    else:
        label = STABLE_LABELS.get(mix_key, mix_key.replace("_", " ").title())
    return f"{label} - {username}"


async def _get_admin_id(base_url: str, api_key: str) -> str | None:
    import httpx
    async with httpx.AsyncClient(timeout=10.0) as client:
        resp = await client.get(f"{base_url}/Users", headers={"X-Emby-Token": api_key})
        if resp.status_code != 200:
            return None
        users = resp.json()
        admin = next((u for u in users if u.get("Policy", {}).get("IsAdministrator")), None)
        return (admin or (users[0] if users else {}) or {}).get("Id")


async def _delete_playlist(base_url: str, api_key: str, playlist_id: str) -> bool:
    import httpx
    try:
        async with httpx.AsyncClient(timeout=10.0) as client:
            r = await client.delete(f"{base_url}/Items/{playlist_id}", headers={"X-Emby-Token": api_key})
            return r.status_code in (200, 204, 404)
    except Exception as exc:
        log.warning("Could not remove Jellyfin playlist %s: %s", playlist_id, exc)
        return False


async def push_user_mixes(db: Session, user_id: str, only_stale: bool = True) -> int:
    """Write this user's mixes to Jellyfin. Returns playlists written."""
    from models import ManagedUser, SmartMix
    from services.taste.mixes import SHARED_USER, is_visible
    from services.playlist_writer import (
        _add_to_playlist, _clear_playlist, _create_playlist, _find_playlist, _jellyfin_creds,
    )
    try:
        base_url, api_key = _jellyfin_creds(db)
    except RuntimeError:
        return 0
    admin_id = await _get_admin_id(base_url, api_key)
    if not admin_id:
        return 0
    user = db.query(ManagedUser).filter_by(jellyfin_user_id=user_id).first()
    username = user.username if user else user_id

    written = 0
    in_season = {f"holiday_{s}" for s in active_playlist_holidays(db)}
    for mix in db.query(SmartMix).filter_by(user_id=user_id).all():
        shared = user_id == SHARED_USER
        if mix.kind == "holiday" and not (shared and mix.mix_key in in_season):
            # Season over, or a per-user copy from v1.10.0: remove the playlist, then the row. On failure keep
            # the row so the next run tries again.
            if not mix.jellyfin_playlist_id or await _delete_playlist(
                    base_url, api_key, mix.jellyfin_playlist_id):
                db.delete(mix)
                db.commit()
            continue
        if not should_push(mix.mix_key):
            if mix.jellyfin_playlist_id:
                await _delete_playlist(base_url, api_key, mix.jellyfin_playlist_id)
                mix.jellyfin_playlist_id = None
                mix.pushed_at = None
                db.commit()
            continue
        if only_stale and mix.pushed_at and mix.generated_at and mix.pushed_at >= mix.generated_at:
            continue
        ids = json.loads(mix.item_ids or "[]")
        if not is_visible(mix.kind, len(ids)):
            continue
        name = jellyfin_name(mix.mix_key, username)
        try:
            pid = mix.jellyfin_playlist_id
            if not pid and not shared:
                # Never adopt a shared mix's playlist by name: "Christmas Mix" could
                # be one somebody made by hand, and adopting it would wipe it.
                pid = await _find_playlist(base_url, api_key, name, admin_id)
            if pid:
                ok = await _clear_playlist(base_url, api_key, pid, admin_id)
                if ok is False:
                    pid = None
            if pid:
                await _add_to_playlist(base_url, api_key, pid, ids, admin_id)
            else:
                pid = await _create_playlist(base_url, api_key, name, admin_id, ids, public=shared)
            if pid:
                mix.jellyfin_playlist_id = pid
                mix.pushed_at = datetime.utcnow()
                db.commit()
                written += 1
            await asyncio.sleep(0.3)
        except Exception as exc:  # keep going for the other mixes
            log.warning("Smart mix push failed for %s/%s: %s", username, mix.mix_key, exc)
            db.rollback()
    return written
