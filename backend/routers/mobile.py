from __future__ import annotations

import hashlib
import hmac
import json
import logging
import re
import time
from datetime import datetime, timezone
from typing import Optional

import httpx
from fastapi import APIRouter, Depends, HTTPException, Query, Request
from fastapi.security import HTTPAuthorizationCredentials, HTTPBearer
from jose import JWTError
from pydantic import BaseModel
from sqlalchemy import Float, cast, desc, func
from sqlalchemy.orm import Session
from starlette.background import BackgroundTask
from starlette.responses import Response, StreamingResponse

from auth import UserContext, decode_access_token, get_current_user
from crypto import decrypt
from database import get_db
from services import artwork_cache, jellyfin_http
from services.jellyfin_http import db_call
from services.ttl_cache import TTLCache
from models import AlbumCatalogEntry, ArtistEnrichment, ArtistProfile, CatalogVersion, ConnectionSettings, GenreProfile, LibraryTrack, RefreshToken, TrackScore

log = logging.getLogger(__name__)
router = APIRouter(prefix="/api/mobile", tags=["mobile"])


# ── Stream tickets (web player) ──────────────────────────────────────────────
#
# A browser <audio> / <img> element can't send an Authorization header, so the
# web player asks for a short-lived *stream ticket* and appends it as ?t=...
# to /stream and /image URLs.  A ticket is "<user_id>.<expiry>.<hmac>": it
# names one user, expires after STREAM_TICKET_TTL_SECS, and is accepted ONLY
# by the stream and image proxies (never by any other endpoint), so a ticket
# that leaks into a log can at worst play that user's music until it expires.

STREAM_TICKET_TTL_SECS = 12 * 3600
_optional_bearer = HTTPBearer(auto_error=False)


def _ticket_secret() -> bytes:
    from auth import _secret_key
    return ("stream-ticket:" + _secret_key()).encode()


def _ticket_sig(user_id: str, exp: int) -> str:
    return hmac.new(_ticket_secret(), f"{user_id}.{exp}".encode(), hashlib.sha256).hexdigest()[:32]


def make_stream_ticket(user_id: str, now: Optional[float] = None) -> tuple[str, int]:
    """Return (ticket, expiry unix time) for one user."""
    exp = int((now if now is not None else time.time()) + STREAM_TICKET_TTL_SECS)
    return f"{user_id}.{exp}.{_ticket_sig(user_id, exp)}", exp


def verify_stream_ticket(ticket: str, now: Optional[float] = None) -> Optional[str]:
    """The ticket's user_id if it is genuine and unexpired, else None."""
    try:
        user_id, exp_s, sig = (ticket or "").rsplit(".", 2)
        exp = int(exp_s)
    except ValueError:
        return None
    if not user_id or not hmac.compare_digest(sig, _ticket_sig(user_id, exp)):
        return None
    if exp < (now if now is not None else time.time()):
        return None
    return user_id


def get_stream_user(
    t: Optional[str] = Query(default=None, description="Stream ticket (web player)"),
    credentials: Optional[HTTPAuthorizationCredentials] = Depends(_optional_bearer),
) -> UserContext:
    """
    Auth for the stream/image proxies: a Bearer JWT (the Android app) or a
    stream ticket in ?t= (the web player).  401 when neither is valid, so the
    web player knows to fetch a fresh ticket.
    """
    if credentials is not None:
        try:
            payload = decode_access_token(credentials.credentials)
            if payload.get("user_id") and payload.get("username"):
                return UserContext(user_id=payload["user_id"], username=payload["username"],
                                   is_admin=bool(payload.get("is_admin", False)))
        except JWTError:
            pass
    if t:
        user_id = verify_stream_ticket(t)
        if user_id:
            return UserContext(user_id=user_id, username="", is_admin=False)
    raise HTTPException(status_code=401, detail="Invalid or expired access token",
                        headers={"WWW-Authenticate": "Bearer"})


class StreamTicket(BaseModel):
    ticket: str
    expires_at: int     # unix seconds


@router.post("/stream-ticket", response_model=StreamTicket)
def stream_ticket(user: UserContext = Depends(get_current_user)):
    """Short-lived ticket the web player appends (?t=) to stream and artwork URLs."""
    ticket, exp = make_stream_ticket(user.user_id)
    return StreamTicket(ticket=ticket, expires_at=exp)


class MobileTrack(BaseModel):
    id: str
    title: str
    artist: str
    album: str
    duration_ms: int
    stream_url: str
    image_url: Optional[str] = None


class MobilePlaylist(BaseModel):
    id: str
    name: str
    track_count: int
    cover_image_url: Optional[str] = None


class MobileSearchResponse(BaseModel):
    tracks: list[MobileTrack]


class MobileLibraryTrack(BaseModel):
    id: str
    title: str
    artist: str
    album: str
    duration_ms: int
    stream_url: str
    image_url: Optional[str] = None
    artist_affinity: float = 0.0
    global_popularity: Optional[float] = None
    play_count: int = 0
    bpm: Optional[float] = None
    energy: Optional[float] = None


class MobileLibraryArtist(BaseModel):
    id: str
    name: str
    image_url: Optional[str] = None
    affinity_score: float
    global_popularity: Optional[float] = None
    track_count: int


class MobileLibraryAlbum(BaseModel):
    id: str
    name: str
    artist: str
    image_url: Optional[str] = None
    fallback_image_url: Optional[str] = None
    affinity_score: float
    global_popularity: Optional[float] = None
    track_count: int


class MobileLibraryGenre(BaseModel):
    id: str
    name: str
    affinity_score: float
    track_count: int


class MobileRelatedArtist(BaseModel):
    name: str
    match_score: float


class MobileGenreWeight(BaseModel):
    genre: str
    weight: float


class MobileArtistDetail(BaseModel):
    name: str
    image_url: Optional[str] = None
    affinity_score: float = 0.0
    global_popularity: Optional[float] = None
    trend_direction: Optional[str] = None
    biography: Optional[str] = None
    canonical_genres: list[MobileGenreWeight] = []
    related_artists: list[MobileRelatedArtist] = []


class MobileLibraryYear(BaseModel):
    year: int
    track_count: int


class MobileSmartCollection(BaseModel):
    key: str
    label: str
    description: str
    icon_hint: str


_SMART_COLLECTIONS: list[MobileSmartCollection] = [
    MobileSmartCollection(key="top_played", label="Top Played", description="Your most-played tracks of all time", icon_hint="play_arrow"),
    MobileSmartCollection(key="hidden_gems", label="Hidden Gems", description="High affinity, low global popularity", icon_hint="diamond"),
    MobileSmartCollection(key="high_energy", label="High Energy", description="Maximum energy tracks", icon_hint="bolt"),
    MobileSmartCollection(key="acoustic_chill", label="Acoustic Chill", description="Warm, acoustic, mellow tracks", icon_hint="spa"),
    MobileSmartCollection(key="fast_tempo", label="Fast Tempo", description="Tracks with the highest BPM", icon_hint="speed"),
    MobileSmartCollection(key="rising_artists", label="Rising Artists", description="Tracks by globally trending artists", icon_hint="trending_up"),
]


def _jellyfin_connection(db: Session) -> str:
    row = db.query(ConnectionSettings).filter_by(service="jellyfin").first()
    if not row or not row.base_url:
        raise HTTPException(status_code=503, detail="Jellyfin connection not configured")
    return row.base_url.rstrip("/")


# Jellyfin tokens that Jellyfin has rejected (401) in this process, by hash.
# A token stays stored with its JellyDJ session after Jellyfin revokes it
# (the JellyDJ session deliberately outlives it), so remember which are dead
# and stop handing them out.
_dead_jellyfin_tokens: set[str] = set()


def _token_key(token: str) -> str:
    return hashlib.sha256(token.encode()).hexdigest()


def _mark_jellyfin_token_dead(token: str) -> None:
    if len(_dead_jellyfin_tokens) > 5000:
        _dead_jellyfin_tokens.clear()
    _dead_jellyfin_tokens.add(_token_key(token))


def _jellyfin_user_tokens(user_id: str, db: Session) -> list[str]:
    """The user's stored Jellyfin tokens, best first, minus known-dead ones.

    Newest LOGIN first: when logins shared one Jellyfin DeviceId, each login
    revoked the previous token, so only the newest one works.  (Ordering by
    last_used_at picked whichever session refreshed most recently — usually
    the phone — even when its token was long dead; a fresh login, with
    last_used_at NULL, sorted last and was never used.)
    """
    now = datetime.now(timezone.utc)
    rows = (
        db.query(RefreshToken)
        .filter(RefreshToken.user_id == user_id)
        .order_by(RefreshToken.created_at.desc(), RefreshToken.id.desc())
        .all()
    )
    tokens: list[str] = []
    for row in rows:
        expires = row.expires_at
        if expires.tzinfo is None:
            expires = expires.replace(tzinfo=timezone.utc)
        if now > expires:
            continue
        try:
            token = decrypt(row.jellyfin_token)
        except Exception:
            continue
        if token not in tokens and _token_key(token) not in _dead_jellyfin_tokens:
            tokens.append(token)
    return tokens


def _active_jellyfin_user_token(user_id: str, db: Session) -> str:
    tokens = _jellyfin_user_tokens(user_id, db)
    if tokens:
        return tokens[0]
    raise HTTPException(status_code=401, detail="No active Jellyfin session found. Please sign in again.")


def _jellyfin_session(user_id: str, db: Session) -> tuple[str, str]:
    """(base URL, the user's Jellyfin token); raises HTTPException if either is missing."""
    return _jellyfin_connection(db), _active_jellyfin_user_token(user_id, db)


def _try_jellyfin_connection(db: Session) -> Optional[str]:
    try:
        return _jellyfin_connection(db)
    except HTTPException as exc:
        if exc.status_code == 503:
            log.info("Mobile library: Jellyfin base URL not configured; returning DB-only browse data")
            return None
        raise


def _try_active_jellyfin_user_token(user_id: str, db: Session) -> Optional[str]:
    try:
        return _active_jellyfin_user_token(user_id, db)
    except HTTPException as exc:
        if exc.status_code == 401:
            log.info("Mobile library: no active Jellyfin user token for user_id=%s; returning DB-only browse data", user_id)
            return None
        raise


def _jellydj_base_url(request: Request) -> str:
    base = str(request.base_url).rstrip("/")
    proto = (request.headers.get("x-forwarded-proto") or "").split(",")[0].strip().lower()
    if proto in ("http", "https") and base.startswith(("http://", "https://")):
        base = proto + base[base.index("://"):]
    return base


def _stream_url_for_item(jellydj_base: str, item_id: str) -> str:
    return f"{jellydj_base}/api/mobile/stream/{item_id}"


def _image_url_for_item(jellydj_base: str, item_id: str) -> str:
    return f"{jellydj_base}/api/mobile/image/{item_id}"


def _track_from_jellyfin(item: dict, jellydj_base: str) -> MobileTrack:
    item_id = str(item.get("Id") or "")
    title = item.get("Name") or "Unknown Track"
    artists = item.get("Artists") or []
    artist = artists[0] if artists else (item.get("ArtistItems") or [{"Name": "Unknown Artist"}])[0].get("Name", "Unknown Artist")
    album = item.get("Album") or "Unknown Album"
    runtime_ticks = int(item.get("RunTimeTicks") or 0)
    duration_ms = int(runtime_ticks / 10_000)

    return MobileTrack(
        id=item_id,
        title=title,
        artist=artist,
        album=album,
        duration_ms=duration_ms,
        stream_url=_stream_url_for_item(jellydj_base, item_id),
        image_url=_image_url_for_item(jellydj_base, item_id),
    )


def _ensure_jellyfin_ok(resp: httpx.Response, action: str) -> None:
    if resp.status_code == 200:
        return
    if resp.status_code in (401, 403):
        raise HTTPException(status_code=401, detail="Jellyfin session expired. Please sign in again.")
    if resp.status_code == 404:
        raise HTTPException(status_code=502, detail=f"Jellyfin resource not found while trying to {action}")
    raise HTTPException(status_code=502, detail=f"Could not {action} from Jellyfin")


def _build_library_track(r, jellydj_base: Optional[str]) -> MobileLibraryTrack:
    return MobileLibraryTrack(
        id=r.jellyfin_item_id,
        title=r.track_name or "Unknown Track",
        artist=r.artist_name or "Unknown Artist",
        album=r.album_name or "Unknown Album",
        duration_ms=int((r.duration_ticks or 0) / 10_000),
        stream_url=_stream_url_for_item(jellydj_base, r.jellyfin_item_id) if jellydj_base else "",
        image_url=_image_url_for_item(jellydj_base, r.jellyfin_item_id) if jellydj_base else None,
        artist_affinity=float(r.artist_affinity or 0.0),
        global_popularity=float(r.global_popularity) if r.global_popularity is not None else None,
        play_count=int(r.play_count or 0),
        bpm=float(r.bpm) if r.bpm is not None else None,
        energy=float(r.energy) if r.energy is not None else None,
    )


# Containers ExoPlayer plays natively. These are served as the original file
# (static stream): it has a Content-Length and honours Range requests, so the
# app knows the duration and can seek. Anything else is transcoded to MP3,
# which streams without a length (no seeking), so it is the last resort.
DIRECT_PLAY_CONTAINERS = frozenset({
    "mp3", "flac", "aac", "m4a", "m4b", "mp4", "ogg", "oga", "opus", "webm", "webma", "wav", "mka",
})

_container_cache: dict[str, str] = {}


async def _item_container(base_url: str, token: str, user_id: str, item_id: str) -> str:
    """Audio container of a Jellyfin item ("flac", "mp3", …), cached; "" if unknown."""
    if item_id in _container_cache:
        return _container_cache[item_id]
    container = ""
    try:
        r = await jellyfin_http.client().get(f"{base_url}/Users/{user_id}/Items/{item_id}",
                                             headers={"X-Emby-Token": token}, timeout=8.0)
        if r.status_code == 200:
            container = (r.json().get("Container") or "").lower()
    except Exception:
        container = ""
    if container:
        if len(_container_cache) > 20000:
            _container_cache.clear()
        _container_cache[item_id] = container
    return container


def _upstream_stream_url(base_url: str, item_id: str, user_id: str, container: str) -> str:
    """Original file when the phone can play it (seekable); MP3 transcode otherwise."""
    parts = {p.strip() for p in container.split(",") if p.strip()}
    if parts and parts & DIRECT_PLAY_CONTAINERS:
        return f"{base_url}/Audio/{item_id}/stream?static=true"
    return (
        f"{base_url}/Audio/{item_id}/universal"
        f"?UserId={user_id}&DeviceId=JellyDJMobileAndroid"
        "&Container=opus,webm,mp3,aac,m4a,m4b,flac,wav,ogg,webma"
        "&TranscodingContainer=mp3&TranscodingProtocol=http&AudioCodec=mp3&MaxStreamingBitrate=320000"
    )


# Stream answer when no stored Jellyfin token works.  Not 401: that means "your
# JellyDJ token expired" and makes the app refresh it, which can't help here.
# The app reads 403 from a stream as "sign in again".
JELLYFIN_SESSION_GONE = 403


@router.get("/stream/{item_id}")
async def stream_track(
    item_id: str,
    request: Request,
    user: UserContext = Depends(get_stream_user),
    db: Session = Depends(get_db),
):
    base_url, tokens = await db_call(
        db, lambda: (_jellyfin_connection(db), _jellyfin_user_tokens(user.user_id, db)))
    if not tokens:
        raise HTTPException(status_code=JELLYFIN_SESSION_GONE, detail="Jellyfin session expired. Please sign in again.")

    client = jellyfin_http.client()
    # The read timeout only runs while waiting for Jellyfin, not while paused.
    timeout = httpx.Timeout(connect=10.0, read=60.0, write=10.0, pool=10.0)
    resp = None
    # Try each stored Jellyfin token: one Jellyfin has revoked answers 401,
    # and a working one may be stored with another of the user's sessions.
    for jellyfin_token in tokens:
        upstream_headers: dict[str, str] = {"X-Emby-Token": jellyfin_token}
        if range_val := request.headers.get("range"):
            upstream_headers["Range"] = range_val

        container = await _item_container(base_url, jellyfin_token, user.user_id, item_id)
        jellyfin_url = _upstream_stream_url(base_url, item_id, user.user_id, container)
        req = client.build_request("GET", jellyfin_url, headers=upstream_headers, timeout=timeout)
        try:
            resp = await client.send(req, stream=True, follow_redirects=True)
        except httpx.HTTPError as exc:
            log.warning("Stream %s: can't reach Jellyfin (%s)", item_id, type(exc).__name__)
            raise HTTPException(status_code=502, detail="Can't reach Jellyfin") from exc
        if resp.status_code not in (401, 403):
            break
        await resp.aclose()
        _mark_jellyfin_token_dead(jellyfin_token)
        log.warning("Stream %s: Jellyfin rejected a stored token for user %s; trying the next",
                    item_id, user.user_id[:8])
    else:
        raise HTTPException(status_code=JELLYFIN_SESSION_GONE, detail="Jellyfin session expired. Please sign in again.")

    forward: dict[str, str] = {}
    for h in ("content-type", "content-length", "content-range"):
        if v := resp.headers.get(h):
            forward[h] = v
    if resp.headers.get("accept-ranges") or resp.status_code == 206:
        forward["accept-ranges"] = "bytes"

    async def _body():
        try:
            async for chunk in resp.aiter_bytes(chunk_size=65536):
                yield chunk
        finally:
            await resp.aclose()

    return StreamingResponse(
        _body(),
        status_code=resp.status_code,
        headers=forward,
        # Covers a listener who leaves before the body starts; closing twice is fine.
        background=BackgroundTask(resp.aclose),
    )


ITEM_ID_RE = re.compile(r"[0-9a-fA-F-]{32,36}")


async def artwork_creds(db: Session) -> tuple[str, str]:
    """Server credentials for the artwork cache (covers are the same for every user)."""
    from services.jellyfin_client import get_jellyfin_creds
    try:
        return await db_call(db, get_jellyfin_creds, db)
    except RuntimeError:
        raise HTTPException(status_code=503, detail="Jellyfin not configured")


@router.get("/image/{item_id}")
async def proxy_image(
    item_id: str,
    user: UserContext = Depends(get_stream_user),
    db: Session = Depends(get_db),
):
    # The id goes into a Jellyfin URL; a decoded "?" or "/" must not reach it.
    image = None
    if ITEM_ID_RE.fullmatch(item_id):
        image = await artwork_cache.get_artwork(f"Items/{item_id}", 512, lambda: artwork_creds(db))
    if image is None:
        raise HTTPException(status_code=404, detail="Image not found")

    return Response(
        content=image[0],
        media_type=image[1],
        headers={"cache-control": "max-age=86400"},
    )


@router.get("/library/recent", response_model=list[MobileTrack])
async def recent_tracks(
    request: Request,
    limit: int = Query(default=100, ge=1, le=500),
    user: UserContext = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    base_url, jellyfin_token = await db_call(db, _jellyfin_session, user.user_id, db)
    jellydj_base = _jellydj_base_url(request)

    params = {
        "IncludeItemTypes": "Audio",
        "IsPlayed": "true",
        "Recursive": "true",
        "SortBy": "DatePlayed",
        "SortOrder": "Descending",
        "Fields": "RunTimeTicks,Album,Artists",
        "Limit": str(limit),
    }

    resp = await jellyfin_http.client().get(
        f"{base_url}/Users/{user.user_id}/Items",
        headers={"X-Emby-Token": jellyfin_token},
        params=params,
        timeout=20.0,
    )

    _ensure_jellyfin_ok(resp, "load Jellyfin library")

    items = resp.json().get("Items", [])
    return [_track_from_jellyfin(item, jellydj_base) for item in items]


@router.get("/search", response_model=MobileSearchResponse)
async def search_tracks(
    request: Request,
    q: str = Query(min_length=1, max_length=120),
    limit: int = Query(default=50, ge=1, le=200),
    user: UserContext = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    base_url, jellyfin_token = await db_call(db, _jellyfin_session, user.user_id, db)
    jellydj_base = _jellydj_base_url(request)

    params = {
        "IncludeItemTypes": "Audio",
        "Recursive": "true",
        "SearchTerm": q,
        "Fields": "RunTimeTicks,Album,Artists",
        "Limit": str(limit),
    }

    resp = await jellyfin_http.client().get(
        f"{base_url}/Users/{user.user_id}/Items",
        headers={"X-Emby-Token": jellyfin_token},
        params=params,
        timeout=20.0,
    )

    _ensure_jellyfin_ok(resp, "search Jellyfin library")

    items = resp.json().get("Items", [])
    tracks = [_track_from_jellyfin(item, jellydj_base) for item in items]
    # Jellyfin's song search matches titles only, so "Supremes" found nothing.
    # Top up with songs whose artist or album matches, from the local index.
    if len(tracks) < limit:
        tracks += await db_call(db, _library_matches, db, q, limit - len(tracks),
                                {t.id for t in tracks}, jellydj_base)
    return MobileSearchResponse(tracks=tracks)


def _library_matches(db: Session, q: str, limit: int, exclude: set[str],
                     jellydj_base: str) -> list[MobileTrack]:
    """
    Library tracks whose artist, album artist or album name contains `q`
    (case-insensitive), in album order.  Supplements Jellyfin's title-only
    song search.  LIKE wildcards in `q` are escaped so they match literally.
    """
    term = q.strip()
    if len(term) < 2 or limit <= 0:
        return []
    esc = term.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")
    pat = f"%{esc.lower()}%"
    rows = (
        db.query(LibraryTrack.jellyfin_item_id, LibraryTrack.track_name, LibraryTrack.artist_name,
                 LibraryTrack.album_name, LibraryTrack.duration_ticks, LibraryTrack.jellyfin_album_id)
        .filter(LibraryTrack.missing_since.is_(None))
        .filter(
            func.lower(LibraryTrack.artist_name).like(pat, escape="\\")
            | func.lower(LibraryTrack.album_artist).like(pat, escape="\\")
            | func.lower(LibraryTrack.album_name).like(pat, escape="\\")
        )
        .order_by(LibraryTrack.artist_name, LibraryTrack.album_name,
                  LibraryTrack.disc_number, LibraryTrack.track_number)
        .limit(limit + len(exclude))
        .all()
    )
    out: list[MobileTrack] = []
    for r in rows:
        if r.jellyfin_item_id in exclude:
            continue
        out.append(MobileTrack(
            id=r.jellyfin_item_id, title=r.track_name or "Unknown Track",
            artist=r.artist_name or "Unknown Artist", album=r.album_name or "",
            duration_ms=int((r.duration_ticks or 0) / 10_000),
            stream_url=_stream_url_for_item(jellydj_base, r.jellyfin_item_id),
            image_url=_image_url_for_item(jellydj_base, r.jellyfin_album_id or r.jellyfin_item_id),
        ))
        if len(out) >= limit:
            break
    return out


# Playlist lists and contents, per user (Jellyfin decides what each user may see).
# Short, so an edit in Jellyfin shows up within a minute.
playlist_cache = TTLCache(ttl=60)


@router.get("/playlists", response_model=list[MobilePlaylist])
async def playlists(
    request: Request,
    user: UserContext = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    base_url, jellyfin_token = await db_call(db, _jellyfin_session, user.user_id, db)
    jellydj_base = _jellydj_base_url(request)

    params = {
        "IncludeItemTypes": "Playlist",
        "Recursive": "true",
        "SortBy": "SortName",
        "SortOrder": "Ascending",
    }

    resp = await jellyfin_http.client().get(
        f"{base_url}/Users/{user.user_id}/Items",
        headers={"X-Emby-Token": jellyfin_token},
        params=params,
        timeout=20.0,
    )

    _ensure_jellyfin_ok(resp, "load playlists")

    out: list[MobilePlaylist] = []
    for item in resp.json().get("Items", []):
        item_id = str(item.get("Id") or "")
        has_image = bool(item.get("ImageTags", {}).get("Primary"))
        cover_url = _image_url_for_item(jellydj_base, item_id) if has_image else None
        out.append(
            MobilePlaylist(
                id=item_id,
                name=item.get("Name") or "Playlist",
                track_count=int(item.get("ChildCount") or 0),
                cover_image_url=cover_url,
            )
        )
    return out


@router.get("/top-tracks", response_model=list[MobileTrack])
async def top_tracks(
    request: Request,
    limit: int = Query(default=20, ge=1, le=50),
    user: UserContext = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    base_url, jellyfin_token = await db_call(db, _jellyfin_session, user.user_id, db)
    jellydj_base = _jellydj_base_url(request)

    top_ids = await db_call(db, lambda: [r[0] for r in (
        db.query(TrackScore.jellyfin_item_id)
        .filter(TrackScore.user_id == user.user_id, TrackScore.play_count > 0)
        .order_by(TrackScore.play_count.desc())
        .limit(limit)
    )])

    if not top_ids:
        return []

    item_ids = ",".join(top_ids)
    resp = await jellyfin_http.client().get(
        f"{base_url}/Users/{user.user_id}/Items",
        headers={"X-Emby-Token": jellyfin_token},
        params={"Ids": item_ids, "Fields": "RunTimeTicks,Album,Artists"},
        timeout=20.0,
    )

    _ensure_jellyfin_ok(resp, "load top tracks")

    items_by_id = {str(i.get("Id")): i for i in resp.json().get("Items", [])}
    result = []
    for item_id in top_ids:
        item = items_by_id.get(item_id)
        if item:
            result.append(_track_from_jellyfin(item, jellydj_base))
    return result


@router.get("/playlists/{playlist_id}/tracks", response_model=list[MobileTrack])
async def playlist_tracks(
    playlist_id: str,
    request: Request,
    user: UserContext = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    base_url, jellyfin_token = await db_call(db, _jellyfin_session, user.user_id, db)
    jellydj_base = _jellydj_base_url(request)

    async def load() -> list[dict]:
        resp = await jellyfin_http.client().get(
            f"{base_url}/Playlists/{playlist_id}/Items",
            headers={"X-Emby-Token": jellyfin_token},
            params={"UserId": user.user_id, "Fields": "RunTimeTicks,Album,Artists"},
            timeout=20.0,
        )
        _ensure_jellyfin_ok(resp, "load playlist tracks")
        return resp.json().get("Items", [])

    items = await playlist_cache.get(("tracks", user.user_id, playlist_id), load)
    return [_track_from_jellyfin(item, jellydj_base) for item in items]


@router.get("/library/artists", response_model=list[MobileLibraryArtist])
def library_artists(
    request: Request,
    q: Optional[str] = Query(default=None, min_length=1, max_length=120),
    limit: int = Query(default=200, ge=1, le=1000),
    user: UserContext = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    jellydj_base = _jellydj_base_url(request)

    lib_q = db.query(
        LibraryTrack.artist_name.label("artist_name"),
        func.max(LibraryTrack.jellyfin_artist_id).label("jellyfin_artist_id"),
        func.max(LibraryTrack.jellyfin_item_id).label("fallback_item_id"),
        func.count(LibraryTrack.jellyfin_item_id).label("lib_track_count"),
    ).filter(
        LibraryTrack.artist_name.isnot(None),
        LibraryTrack.artist_name != "",
        LibraryTrack.missing_since.is_(None),
    )
    if q:
        lib_q = lib_q.filter(LibraryTrack.artist_name.ilike(f"%{q}%"))
    lib_rows = lib_q.group_by(LibraryTrack.artist_name).all()
    if not lib_rows:
        return []

    artist_names = [r.artist_name for r in lib_rows]
    profile_rows = db.query(
        ArtistProfile.artist_name,
        cast(ArtistProfile.affinity_score, Float).label("affinity_score"),
    ).filter(
        ArtistProfile.user_id == user.user_id,
        ArtistProfile.artist_name.in_(artist_names),
    ).all()
    affinity_map = {r.artist_name: float(r.affinity_score or 0.0) for r in profile_rows}

    counts_rows = (
        db.query(
            TrackScore.artist_name,
            func.count(TrackScore.jellyfin_item_id).label("track_count"),
            func.avg(TrackScore.global_popularity).label("global_popularity"),
        )
        .filter(
            TrackScore.user_id == user.user_id,
            TrackScore.artist_name.in_(artist_names),
        )
        .group_by(TrackScore.artist_name)
        .all()
    )
    counts_map = {
        r.artist_name: {"track_count": int(r.track_count or 0), "global_popularity": r.global_popularity}
        for r in counts_rows
    }

    results = [
        MobileLibraryArtist(
            id=lr.artist_name,
            name=lr.artist_name,
            image_url=(
                _image_url_for_item(jellydj_base, lr.jellyfin_artist_id)
                if lr.jellyfin_artist_id
                else (
                    _image_url_for_item(jellydj_base, lr.fallback_item_id)
                    if lr.fallback_item_id
                    else None
                )
            ),
            affinity_score=affinity_map.get(lr.artist_name, 0.0),
            global_popularity=(
                float(counts_map[lr.artist_name]["global_popularity"])
                if counts_map.get(lr.artist_name, {}).get("global_popularity") is not None
                else None
            ),
            track_count=max(
                int(lr.lib_track_count or 0),
                counts_map.get(lr.artist_name, {}).get("track_count", 0),
            ),
        )
        for lr in lib_rows
    ]
    results.sort(key=lambda x: x.affinity_score, reverse=True)
    return results[:limit]


@router.get("/library/albums", response_model=list[MobileLibraryAlbum])
def library_albums(
    request: Request,
    q: Optional[str] = Query(default=None, min_length=1, max_length=120),
    artist: Optional[str] = Query(default=None),
    sort: str = Query(default="affinity"),
    limit: int = Query(default=200, ge=1, le=1000),
    user: UserContext = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    jellydj_base = _jellydj_base_url(request)

    # Use the pre-built catalog when available — it dedups tracks that share the
    # same logical album but have different jellyfin_album_ids (Jellyfin metadata
    # inconsistency), preventing the same album from appearing multiple times.
    catalog_entries = db.query(AlbumCatalogEntry)
    if q:
        catalog_entries = catalog_entries.filter(AlbumCatalogEntry.display_album.ilike(f"%{q}%"))
    if artist:
        catalog_entries = catalog_entries.filter(AlbumCatalogEntry.display_artist.ilike(f"%{artist}%"))
    catalog_rows = catalog_entries.all()

    if not catalog_rows:
        # Catalog not built yet — fall back to the raw LibraryTrack query (no dedup).
        return _library_albums_fallback(q, artist, sort, limit, user, db, jellydj_base)

    # Gather all track IDs across all catalog entries so we can fetch scores in one query.
    all_track_ids: list[str] = []
    entry_track_ids: dict[str, list[str]] = {}
    for ce in catalog_rows:
        try:
            tids = json.loads(ce.track_ids or "[]")
        except (ValueError, TypeError):
            tids = []
        entry_track_ids[ce.canonical_key] = tids
        all_track_ids.extend(tids)

    # Single score query for all relevant tracks — 2 queries total regardless of album count.
    score_rows = (
        db.query(
            TrackScore.jellyfin_item_id,
            cast(TrackScore.artist_affinity, Float).label("affinity"),
            TrackScore.global_popularity,
            TrackScore.last_played,
        )
        .filter(
            TrackScore.user_id == user.user_id,
            TrackScore.jellyfin_item_id.in_(all_track_ids),
        )
        .all()
    ) if all_track_ids else []

    score_by_id: dict[str, dict] = {
        r.jellyfin_item_id: {
            "affinity": float(r.affinity or 0.0),
            "popularity": float(r.global_popularity) if r.global_popularity is not None else None,
            "last_played": r.last_played,
        }
        for r in score_rows
    }

    from datetime import datetime as _dt
    # Build albums and keep a parallel list of max_last_played for "recent" sort.
    albums: list[MobileLibraryAlbum] = []
    last_played_per_album: list[Optional[_dt]] = []

    for ce in catalog_rows:
        tids = entry_track_ids.get(ce.canonical_key, [])
        scores = [score_by_id[t] for t in tids if t in score_by_id]

        affinity = sum(s["affinity"] for s in scores) / len(scores) if scores else 0.0
        pop_vals = [s["popularity"] for s in scores if s["popularity"] is not None]
        popularity = sum(pop_vals) / len(pop_vals) if pop_vals else ce.avg_popularity
        lp_vals = [s["last_played"] for s in scores if s["last_played"] is not None]
        max_last_played = max(lp_vals) if lp_vals else None

        try:
            album_ids: list[str] = json.loads(ce.jellyfin_album_ids or "[]")
        except (ValueError, TypeError):
            album_ids = []

        primary_album_id = next((aid for aid in album_ids if aid), None)

        albums.append(MobileLibraryAlbum(
            id=primary_album_id or ce.canonical_key,
            name=ce.display_album,
            artist=ce.display_artist,
            image_url=(
                _image_url_for_item(jellydj_base, primary_album_id)
                if primary_album_id else None
            ),
            affinity_score=affinity,
            global_popularity=popularity,
            track_count=ce.track_count,
        ))
        last_played_per_album.append(max_last_played)

    if sort == "recent":
        paired = sorted(
            zip(albums, last_played_per_album),
            key=lambda x: x[1] or _dt.min,
            reverse=True,
        )
        albums = [a for a, _ in paired]
    elif sort == "popular":
        albums.sort(key=lambda a: a.global_popularity or 0.0, reverse=True)
    else:
        albums.sort(key=lambda a: a.affinity_score, reverse=True)

    return albums[:limit]


def _library_albums_fallback(q, artist, sort, limit, user, db, jellydj_base: Optional[str]):
    """Original LibraryTrack-based query used when catalog hasn't been built yet."""
    lib_q = db.query(
        LibraryTrack.album_name.label("album_name"),
        LibraryTrack.jellyfin_album_id.label("jellyfin_album_id"),
        func.min(LibraryTrack.artist_name).label("primary_artist"),
        func.count(func.distinct(LibraryTrack.artist_name)).label("distinct_artists"),
        func.count(LibraryTrack.jellyfin_item_id).label("lib_track_count"),
    ).filter(
        LibraryTrack.album_name.isnot(None),
        LibraryTrack.album_name != "",
        LibraryTrack.artist_name.isnot(None),
        LibraryTrack.artist_name != "",
        LibraryTrack.missing_since.is_(None),
    )
    if q:
        lib_q = lib_q.filter(LibraryTrack.album_name.ilike(f"%{q}%"))
    if artist:
        lib_q = lib_q.filter(LibraryTrack.artist_name == artist)
    lib_rows = lib_q.group_by(LibraryTrack.album_name, LibraryTrack.jellyfin_album_id).all()
    if not lib_rows:
        return []

    album_names = [r.album_name for r in lib_rows]
    score_rows = (
        db.query(
            TrackScore.album_name,
            func.avg(cast(TrackScore.artist_affinity, Float)).label("affinity_score"),
            func.avg(TrackScore.global_popularity).label("global_popularity"),
            func.count(TrackScore.jellyfin_item_id).label("score_track_count"),
            func.max(TrackScore.last_played).label("max_last_played"),
        )
        .filter(TrackScore.user_id == user.user_id, TrackScore.album_name.in_(album_names))
        .group_by(TrackScore.album_name)
        .all()
    )
    score_map = {
        r.album_name: {
            "affinity_score": float(r.affinity_score or 0.0),
            "global_popularity": float(r.global_popularity) if r.global_popularity is not None else None,
            "score_track_count": int(r.score_track_count or 0),
            "max_last_played": r.max_last_played,
        }
        for r in score_rows
    }
    albums = [
        MobileLibraryAlbum(
            id=lr.jellyfin_album_id or f"__{lr.album_name}",
            name=lr.album_name,
            artist="Various Artists" if (lr.distinct_artists or 1) > 1 else (lr.primary_artist or ""),
            image_url=(
                _image_url_for_item(jellydj_base, lr.jellyfin_album_id)
                if (jellydj_base and lr.jellyfin_album_id) else None
            ),
            affinity_score=score_map.get(lr.album_name, {}).get("affinity_score", 0.0),
            global_popularity=score_map.get(lr.album_name, {}).get("global_popularity"),
            track_count=max(int(lr.lib_track_count or 0), score_map.get(lr.album_name, {}).get("score_track_count", 0)),
        )
        for lr in lib_rows
    ]
    from datetime import datetime as _dt
    if sort == "recent":
        albums.sort(key=lambda a: score_map.get(a.name, {}).get("max_last_played") or _dt.min, reverse=True)
    elif sort == "popular":
        albums.sort(key=lambda a: a.global_popularity or 0.0, reverse=True)
    else:
        albums.sort(key=lambda a: a.affinity_score, reverse=True)
    return albums[:limit]


@router.get("/library/genres", response_model=list[MobileLibraryGenre])
def library_genres(
    q: Optional[str] = Query(default=None, min_length=1, max_length=120),
    limit: int = Query(default=200, ge=1, le=1000),
    user: UserContext = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    score_genres_q = db.query(
        TrackScore.genre,
        func.count(TrackScore.jellyfin_item_id).label("track_count"),
    ).filter(
        TrackScore.user_id == user.user_id,
        TrackScore.genre.isnot(None),
        TrackScore.genre != "",
    )
    if q:
        score_genres_q = score_genres_q.filter(TrackScore.genre.ilike(f"%{q}%"))
    score_counts = score_genres_q.group_by(TrackScore.genre).all()
    count_map = {r.genre: int(r.track_count or 0) for r in score_counts}

    profile_q = db.query(
        GenreProfile.genre,
        cast(GenreProfile.affinity_score, Float).label("affinity_score"),
    ).filter(GenreProfile.user_id == user.user_id)
    if q:
        profile_q = profile_q.filter(GenreProfile.genre.ilike(f"%{q}%"))
    profile_rows = profile_q.all()
    affinity_map = {r.genre: float(r.affinity_score or 0.0) for r in profile_rows}

    all_genres = set(count_map.keys()) | set(affinity_map.keys())
    if not all_genres:
        return []

    result = [
        MobileLibraryGenre(
            id=g,
            name=g,
            affinity_score=affinity_map.get(g, 0.0),
            track_count=count_map.get(g, 0),
        )
        for g in all_genres
    ]
    result.sort(key=lambda x: (x.affinity_score, x.track_count), reverse=True)
    return result[:limit]


@router.get("/library/tracks", response_model=list[MobileLibraryTrack])
def library_tracks(
    request: Request,
    q: Optional[str] = Query(default=None, min_length=1, max_length=120),
    artist: Optional[str] = Query(default=None),
    album: Optional[str] = Query(default=None),
    genre: Optional[str] = Query(default=None),
    year: Optional[int] = Query(default=None),
    sort: str = Query(default="personal"),
    limit: int = Query(default=250, ge=1, le=1000),
    user: UserContext = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    jellydj_base = _jellydj_base_url(request)

    query = (
        db.query(
            LibraryTrack.jellyfin_item_id,
            LibraryTrack.track_name,
            LibraryTrack.artist_name,
            LibraryTrack.album_name,
            LibraryTrack.duration_ticks,
            LibraryTrack.bpm,
            LibraryTrack.energy,
            TrackScore.play_count,
            cast(TrackScore.artist_affinity, Float).label("artist_affinity"),
            TrackScore.global_popularity,
            cast(TrackScore.final_score, Float).label("final_score"),
        )
        .outerjoin(
            TrackScore,
            (TrackScore.jellyfin_item_id == LibraryTrack.jellyfin_item_id) &
            (TrackScore.user_id == user.user_id)
        )
        .filter(
            LibraryTrack.jellyfin_item_id.isnot(None),
            LibraryTrack.missing_since.is_(None),
        )
    )

    if q:
        query = query.filter(
            (LibraryTrack.track_name.ilike(f"%{q}%")) |
            (LibraryTrack.artist_name.ilike(f"%{q}%")) |
            (LibraryTrack.album_name.ilike(f"%{q}%"))
        )
    if artist:
        query = query.filter(LibraryTrack.artist_name == artist)
    if album:
        query = query.filter(LibraryTrack.album_name == album)
    if genre:
        query = query.filter(TrackScore.genre == genre)
    if year is not None:
        query = query.filter(LibraryTrack.year == year)

    if sort == "global":
        query = query.order_by(desc(func.coalesce(TrackScore.global_popularity, 0.0)), desc(func.coalesce(TrackScore.play_count, 0)))
    elif sort == "affinity":
        query = query.order_by(desc(func.coalesce(cast(TrackScore.artist_affinity, Float), 0.0)), desc(func.coalesce(TrackScore.play_count, 0)))
    elif sort == "plays":
        query = query.order_by(desc(func.coalesce(TrackScore.play_count, 0)))
    elif sort == "bpm":
        query = query.filter(LibraryTrack.bpm.isnot(None)).order_by(desc(LibraryTrack.bpm))
    elif sort == "energy":
        query = query.filter(LibraryTrack.energy.isnot(None)).order_by(desc(LibraryTrack.energy))
    elif sort == "acousticness":
        query = query.filter(LibraryTrack.acousticness.isnot(None)).order_by(desc(LibraryTrack.acousticness))
    elif sort == "hidden_gems":
        query = query.filter(
            (TrackScore.global_popularity.is_(None)) | (TrackScore.global_popularity < 40)
        ).order_by(desc(func.coalesce(cast(TrackScore.final_score, Float), 0.0)))
    else:
        query = query.order_by(desc(func.coalesce(TrackScore.play_count, 0)), desc(func.coalesce(cast(TrackScore.final_score, Float), 0.0)))

    rows = query.limit(limit).all()
    return [
        _build_library_track(r, jellydj_base)
        for r in rows
        if r.jellyfin_item_id
    ]


@router.get("/library/artists/{artist_name}/tracks", response_model=list[MobileLibraryTrack])
def library_artist_tracks(
    artist_name: str,
    request: Request,
    sort: str = Query(default="personal"),
    q: Optional[str] = Query(default=None, min_length=1, max_length=120),
    limit: int = Query(default=250, ge=1, le=1000),
    user: UserContext = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    return library_tracks(
        request=request,
        q=q,
        artist=artist_name,
        album=None,
        genre=None,
        year=None,
        sort=sort,
        limit=limit,
        user=user,
        db=db,
    )


@router.get("/library/artists/{artist_name}/detail", response_model=MobileArtistDetail)
def library_artist_detail(
    artist_name: str,
    request: Request,
    user: UserContext = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    jellydj_base = _jellydj_base_url(request)

    lib_row = (
        db.query(
            func.max(LibraryTrack.jellyfin_artist_id).label("jellyfin_artist_id"),
            func.max(LibraryTrack.jellyfin_item_id).label("fallback_item_id"),
        )
        .filter(
            LibraryTrack.artist_name == artist_name,
            LibraryTrack.missing_since.is_(None),
        )
        .first()
    )

    image_url: Optional[str] = None
    if lib_row:
        if lib_row.jellyfin_artist_id:
            image_url = _image_url_for_item(jellydj_base, lib_row.jellyfin_artist_id)
        elif lib_row.fallback_item_id:
            image_url = _image_url_for_item(jellydj_base, lib_row.fallback_item_id)

    profile = db.query(ArtistProfile).filter_by(user_id=user.user_id, artist_name=artist_name).first()
    enrichment = db.query(ArtistEnrichment).filter_by(artist_name=artist_name).first()

    canonical_genres: list[MobileGenreWeight] = []
    if profile and profile.canonical_genres:
        try:
            raw = json.loads(profile.canonical_genres) if isinstance(profile.canonical_genres, str) else profile.canonical_genres
            if isinstance(raw, list):
                canonical_genres = [
                    MobileGenreWeight(genre=g["genre"], weight=float(g.get("weight", 0)))
                    for g in raw
                    if isinstance(g, dict) and "genre" in g
                ]
        except Exception:
            pass

    related_artists: list[MobileRelatedArtist] = []
    if profile and profile.related_artists:
        try:
            raw = json.loads(profile.related_artists) if isinstance(profile.related_artists, str) else profile.related_artists
            if isinstance(raw, list):
                for r in raw[:5]:
                    if not isinstance(r, dict):
                        continue
                    name = r.get("name") or r.get("artist")
                    score = r.get("match", r.get("match_score", r.get("score", 0)))
                    if name:
                        related_artists.append(MobileRelatedArtist(name=str(name), match_score=float(score or 0)))
        except Exception:
            pass

    global_popularity: Optional[float] = None
    if enrichment and enrichment.popularity_score is not None:
        global_popularity = float(enrichment.popularity_score)
    else:
        avg = db.query(func.avg(TrackScore.global_popularity)).filter(
            TrackScore.user_id == user.user_id,
            TrackScore.artist_name == artist_name,
            TrackScore.global_popularity.isnot(None),
        ).scalar()
        if avg is not None:
            global_popularity = float(avg)

    return MobileArtistDetail(
        name=artist_name,
        image_url=image_url,
        affinity_score=float(profile.affinity_score) if profile else 0.0,
        global_popularity=global_popularity,
        trend_direction=enrichment.trend_direction if enrichment else None,
        biography=enrichment.biography if enrichment else None,
        canonical_genres=canonical_genres,
        related_artists=related_artists,
    )


@router.get("/library/years", response_model=list[MobileLibraryYear])
def library_years(
    limit: int = Query(default=200, ge=1, le=500),
    user: UserContext = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    rows = (
        db.query(
            LibraryTrack.year,
            func.count(LibraryTrack.jellyfin_item_id).label("track_count"),
        )
        .filter(
            LibraryTrack.year.isnot(None),
            LibraryTrack.year > 0,
            LibraryTrack.missing_since.is_(None),
        )
        .group_by(LibraryTrack.year)
        .order_by(LibraryTrack.year.desc())
        .limit(limit)
        .all()
    )
    return [MobileLibraryYear(year=r.year, track_count=int(r.track_count)) for r in rows]


@router.get("/library/years/{year}/tracks", response_model=list[MobileLibraryTrack])
def library_year_tracks(
    year: int,
    request: Request,
    sort: str = Query(default="personal"),
    limit: int = Query(default=500, ge=1, le=1000),
    user: UserContext = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    return library_tracks(
        request=request,
        q=None, artist=None, album=None, genre=None,
        year=year, sort=sort, limit=limit,
        user=user, db=db,
    )


@router.get("/library/smart", response_model=list[MobileSmartCollection])
def library_smart_collections(
    user: UserContext = Depends(get_current_user),
):
    return _SMART_COLLECTIONS


@router.get("/library/smart/{collection_key}/tracks", response_model=list[MobileLibraryTrack])
def library_smart_tracks(
    collection_key: str,
    request: Request,
    limit: int = Query(default=100, ge=1, le=500),
    user: UserContext = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    sort_map = {
        "top_played": "plays",
        "hidden_gems": "hidden_gems",
        "high_energy": "energy",
        "acoustic_chill": "acousticness",
        "fast_tempo": "bpm",
    }

    if collection_key in sort_map:
        return library_tracks(
            request=request,
            q=None, artist=None, album=None, genre=None, year=None,
            sort=sort_map[collection_key], limit=limit,
            user=user, db=db,
        )

    if collection_key == "rising_artists":
        return _library_rising_artist_tracks(
            jellydj_base=_jellydj_base_url(request), limit=limit, user=user, db=db
        )

    raise HTTPException(status_code=404, detail=f"Unknown smart collection: {collection_key}")


def _library_rising_artist_tracks(
    jellydj_base: Optional[str],
    limit: int,
    user: UserContext,
    db: Session,
) -> list[MobileLibraryTrack]:
    rows = (
        db.query(
            LibraryTrack.jellyfin_item_id,
            LibraryTrack.track_name,
            LibraryTrack.artist_name,
            LibraryTrack.album_name,
            LibraryTrack.duration_ticks,
            LibraryTrack.bpm,
            LibraryTrack.energy,
            TrackScore.play_count,
            cast(TrackScore.artist_affinity, Float).label("artist_affinity"),
            TrackScore.global_popularity,
            cast(TrackScore.final_score, Float).label("final_score"),
        )
        .outerjoin(
            TrackScore,
            (TrackScore.jellyfin_item_id == LibraryTrack.jellyfin_item_id) &
            (TrackScore.user_id == user.user_id)
        )
        .join(ArtistEnrichment, ArtistEnrichment.artist_name == LibraryTrack.artist_name)
        .filter(
            LibraryTrack.jellyfin_item_id.isnot(None),
            LibraryTrack.missing_since.is_(None),
            ArtistEnrichment.trend_direction == "rising",
        )
        .order_by(desc(func.coalesce(cast(TrackScore.artist_affinity, Float), 0.0)))
        .limit(limit)
        .all()
    )

    return [
        _build_library_track(r, jellydj_base)
        for r in rows
        if r.jellyfin_item_id
    ]


# ── Album catalog cache endpoints ─────────────────────────────────────────────

class CatalogVersionResponse(BaseModel):
    version: int
    updated_at: Optional[str] = None
    total_albums: int = 0
    total_tracks: int = 0


class CatalogAlbumEntry(BaseModel):
    key: str
    name: str
    artist: str
    jellyfin_album_ids: list[str]
    track_ids: list[str]
    track_count: int
    avg_popularity: Optional[float] = None


class FullCatalogResponse(BaseModel):
    version: int
    albums: list[CatalogAlbumEntry]


@router.get("/catalog/version", response_model=CatalogVersionResponse)
def catalog_version(
    user: UserContext = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    """
    Lightweight version-check endpoint (~200 bytes). Returns a single integer
    that increments each time the album catalog is rebuilt after a library change.
    The mobile app calls this on startup; if version matches its cached value,
    no further download is needed.
    """
    row = db.query(CatalogVersion).filter_by(id=1).first()
    if row is None:
        return CatalogVersionResponse(version=0)
    return CatalogVersionResponse(
        version=row.version,
        updated_at=row.updated_at.isoformat() if row.updated_at else None,
        total_albums=row.total_albums or 0,
        total_tracks=row.total_tracks or 0,
    )


@router.get("/catalog/full", response_model=FullCatalogResponse)
def catalog_full(
    user: UserContext = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    """
    Full album catalog download. Returns all pre-computed AlbumCatalogEntry rows.
    Only triggered when the mobile app detects a version mismatch.
    The catalog is user-agnostic; per-user affinity is fetched live when needed.
    """
    version_row = db.query(CatalogVersion).filter_by(id=1).first()
    version = version_row.version if version_row else 0

    entries = db.query(AlbumCatalogEntry).all()
    albums = []
    for e in entries:
        try:
            album_ids = json.loads(e.jellyfin_album_ids or "[]")
        except (ValueError, TypeError):
            album_ids = []
        try:
            track_ids = json.loads(e.track_ids or "[]")
        except (ValueError, TypeError):
            track_ids = []
        albums.append(CatalogAlbumEntry(
            key=e.canonical_key,
            name=e.display_album,
            artist=e.display_artist,
            jellyfin_album_ids=album_ids,
            track_ids=track_ids,
            track_count=e.track_count,
            avg_popularity=e.avg_popularity,
        ))

    return FullCatalogResponse(version=version, albums=albums)
