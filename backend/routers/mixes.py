"""
Smart Mixes API (Taste Engine v2).

  GET  /api/mixes                     current user's mixes (metadata)
  GET  /api/mixes/diagnostics         echo-chamber health (self, or ?user_id= for admins)
  GET  /api/mixes/radio               on-demand radio (?artist= or ?item_id=)
  GET  /api/mixes/explain/{item_id}   why the model rates a track the way it does
  POST /api/mixes/refresh             rebuild due mixes (?force=true rebuilds all)
  GET  /api/mixes/{mix_key}           one mix with its tracks
"""
from __future__ import annotations

import json
from typing import Optional

from fastapi import APIRouter, Depends, HTTPException, Query
from sqlalchemy.orm import Session

from auth import UserContext, get_current_user
from database import get_db

router = APIRouter(prefix="/api/mixes", tags=["mixes"])


def _target_user(user: UserContext, user_id: Optional[str]) -> str:
    if user_id and user_id != user.user_id:
        if not user.is_admin:
            raise HTTPException(status_code=403, detail="Admins only")
        return user_id
    return user.user_id


def _cover_urls(db: Session, cover_ids: list[str]) -> list[str]:
    """Relative, signed (token-less) artwork URLs — album art where known."""
    from models import LibraryTrack
    from routers.mobile_home import sign_art
    if not cover_ids:
        return []
    albums = {r.jellyfin_item_id: r.jellyfin_album_id for r in db.query(
        LibraryTrack.jellyfin_item_id, LibraryTrack.jellyfin_album_id).filter(
        LibraryTrack.jellyfin_item_id.in_(cover_ids)).all()}
    out = []
    for c in cover_ids:
        art = albums.get(c) or c
        out.append(f"/api/mobile/art/{art}?s={sign_art(art)}")
    return out


def _mix_meta(m, db: Optional[Session] = None) -> dict:
    ids = json.loads(m.item_ids or "[]")
    covers = json.loads(m.cover_item_ids or "[]")
    return {
        "cover_urls": _cover_urls(db, covers) if db is not None else [],
        "key": m.mix_key,
        "kind": m.kind,
        "title": m.title,
        "subtitle": m.subtitle,
        "description": m.description,
        "track_count": len(ids),
        "cover_item_ids": json.loads(m.cover_item_ids or "[]"),
        "generated_at": m.generated_at,
        "jellyfin_playlist_id": m.jellyfin_playlist_id,
        "position": m.position,
    }


def _track_rows(db: Session, item_ids: list[str]) -> list[dict]:
    from models import LibraryTrack
    if not item_ids:
        return []
    rows = {r.jellyfin_item_id: r for r in db.query(LibraryTrack).filter(
        LibraryTrack.jellyfin_item_id.in_(item_ids)).all()}
    out = []
    for iid in item_ids:
        r = rows.get(iid)
        if r is None:
            continue
        out.append({
            "id": iid,
            "title": r.track_name,
            "artist": r.artist_name,
            "album": r.album_name,
            "album_id": r.jellyfin_album_id,
            "duration_ms": int((r.duration_ticks or 0) / 10_000),
        })
    return out


@router.get("")
def list_mixes(user_id: Optional[str] = None, user: UserContext = Depends(get_current_user),
               db: Session = Depends(get_db)):
    from models import SmartMix
    uid = _target_user(user, user_id)
    from services.taste.mixes import is_visible, visible_mixes
    rows = visible_mixes(db, uid).order_by(SmartMix.position).all()
    metas = [_mix_meta(m, db) for m in rows]
    return [m for m in metas if is_visible(m["kind"], m["track_count"])]


@router.get("/diagnostics")
def mix_diagnostics(user_id: Optional[str] = None, days: int = Query(30, ge=1, le=120),
                    user: UserContext = Depends(get_current_user), db: Session = Depends(get_db)):
    from services.taste.mixes import diagnostics
    from services.taste.model import get_model
    uid = _target_user(user, user_id)
    d = diagnostics(db, uid, days)
    m = get_model(db, uid)
    heard = m.heard()
    d["model"] = {
        "library_tracks": len(m.tracks),
        "heard_tracks": len(heard),
        "liked_tracks": sum(1 for t in heard if t.mean >= 0.65),
        "artists_known": sum(1 for a in m.artists.values() if a.pos > 0),
        "similarity_edges": sum(len(v) for v in m.related.values()) // 2,
        "sessions": len(m.sessions),
    }
    return d


@router.get("/radio")
def radio(artist: Optional[str] = None, item_id: Optional[str] = None,
          size: int = Query(50, ge=10, le=150),
          user: UserContext = Depends(get_current_user), db: Session = Depends(get_db)):
    if not artist and not item_id:
        raise HTTPException(status_code=400, detail="artist or item_id required")
    from services.taste.mixes import build_radio, log_exposure
    from services.taste.model import get_model
    m = get_model(db, user.user_id)
    mix = build_radio(m, seed_artist=artist, seed_item=item_id, size=size)
    log_exposure(db, user.user_id, mix.item_ids, mix.key, slot="radio")
    return {"key": mix.key, "title": mix.title, "subtitle": mix.subtitle,
            "tracks": _track_rows(db, mix.item_ids)}


@router.get("/explain/{item_id}")
def explain(item_id: str, user_id: Optional[str] = None,
            user: UserContext = Depends(get_current_user), db: Session = Depends(get_db)):
    from services.taste.model import get_model
    uid = _target_user(user, user_id)
    m = get_model(db, uid)
    t = m.tracks.get(item_id)
    if t is None:
        raise HTTPException(status_code=404, detail="Track not in library")
    a = m.artists.get(t.artist_key)
    return {
        "track": t.track_name, "artist": t.artist, "album": t.album,
        "preference": round(t.mean, 3), "prior": round(t.prior_mean, 3),
        "positive_evidence": round(t.pos, 2), "negative_evidence": round(t.neg, 2),
        "fatigue": round(t.fatigue, 3), "plays_3d": t.plays_3d, "plays_14d": t.plays_14d,
        "favorite": t.favorite, "excluded": t.excluded, "why": t.why(),
        "artist_preference": round(a.mean, 3) if a else None,
        "artist_genres": a.genres if a else {},
    }


@router.post("/refresh")
async def refresh(force: bool = False, push: bool = True, user_id: Optional[str] = None,
                  user: UserContext = Depends(get_current_user), db: Session = Depends(get_db)):
    from services.taste.mixes import SHARED_USER, refresh_holidays, refresh_user
    from services.taste.push import push_user_mixes
    uid = _target_user(user, user_id)
    from services.jellyfin_http import db_call
    built = await db_call(db, lambda: refresh_holidays(db) + refresh_user(db, uid, force=force))
    pushed = (await push_user_mixes(db, SHARED_USER) + await push_user_mixes(db, uid)) if push else 0
    return {"rebuilt": built, "pushed": pushed}


@router.get("/{mix_key}")
def get_mix(mix_key: str, user_id: Optional[str] = None,
            user: UserContext = Depends(get_current_user), db: Session = Depends(get_db)):
    from services.taste.mixes import visible_mixes
    uid = _target_user(user, user_id)
    m = visible_mixes(db, uid).filter_by(mix_key=mix_key).first()
    if m is None:
        raise HTTPException(status_code=404, detail="Mix not found")
    meta = _mix_meta(m, db)
    meta["tracks"] = _track_rows(db, json.loads(m.item_ids or "[]"))
    return meta
