"""
Mobile API v2 — everything the phone app and Android Auto need on launch.

  GET  /api/mobile/home                    one round-trip home screen
  GET  /api/mobile/mixes/{key}/tracks      Smart Mix tracks
  GET  /api/mobile/radio                   ?artist= | ?item_id=  instant radio
  GET  /api/mobile/albums/{album_id}/tracks
  GET  /api/mobile/albums/recent           recently added albums
  POST /api/mobile/playback/{start|progress|stop}
                                           report playback → Jellyfin (play counts,
                                           webhook → skip/completion learning)
  GET|POST|DELETE /api/mobile/favorites/{item_id}
                                           read / heart / un-heart a track in Jellyfin
  GET  /api/mobile/art/{item_id}?s=        signed, token-less artwork for Android
                                           Auto (its image loader can't send auth)

Kept separate from routers/mobile.py (v1 browse endpoints) to keep files small.
"""
from __future__ import annotations

import hashlib
import hmac
import json
import re
import logging
import uuid
from datetime import datetime, timedelta
from typing import Optional

import httpx
from fastapi import APIRouter, Depends, HTTPException, Query, Request
from pydantic import BaseModel
from sqlalchemy import func
from sqlalchemy.orm import Session
from starlette.responses import Response

from auth import UserContext, get_current_user
from database import get_db
from services import artwork_cache, jellyfin_http
from services.jellyfin_http import db_call
from routers.mobile import (
    ITEM_ID_RE,
    JELLYFIN_SESSION_GONE,
    MobileTrack,
    _jellydj_base_url,
    _jellyfin_connection,
    _jellyfin_user_tokens,
    _mark_jellyfin_token_dead,
    _stream_url_for_item,
    _try_active_jellyfin_user_token,
    _try_jellyfin_connection,
    artwork_creds,
    playlist_cache,
)

log = logging.getLogger(__name__)
router = APIRouter(prefix="/api/mobile", tags=["mobile-v2"])


# ── Signed artwork ───────────────────────────────────────────────────────────

def _art_secret() -> bytes:
    from auth import _secret_key
    return ("art:" + _secret_key()).encode()


def sign_art(item_id: str) -> str:
    return hmac.new(_art_secret(), item_id.encode(), hashlib.sha256).hexdigest()[:20]


def art_url(base: str, item_id: Optional[str]) -> Optional[str]:
    if not item_id:
        return None
    return f"{base}/api/mobile/art/{item_id}?s={sign_art(item_id)}"


@router.get("/art/{item_id}")
async def signed_art(item_id: str, s: str = "", w: int = Query(512, ge=64, le=1024),
                     db: Session = Depends(get_db)):
    if not hmac.compare_digest(s, sign_art(item_id)):
        raise HTTPException(status_code=403, detail="Bad signature")
    image = await artwork_cache.get_artwork(f"Items/{item_id}", w, lambda: artwork_creds(db))
    if image is None:
        raise HTTPException(status_code=404, detail="No artwork")
    return Response(content=image[0], media_type=image[1],
                    headers={"cache-control": "public, max-age=604800"})


# ── Response models ──────────────────────────────────────────────────────────

class HomeMix(BaseModel):
    key: str
    kind: str
    title: str
    subtitle: str
    track_count: int
    cover_urls: list[str]
    generated_at: Optional[datetime] = None


class HomeAlbum(BaseModel):
    id: str
    name: str
    artist: str
    year: Optional[int] = None
    track_count: int
    image_url: Optional[str] = None


class HomeArtist(BaseModel):
    name: str
    image_url: Optional[str] = None


class HomePlaylist(BaseModel):
    id: str
    name: str
    track_count: int
    image_url: Optional[str] = None


class HomeResponse(BaseModel):
    mixes: list[HomeMix]
    recently_added: list[HomeAlbum]
    jump_back_in: list[HomeAlbum]
    top_artists: list[HomeArtist]
    playlists: list[HomePlaylist]
    generated_at: datetime


# ── Helpers ──────────────────────────────────────────────────────────────────

def _tracks_for(db: Session, item_ids: list[str], base: str) -> list[MobileTrack]:
    from models import LibraryTrack
    if not item_ids:
        return []
    rows = {r.jellyfin_item_id: r for r in db.query(
        LibraryTrack.jellyfin_item_id, LibraryTrack.track_name, LibraryTrack.artist_name,
        LibraryTrack.album_name, LibraryTrack.duration_ticks, LibraryTrack.jellyfin_album_id,
    ).filter(LibraryTrack.jellyfin_item_id.in_(item_ids)).all()}
    out = []
    for iid in item_ids:
        r = rows.get(iid)
        if r is None:
            continue
        out.append(MobileTrack(
            id=iid, title=r.track_name or "Unknown Track", artist=r.artist_name or "Unknown Artist",
            album=r.album_name or "", duration_ms=int((r.duration_ticks or 0) / 10_000),
            stream_url=_stream_url_for_item(base, iid),
            image_url=art_url(base, r.jellyfin_album_id or iid),
        ))
    return out


def _album_rows(db: Session, order_col, since: Optional[datetime], limit: int,
                album_ids: Optional[list[str]] = None):
    from models import LibraryTrack
    q = db.query(
        LibraryTrack.jellyfin_album_id,
        func.max(LibraryTrack.album_name).label("album"),
        func.max(LibraryTrack.album_artist).label("album_artist"),
        func.max(LibraryTrack.artist_name).label("artist"),
        func.max(LibraryTrack.year).label("year"),
        func.count(LibraryTrack.id).label("n"),
        func.max(order_col).label("k"),
    ).filter(LibraryTrack.jellyfin_album_id.isnot(None), LibraryTrack.missing_since.is_(None))
    if since is not None:
        q = q.filter(order_col >= since)
    if album_ids is not None:
        q = q.filter(LibraryTrack.jellyfin_album_id.in_(album_ids))
    return q.group_by(LibraryTrack.jellyfin_album_id).order_by(func.max(order_col).desc()).limit(limit).all()


def _to_album(r, base: str) -> HomeAlbum:
    return HomeAlbum(id=r.jellyfin_album_id, name=r.album or "Unknown Album",
                     artist=r.album_artist or r.artist or "", year=r.year, track_count=r.n,
                     image_url=art_url(base, r.jellyfin_album_id))


def _recent_albums(db: Session, base: str, limit: int = 30) -> list[HomeAlbum]:
    from models import LibraryTrack
    rows = _album_rows(db, LibraryTrack.date_added, datetime.utcnow() - timedelta(days=120), limit)
    return [_to_album(r, base) for r in rows]


def _jump_back_in(db: Session, user_id: str, base: str, limit: int = 20) -> list[HomeAlbum]:
    from models import LibraryTrack, Play
    recent = (
        db.query(LibraryTrack.jellyfin_album_id, func.max(Play.last_played).label("lp"))
        .join(Play, Play.jellyfin_item_id == LibraryTrack.jellyfin_item_id)
        .filter(Play.user_id == user_id, Play.last_played.isnot(None),
                LibraryTrack.jellyfin_album_id.isnot(None))
        .group_by(LibraryTrack.jellyfin_album_id)
        .order_by(func.max(Play.last_played).desc())
        .limit(limit).all()
    )
    ids = [r.jellyfin_album_id for r in recent]
    if not ids:
        return []
    meta = {r.jellyfin_album_id: r for r in _album_rows(db, LibraryTrack.date_added, None,
                                                        len(ids), album_ids=ids)}
    return [_to_album(meta[i], base) for i in ids if i in meta]


def _top_artists(db: Session, user_id: str, base: str, limit: int = 12) -> list[HomeArtist]:
    from models import LibraryTrack
    from services.taste.model import get_model
    artists = get_model(db, user_id).top_artists(limit)
    # One library scan for all of them (lower() can't use the index).
    lowered = func.lower(LibraryTrack.artist_name)
    ids = dict(db.query(lowered, func.min(LibraryTrack.jellyfin_artist_id)).filter(
        lowered.in_([a.name.lower() for a in artists]),
        LibraryTrack.jellyfin_artist_id.isnot(None)).group_by(lowered).all())
    return [HomeArtist(name=a.name, image_url=art_url(base, ids.get(a.name.lower())))
            for a in artists]


async def _playlists(db: Session, user_id: str, base: str) -> list[HomePlaylist]:
    jf, token = await db_call(db, lambda: (
        _try_jellyfin_connection(db), _try_active_jellyfin_user_token(user_id, db)))
    if not jf or not token:
        return []

    async def load() -> list[dict]:
        resp = await jellyfin_http.client().get(
            f"{jf}/Users/{user_id}/Items", headers={"X-Emby-Token": token}, timeout=10.0,
            params={"IncludeItemTypes": "Playlist", "Recursive": "true",
                    "SortBy": "DateCreated", "SortOrder": "Descending",
                    "Fields": "ChildCount"})
        resp.raise_for_status()
        return resp.json().get("Items", [])

    try:
        out = []
        for it in await playlist_cache.get(("home", user_id), load):
            iid = str(it.get("Id") or "")
            has_img = bool((it.get("ImageTags") or {}).get("Primary"))
            out.append(HomePlaylist(id=iid, name=it.get("Name") or "Playlist",
                                    track_count=int(it.get("ChildCount") or 0),
                                    image_url=art_url(base, iid) if has_img else None))
        return out
    except Exception as exc:
        log.info("home: playlist fetch failed: %s", exc)
        return []


# ── Endpoints ────────────────────────────────────────────────────────────────

@router.get("/home", response_model=HomeResponse)
async def home(request: Request, user: UserContext = Depends(get_current_user),
               db: Session = Depends(get_db)):
    base = _jellydj_base_url(request)
    # Building a taste model takes seconds of CPU, so never on the event loop.
    parts = await db_call(db, _home_from_db, db, user.user_id, base)
    return HomeResponse(**parts, playlists=await _playlists(db, user.user_id, base),
                        generated_at=datetime.utcnow())


def _home_from_db(db: Session, user_id: str, base: str) -> dict:
    """Every part of the home screen that comes from JellyDJ's own database."""
    from models import SmartMix
    mixes = db.query(SmartMix).filter_by(user_id=user_id).order_by(SmartMix.position).all()
    if not mixes:
        # First launch: build mixes synchronously so the app never opens empty.
        try:
            from services.taste.mixes import refresh_user
            refresh_user(db, user_id, force=True)
            mixes = db.query(SmartMix).filter_by(user_id=user_id).order_by(SmartMix.position).all()
        except Exception as exc:
            log.error("home: initial mix build failed: %s", exc, exc_info=True)

    from models import LibraryTrack
    from services.taste.mixes import is_visible, visible_mixes
    mixes = visible_mixes(db, user_id).order_by(SmartMix.position).all()
    home_mixes = []
    for m in mixes:
        ids = json.loads(m.item_ids or "[]")
        if not is_visible(m.kind, len(ids)):
            continue
        cover_ids = json.loads(m.cover_item_ids or "[]")
        albums = {r.jellyfin_item_id: r.jellyfin_album_id for r in db.query(
            LibraryTrack.jellyfin_item_id, LibraryTrack.jellyfin_album_id).filter(
            LibraryTrack.jellyfin_item_id.in_(cover_ids)).all()} if cover_ids else {}
        home_mixes.append(HomeMix(
            key=m.mix_key, kind=m.kind, title=m.title, subtitle=m.subtitle,
            track_count=len(ids), generated_at=m.generated_at,
            cover_urls=[u for u in (art_url(base, albums.get(c) or c) for c in cover_ids) if u],
        ))
    return {
        "mixes": home_mixes,
        "recently_added": _recent_albums(db, base),
        "jump_back_in": _jump_back_in(db, user_id, base),
        "top_artists": _top_artists(db, user_id, base),
    }


@router.get("/mixes/{mix_key}/tracks", response_model=list[MobileTrack])
def mix_tracks(mix_key: str, request: Request, user: UserContext = Depends(get_current_user),
               db: Session = Depends(get_db)):
    from services.taste.mixes import visible_mixes
    m = visible_mixes(db, user.user_id).filter_by(mix_key=mix_key).first()
    if m is None:
        raise HTTPException(status_code=404, detail="Mix not found")
    return _tracks_for(db, json.loads(m.item_ids or "[]"), _jellydj_base_url(request))


@router.get("/radio", response_model=list[MobileTrack])
def radio(request: Request, artist: Optional[str] = None, item_id: Optional[str] = None,
          size: int = Query(50, ge=10, le=150), user: UserContext = Depends(get_current_user),
          db: Session = Depends(get_db)):
    if not artist and not item_id:
        raise HTTPException(status_code=400, detail="artist or item_id required")
    from services.taste.mixes import build_radio, log_exposure
    from services.taste.model import get_model
    mix = build_radio(get_model(db, user.user_id), seed_artist=artist, seed_item=item_id, size=size)
    log_exposure(db, user.user_id, mix.item_ids, mix.key, slot="radio")
    return _tracks_for(db, mix.item_ids, _jellydj_base_url(request))


@router.get("/albums/recent", response_model=list[HomeAlbum])
def recent_albums(request: Request, limit: int = Query(50, ge=1, le=200),
                  user: UserContext = Depends(get_current_user), db: Session = Depends(get_db)):
    return _recent_albums(db, _jellydj_base_url(request), limit)


@router.get("/albums/{album_id}/tracks", response_model=list[MobileTrack])
def album_tracks(album_id: str, request: Request, user: UserContext = Depends(get_current_user),
                 db: Session = Depends(get_db)):
    from models import LibraryTrack
    rows = db.query(LibraryTrack.jellyfin_item_id).filter(
        LibraryTrack.jellyfin_album_id == album_id, LibraryTrack.missing_since.is_(None)
    ).order_by(LibraryTrack.disc_number, LibraryTrack.track_number, LibraryTrack.track_name).all()
    return _tracks_for(db, [r[0] for r in rows], _jellydj_base_url(request))


# ── Playback reporting ───────────────────────────────────────────────────────

class PlaybackReport(BaseModel):
    item_id: str
    position_ms: int = 0
    is_paused: bool = False
    context: Optional[str] = None        # e.g. "jellydj:mix:your_mix"
    play_session_id: Optional[str] = None


async def _report(db: Session, user_id: str, path: str, body: dict) -> bool:
    # No Jellyfin token is not a 401: the player would refresh its login every 10 s.
    jf, token = await db_call(db, lambda: (
        _try_jellyfin_connection(db), _try_active_jellyfin_user_token(user_id, db)))
    if not jf or not token:
        return False
    try:
        resp = await jellyfin_http.client().post(f"{jf}{path}", json=body, timeout=8.0,
                                                 headers={"X-Emby-Token": token})
        return resp.status_code in (200, 204)
    except Exception as exc:
        log.info("playback report %s failed: %s", path, exc)
        return False


def _body(r: PlaybackReport) -> dict:
    return {
        "ItemId": r.item_id,
        "PositionTicks": max(0, r.position_ms) * 10_000,
        "IsPaused": r.is_paused,
        "CanSeek": True,
        "PlayMethod": "Transcode",
        "PlaySessionId": r.play_session_id or uuid.uuid4().hex,
        "EventName": "timeupdate",
    }


@router.post("/playback/start")
async def playback_start(r: PlaybackReport, user: UserContext = Depends(get_current_user),
                         db: Session = Depends(get_db)):
    from services.playback_context import set_context
    set_context(user.user_id, r.item_id, r.context)
    ok = await _report(db, user.user_id, "/Sessions/Playing", _body(r))
    return {"ok": ok}


@router.post("/playback/progress")
async def playback_progress(r: PlaybackReport, user: UserContext = Depends(get_current_user),
                            db: Session = Depends(get_db)):
    ok = await _report(db, user.user_id, "/Sessions/Playing/Progress", _body(r))
    return {"ok": ok}


@router.post("/playback/stop")
async def playback_stop(r: PlaybackReport, user: UserContext = Depends(get_current_user),
                        db: Session = Depends(get_db)):
    ok = await _report(db, user.user_id, "/Sessions/Playing/Stopped", _body(r))
    return {"ok": ok}


# ── Favourites (the heart) ───────────────────────────────────────────────────

class FavoriteState(BaseModel):
    item_id: str
    is_favorite: bool


def _check_item_id(item_id: str) -> None:
    # The id goes into a Jellyfin URL; a decoded "?" or "/" must not reach it.
    if not ITEM_ID_RE.fullmatch(item_id):
        raise HTTPException(status_code=400, detail="Not a Jellyfin item id")


def _favorite_paths(user_id: str, item_id: str) -> list[str]:
    # Jellyfin 10.9+ route first, then the per-user route older servers use.
    return [f"/UserFavoriteItems/{item_id}?userId={user_id}", f"/Users/{user_id}/FavoriteItems/{item_id}"]


def _item_paths(user_id: str, item_id: str) -> list[str]:
    return [f"/Users/{user_id}/Items/{item_id}", f"/Items/{item_id}?userId={user_id}"]


async def _jellyfin_as_user(db: Session, user_id: str, method: str, paths: list[str],
                            client: httpx.AsyncClient) -> httpx.Response:
    """
    Call Jellyfin as the user.  Tries each stored Jellyfin token, best first, and
    drops any Jellyfin rejects (as the stream proxy does).  For each token, tries
    the paths in order, moving on when a route doesn't exist on this server.
    """
    base, tokens = await db_call(
        db, lambda: (_jellyfin_connection(db), _jellyfin_user_tokens(user_id, db)))
    for token in tokens:
        resp = None
        for path in paths:
            resp = await client.request(method, f"{base}{path}", headers={"X-Emby-Token": token})
            if resp.status_code not in (404, 405):
                break
        if resp.status_code in (401, 403):
            _mark_jellyfin_token_dead(token)
            log.warning("Favourite: Jellyfin rejected a stored token for user %s; trying the next", user_id[:8])
            continue
        return resp
    # Not 401: the app would answer that by refreshing its JellyDJ token, which can't help.
    raise HTTPException(status_code=JELLYFIN_SESSION_GONE, detail="Jellyfin session expired. Please sign in again.")


def _store_favorite(db: Session, user_id: str, item_id: str, value: bool) -> None:
    """Mirror the heart locally so recommendations use it now, not after the next index run."""
    from models import Play, TrackScore
    from services.taste.model import invalidate
    for model in (Play, TrackScore):
        db.query(model).filter(model.user_id == user_id, model.jellyfin_item_id == item_id) \
            .update({"is_favorite": value}, synchronize_session=False)
    db.commit()
    invalidate(user_id)


def _local_favorite(db: Session, user_id: str, item_id: str) -> bool:
    from models import Play
    row = db.query(Play.is_favorite).filter(Play.user_id == user_id, Play.jellyfin_item_id == item_id).first()
    return bool(row and row[0])


async def get_favorite(db: Session, user_id: str, item_id: str, client: httpx.AsyncClient) -> bool:
    _check_item_id(item_id)
    try:
        resp = await _jellyfin_as_user(db, user_id, "GET", _item_paths(user_id, item_id), client)
    except httpx.HTTPError as exc:
        log.info("Favourite state for %s: Jellyfin unreachable (%s); using stored value", item_id, exc)
        return await db_call(db, _local_favorite, db, user_id, item_id)
    if resp.status_code == 404:
        raise HTTPException(status_code=404, detail="Track not found in Jellyfin")
    if resp.status_code != 200:
        return await db_call(db, _local_favorite, db, user_id, item_id)
    return bool((resp.json().get("UserData") or {}).get("IsFavorite", False))


async def set_favorite(db: Session, user_id: str, item_id: str, value: bool,
                       client: httpx.AsyncClient) -> bool:
    _check_item_id(item_id)
    try:
        resp = await _jellyfin_as_user(db, user_id, "POST" if value else "DELETE",
                                       _favorite_paths(user_id, item_id), client)
    except httpx.HTTPError as exc:
        raise HTTPException(status_code=502, detail="Can't reach Jellyfin") from exc
    if resp.status_code == 404:
        raise HTTPException(status_code=404, detail="Track not found in Jellyfin")
    if resp.status_code not in (200, 204):
        raise HTTPException(status_code=502, detail=f"Jellyfin answered {resp.status_code}")
    try:
        result = bool(resp.json().get("IsFavorite", value))
    except ValueError:
        result = value
    await db_call(db, _store_favorite, db, user_id, item_id, result)
    return result


@router.get("/favorites/{item_id}", response_model=FavoriteState)
async def favorite_state(item_id: str, user: UserContext = Depends(get_current_user),
                         db: Session = Depends(get_db)):
    return FavoriteState(item_id=item_id, is_favorite=await get_favorite(
        db, user.user_id, item_id, jellyfin_http.client()))


@router.post("/favorites/{item_id}", response_model=FavoriteState)
async def add_favorite(item_id: str, user: UserContext = Depends(get_current_user),
                       db: Session = Depends(get_db)):
    return FavoriteState(item_id=item_id, is_favorite=await set_favorite(
        db, user.user_id, item_id, True, jellyfin_http.client()))


@router.delete("/favorites/{item_id}", response_model=FavoriteState)
async def remove_favorite(item_id: str, user: UserContext = Depends(get_current_user),
                          db: Session = Depends(get_db)):
    return FavoriteState(item_id=item_id, is_favorite=await set_favorite(
        db, user.user_id, item_id, False, jellyfin_http.client()))


# ── Voice / search-to-play ───────────────────────────────────────────────────

class VoiceResult(BaseModel):
    title: str
    tracks: list[MobileTrack]


def resolve_voice(db: Session, user_id: str, query: str) -> tuple[str, list[str]]:
    """
    Turn a spoken request ("play Journey", "play some Motown", "play Don't Stop
    Believin'") into a queue: artist → artist radio, album → album, track →
    track radio, genre word → best matching Daily Mix, otherwise Your Mix.
    """
    from models import LibraryTrack, SmartMix
    from services.taste.mixes import build_radio, visible_mixes
    from services.taste.model import get_model, norm_artist

    q = (query or "").strip().lower()
    for prefix in ("play ", "some ", "the music of ", "music by ", "songs by "):
        if q.startswith(prefix):
            q = q[len(prefix):]
    q = q.strip()
    model = get_model(db, user_id)

    def _mix(key: str) -> tuple[str, list[str]]:
        m = db.query(SmartMix).filter_by(user_id=user_id, mix_key=key).first()
        return (m.title, json.loads(m.item_ids or "[]")) if m else ("", [])

    if not q or q in ("music", "something", "anything", "jellydj", "my mix", "your mix"):
        return _mix("your_mix")

    # "daily mix 2" → daily_2 (in-app titles may be genre names like "Soul Mix")
    m_daily = re.match(r"^daily mix (\d+)$", q)
    if m_daily:
        title, ids = _mix(f"daily_{m_daily.group(1)}")
        if ids:
            return title, ids
    # A mix by its exact name, before artist matching: "classic rock mix" or
    # "classic rock" → the Classic Rock Mix ("pop" must not become Iggy Pop radio).
    for row in db.query(SmartMix).filter(SmartMix.user_id == user_id,
                                          SmartMix.mix_key.like("daily_%")).all():
        t = (row.title or "").lower()
        if t and (q == t or f"{q} mix" == t):
            ids = json.loads(row.item_ids or "[]")
            if ids:
                return row.title, ids
    # "christmas", "christmas music", "christmas songs" → the holiday mix, in season
    q_holiday = re.sub(r" (music|songs|mix|playlist)$", "", q).replace("’", "'")
    for row in visible_mixes(db, user_id).filter_by(kind="holiday").all():
        if q_holiday in ((row.title or "").lower(), row.mix_key.split("_", 1)[1].replace("_", " ")):
            ids = json.loads(row.item_ids or "[]")
            if ids:
                return row.title, ids
    for key, words in (("discover_weekly", "discover weekly"), ("on_repeat", "on repeat"),
                       ("rediscover", "rediscover"), ("new_arrivals", "new arrivals")):
        if q == words:
            title, ids = _mix(key)
            if ids:
                return title, ids

    # Artist (exact, then prefix/contains)
    keys = {a.key: a for a in model.artists.values() if not a.key.startswith("~")}
    nq = norm_artist(q)
    hit = keys.get(nq) or next((a for k, a in keys.items() if k.startswith(nq)), None) \
        or next((a for k, a in keys.items() if nq in k), None)
    if hit:
        mix = build_radio(model, seed_artist=hit.name)
        return mix.title, mix.item_ids

    # Album
    album = db.query(LibraryTrack.jellyfin_album_id, LibraryTrack.album_name).filter(
        func.lower(LibraryTrack.album_name) == q, LibraryTrack.missing_since.is_(None)).first()
    if album and album[0]:
        rows = db.query(LibraryTrack.jellyfin_item_id).filter(
            LibraryTrack.jellyfin_album_id == album[0]).order_by(
            LibraryTrack.disc_number, LibraryTrack.track_number).all()
        return album[1], [r[0] for r in rows]

    # Track
    track = db.query(LibraryTrack.jellyfin_item_id).filter(
        func.lower(LibraryTrack.track_name) == q, LibraryTrack.missing_since.is_(None)).first() \
        or db.query(LibraryTrack.jellyfin_item_id).filter(
            func.lower(LibraryTrack.track_name).like(f"{q}%"),
            LibraryTrack.missing_since.is_(None)).first()
    if track:
        mix = build_radio(model, seed_item=track[0])
        return mix.title, mix.item_ids

    # Genre word → matching Daily Mix title
    for m in visible_mixes(db, user_id).all():
        if q in (m.title or "").lower() or q in (m.subtitle or "").lower():
            ids = json.loads(m.item_ids or "[]")
            if ids:
                return m.title, ids

    return _mix("your_mix")


@router.get("/voice", response_model=VoiceResult)
def voice(request: Request, q: str = Query("", max_length=200),
          user: UserContext = Depends(get_current_user), db: Session = Depends(get_db)):
    title, ids = resolve_voice(db, user.user_id, q)
    return VoiceResult(title=title or "Your Mix", tracks=_tracks_for(db, ids, _jellydj_base_url(request)))
