"""
Push Smart Mixes into Jellyfin as regular playlists so every client
(Symfonium, Finamp, Jellyfin web) sees them too — not only the JellyDJ app.

Jellyfin names are stable ("Daily Mix 1 - Ray") even when the in-app title
changes ("Motown Mix"), so playlists are updated in place instead of piling up.
"""
from __future__ import annotations

import asyncio
import json
import logging
from datetime import datetime

from sqlalchemy.orm import Session

log = logging.getLogger(__name__)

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


async def push_user_mixes(db: Session, user_id: str, only_stale: bool = True) -> int:
    """Write this user's mixes to Jellyfin. Returns playlists written."""
    from models import ManagedUser, SmartMix
    from services.taste.mixes import is_visible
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
    for mix in db.query(SmartMix).filter_by(user_id=user_id).all():
        if only_stale and mix.pushed_at and mix.generated_at and mix.pushed_at >= mix.generated_at:
            continue
        ids = json.loads(mix.item_ids or "[]")
        if not is_visible(mix.kind, len(ids)):
            continue
        name = jellyfin_name(mix.mix_key, username)
        try:
            pid = mix.jellyfin_playlist_id or await _find_playlist(base_url, api_key, name, admin_id)
            if pid:
                ok = await _clear_playlist(base_url, api_key, pid, admin_id)
                if ok is False:
                    pid = None
            if pid:
                await _add_to_playlist(base_url, api_key, pid, ids, admin_id)
            else:
                pid = await _create_playlist(base_url, api_key, name, admin_id, ids)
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
