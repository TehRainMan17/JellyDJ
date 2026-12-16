"""
Deezer enrichment — free, keyless similarity + popularity (Last.fm-independent).

Deezer's public API needs no account or key:
  /search/artist?q=      → artist id
  /artist/{id}/related   → similar artists (built from Deezer's own listening data)
  /artist/{id}/top       → the artist's most popular tracks, in order

We use it for two things the Taste Engine needs:
  1. ArtistRelation edges (source="deezer") — similar-artist priors and the
     neighbour pools behind Daily Mixes / radio.
  2. Per-artist track popularity ranks — "is this one of their hits?" prior.

Results are cached in PopularityCache ("deezer:artist:<name>") for 30 days.
Rate limit is 50 requests / 5 s; we stay well under it.
"""
from __future__ import annotations

import json
import logging
import re
import time
from datetime import datetime, timedelta
from typing import Callable, Optional

from sqlalchemy import func
from sqlalchemy.orm import Session

log = logging.getLogger(__name__)

API = "https://api.deezer.com"
CACHE_PREFIX = "deezer:artist:"
CACHE_DAYS = 30
REQUEST_GAP_SECS = 0.15
_PUNCT = re.compile(r"[^\w\s]")


def _norm(s: str) -> str:
    s = (s or "").lower().replace("&", "and")
    s = _PUNCT.sub(" ", s)
    return " ".join(s.split())


def norm_title(s: str) -> str:
    """Track title normaliser: drops '(Remastered 2011)', '- Live', 'feat.' tails."""
    s = (s or "").lower()
    s = re.sub(r"\s*[\(\[].*?[\)\]]", "", s)
    s = re.sub(r"\s+-\s+.*$", "", s)
    s = re.sub(r"\s+(feat\.?|ft\.?|featuring)\s+.*$", "", s)
    return _norm(s)


def _default_fetch(path: str, params: dict) -> Optional[dict]:
    import httpx
    try:
        r = httpx.get(f"{API}{path}", params=params, timeout=10.0)
        if r.status_code != 200:
            return None
        data = r.json()
        if isinstance(data, dict) and data.get("error"):
            return None
        return data
    except Exception as exc:
        log.debug("deezer %s failed: %s", path, exc)
        return None


def fetch_artist(name: str, fetch: Callable[[str, dict], Optional[dict]] = _default_fetch,
                 sleep: Callable[[float], None] = time.sleep) -> Optional[dict]:
    """Return {"id", "name", "fans", "related": [{name, match}], "top": [title...]} or None."""
    found = fetch("/search/artist", {"q": name, "limit": 5})
    sleep(REQUEST_GAP_SECS)
    if not found or not found.get("data"):
        return None
    target = _norm(name)
    match = next((a for a in found["data"] if _norm(a.get("name", "")) == target), None)
    if match is None:
        return None
    aid = match["id"]
    rel = fetch(f"/artist/{aid}/related", {"limit": 25}) or {}
    sleep(REQUEST_GAP_SECS)
    top = fetch(f"/artist/{aid}/top", {"limit": 50}) or {}
    sleep(REQUEST_GAP_SECS)
    related = rel.get("data") or []
    n = max(1, len(related))
    return {
        "id": aid,
        "name": match.get("name", name),
        "fans": match.get("nb_fan"),
        # Deezer orders related artists by strength; map rank → 0.95 … 0.40.
        "related": [{"name": r.get("name", ""), "match": round(0.95 - 0.55 * i / n, 3)}
                    for i, r in enumerate(related) if r.get("name")],
        "top": [t.get("title", "") for t in (top.get("data") or []) if t.get("title")],
    }


def _library_artists_by_priority(db: Session) -> list[str]:
    """Artists ordered by total household plays (so the ones that matter go first)."""
    from models import LibraryTrack, Play
    played = dict(
        db.query(LibraryTrack.artist_name, func.sum(Play.play_count))
        .join(Play, Play.jellyfin_item_id == LibraryTrack.jellyfin_item_id)
        .group_by(LibraryTrack.artist_name).all()
    )
    all_artists = [r[0] for r in db.query(LibraryTrack.artist_name).filter(
        LibraryTrack.missing_since.is_(None)).distinct().all() if r[0]]
    from services.taste.model import norm_artist, _VARIOUS
    seen, out = set(), []
    for a in sorted(all_artists, key=lambda a: -(played.get(a) or 0)):
        key = norm_artist(a)
        if not key or key in _VARIOUS or key in seen:
            continue
        seen.add(key)
        out.append(a)
    return out


def enrich(db: Session, max_artists: int = 150,
           fetch: Callable[[str, dict], Optional[dict]] = _default_fetch,
           sleep: Callable[[float], None] = time.sleep) -> dict:
    """Fetch Deezer data for up to max_artists stale/uncached library artists."""
    from models import ArtistRelation, PopularityCache
    from services.taste.model import norm_artist

    now = datetime.utcnow()
    fresh = {
        r.cache_key for r in db.query(PopularityCache.cache_key).filter(
            PopularityCache.cache_key.like(f"{CACHE_PREFIX}%"),
            PopularityCache.expires_at > now).all()
    }
    done = edges = misses = 0
    for artist in _library_artists_by_priority(db):
        if done >= max_artists:
            break
        key = CACHE_PREFIX + norm_artist(artist)
        if key in fresh:
            continue
        data = fetch_artist(artist, fetch=fetch, sleep=sleep)
        done += 1
        payload = data or {"miss": True}
        row = db.query(PopularityCache).filter_by(cache_key=key).first()
        if row is None:
            row = PopularityCache(cache_key=key, payload="{}", expires_at=now)
            db.add(row)
        row.payload = json.dumps(payload)
        # Misses retry sooner (new artists get added to Deezer, names get fixed).
        row.expires_at = now + timedelta(days=CACHE_DAYS if data else 7)
        if not data:
            misses += 1
            db.commit()
            continue
        for rel in data["related"]:
            b = rel["name"]
            existing = db.query(ArtistRelation).filter_by(artist_a=artist, artist_b=b).first()
            if existing is None:
                db.add(ArtistRelation(artist_a=artist, artist_b=b, match_score=rel["match"],
                                      source="deezer"))
                edges += 1
            elif rel["match"] > (existing.match_score or 0):
                existing.match_score = rel["match"]
        db.commit()
    log.info("Deezer enrichment: %d artists fetched (%d misses), %d new similarity edges",
             done, misses, edges)
    return {"artists": done, "misses": misses, "edges": edges}


def popularity_ranks(db: Session) -> dict[tuple[str, str], float]:
    """
    (norm_artist, norm_title) → 0..100 popularity within the artist's catalogue,
    from cached Deezer top-track lists (rank 1 = 100).
    """
    from models import PopularityCache
    out: dict[tuple[str, str], float] = {}
    for row in db.query(PopularityCache.cache_key, PopularityCache.payload).filter(
            PopularityCache.cache_key.like(f"{CACHE_PREFIX}%")).all():
        try:
            data = json.loads(row.payload)
        except Exception:
            continue
        top = data.get("top") or []
        if not top:
            continue
        akey = row.cache_key[len(CACHE_PREFIX):]
        n = len(top)
        for i, title in enumerate(top):
            k = (akey, norm_title(title))
            if k not in out:
                out[k] = round(100.0 * (1 - i / max(n, 10)), 1)
    return out


def resolve_track_album(artist: str, title: str,
                        fetch: Callable[[str, dict], Optional[dict]] = _default_fetch) -> str:
    """
    Which album is this song on?  Used when a request names a track but not
    an album (Billboard chart entries).  Prefers a real album over the
    same-named single release; returns "" when unsure.
    """
    found = fetch("/search", {"q": f'artist:"{artist}" track:"{title}"', "limit": 15})
    rows = (found or {}).get("data") or []
    want_artist, want_title = _norm(artist), norm_title(title)
    albums: list[str] = []
    for r in rows:
        if _norm((r.get("artist") or {}).get("name", "")) != want_artist:
            continue
        if norm_title(r.get("title", "")) != want_title:
            continue
        alb = ((r.get("album") or {}).get("title") or "").strip()
        if alb and alb not in albums:
            albums.append(alb)
    if not albums:
        return ""
    full = [a for a in albums if norm_title(a) != want_title]
    return full[0] if full else albums[0]
