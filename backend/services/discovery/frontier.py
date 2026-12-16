"""
Frontier crawler — un-fog the map where it matters.

The library crawler (services/indexer.py) knows your artists and the top-5
similar artists of each: one hop out, no further.  Crawling the whole music
world is neither possible nor useful.  Instead, every discovery refresh:

  1. EXPAND — score every known-but-unexplored artist with the kindred walk
     and fetch only the best `budget_expand` of them: their similar artists
     (with match scores), their albums and their stats.  New edges reach
     artists two and three hops from your library, so next refresh the walk
     can find them, and the ones that score well get expanded in turn.
     Best-first search over the music graph, guided by your taste.
     Cost: ≤ 3 Last.fm + 3 Deezer calls per expanded artist.

  2. FRESH — refresh the Deezer catalogue (release dates!) of the artists you
     love most, a few dozen per run, each re-checked every 3 days.  This is
     what powers the "new release from an artist you love" lane.

Both use injectable fetchers so tests never touch the network.
"""
from __future__ import annotations

import json
import logging
import time
from datetime import datetime, timedelta
from typing import Callable, Optional

from sqlalchemy.orm import Session

from services.taste.model import norm_artist

log = logging.getLogger(__name__)

EXPAND_TTL_DAYS = 30
FRESH_TTL_DAYS = 3
LASTFM_GAP = 0.25
DEEZER_GAP = 0.15

Fetch = Callable[[str, dict], Optional[dict]]


def lastfm_fetcher(db: Session) -> Optional[Fetch]:
    """A Last.fm REST caller using the configured key, or None."""
    try:
        from services.popularity import get_aggregator
        lfm = get_aggregator(db).adapters.get("lastfm")
        key = getattr(lfm, "_api_key", "") if lfm and lfm.is_configured() else ""
    except Exception:
        key = ""
    if not key:
        return None

    def _get(method: str, params: dict) -> Optional[dict]:
        import httpx
        try:
            r = httpx.get("https://ws.audioscrobbler.com/2.0/", timeout=10.0, params={
                "method": method, "api_key": key, "format": "json", "autocorrect": 1, **params})
            return r.json() if r.status_code == 200 else None
        except Exception as exc:
            log.debug("last.fm %s failed: %s", method, exc)
            return None
    return _get


# ── Cache helpers ────────────────────────────────────────────────────────────

def _fresh_keys(db: Session, prefix: str) -> set[str]:
    from models import PopularityCache
    now = datetime.utcnow()
    return {r.cache_key for r in db.query(PopularityCache.cache_key).filter(
        PopularityCache.cache_key.like(f"{prefix}%"), PopularityCache.expires_at > now).all()}


def _put(db: Session, key: str, payload: dict, days: float) -> None:
    from models import PopularityCache
    now = datetime.utcnow()
    row = db.query(PopularityCache).filter_by(cache_key=key).first()
    if row is None:
        row = PopularityCache(cache_key=key, payload="{}", expires_at=now)
        db.add(row)
    row.payload = json.dumps(payload)
    row.expires_at = now + timedelta(days=days)
    row.updated_at = now


def _edge(db: Session, a: str, b: str, match: float, source: str) -> int:
    from models import ArtistRelation
    if not a or not b or a.lower() == b.lower():
        return 0
    row = db.query(ArtistRelation).filter_by(artist_a=a, artist_b=b).first()
    if row is None:
        db.add(ArtistRelation(artist_a=a, artist_b=b, match_score=round(float(match), 4),
                              source=source))
        return 1
    if match > (row.match_score or 0):
        row.match_score = round(float(match), 4)
    return 0


# ── Expansion ────────────────────────────────────────────────────────────────

def expand_artist(db: Session, name: str, lastfm: Optional[Fetch], deezer: Optional[Fetch],
                  sleep: Callable[[float], None] = time.sleep) -> dict:
    """Fetch one artist's neighbourhood + albums into the caches.  Returns stats."""
    import math
    stats = {"edges": 0, "albums": 0}
    akey = norm_artist(name)
    lname = name.lower()

    if lastfm is not None:
        info = (lastfm("artist.getInfo", {"artist": name}) or {}).get("artist") or {}
        sleep(LASTFM_GAP)
        if info:
            listeners = int((info.get("stats") or {}).get("listeners") or 0)
            _put(db, f"artist:{lname}", {
                "name": info.get("name") or name,
                "tags": [t.get("name") for t in ((info.get("tags") or {}).get("tag") or [])[:10]
                         if isinstance(t, dict) and t.get("name")],
                "image_url": None,
                "listener_count": listeners,
                "popularity_score": round(min(100.0, max(0.0, (math.log(max(listeners, 1)) - math.log(1000))
                                                         / (math.log(1e7) - math.log(1000)) * 100)), 1)
                                     if listeners else 0.0,
                "similar_artists": [],
            }, EXPAND_TTL_DAYS)
        tops = ((lastfm("artist.getTopAlbums", {"artist": name, "limit": 12}) or {})
                .get("topalbums") or {}).get("album") or []
        sleep(LASTFM_GAP)
        albums = []
        for a in tops:
            title = (a.get("name") or "").strip()
            if not title or title.lower() == "(null)":
                continue
            pc = int(a.get("playcount") or 0)
            img = next((i.get("#text") for i in reversed(a.get("image") or []) if i.get("#text")), None)
            albums.append({"name": title, "playcount": pc, "image_url": img,
                           "popularity_score": round(min(100.0, math.log1p(pc) / math.log1p(5e6) * 100), 1)})
        if albums:
            _put(db, f"discography:{lname}", {"albums": albums}, EXPAND_TTL_DAYS)
            stats["albums"] = len(albums)
        sims = ((lastfm("artist.getSimilar", {"artist": name, "limit": 30}) or {})
                .get("similarartists") or {}).get("artist") or []
        sleep(LASTFM_GAP)
        names = []
        for s in sims:
            other = (s.get("name") or "").strip()
            if not other:
                continue
            names.append(other)
            stats["edges"] += _edge(db, name, other, float(s.get("match") or 0), "lastfm")
        if names:
            _put(db, f"similar:{lname}", {"artists": names}, EXPAND_TTL_DAYS)

    if deezer is not None:
        from services.deezer import fetch_artist
        d = fetch_artist(name, fetch=deezer, sleep=sleep)
        if d:
            _put(db, f"deezer:artist:{akey}", d, 30)
            for rel in d["related"]:
                stats["edges"] += _edge(db, name, rel["name"], rel["match"], "deezer")
            if lastfm is None and not stats["albums"]:
                cat = _deezer_albums(d["id"], deezer, sleep)
                albums = [{"name": a["title"], "playcount": a.get("fans") or 0, "image_url": a.get("cover")}
                          for a in cat if a.get("record_type") == "album"]
                if albums:
                    _put(db, f"discography:{lname}", {"albums": albums}, EXPAND_TTL_DAYS)
                    stats["albums"] = len(albums)

    _put(db, f"frontier:{akey}", {"name": name, "at": datetime.utcnow().isoformat()}, EXPAND_TTL_DAYS)
    db.commit()
    return stats


def _deezer_albums(artist_id, deezer: Fetch, sleep) -> list[dict]:
    data = deezer(f"/artist/{artist_id}/albums", {"limit": 100}) or {}
    sleep(DEEZER_GAP)
    return [{
        "title": a.get("title", ""),
        "release_date": a.get("release_date"),
        "record_type": (a.get("record_type") or "album").lower(),
        "fans": a.get("fans"),
        "cover": a.get("cover_medium") or a.get("cover"),
    } for a in (data.get("data") or []) if a.get("title")]


def refresh_catalogue(db: Session, name: str, deezer: Fetch,
                      sleep: Callable[[float], None] = time.sleep) -> int:
    """Cache the Deezer album list (with release dates) for a loved artist."""
    from models import PopularityCache
    akey = norm_artist(name)
    aid = None
    row = db.query(PopularityCache).filter_by(cache_key=f"deezer:artist:{akey}").first()
    if row:
        try:
            aid = json.loads(row.payload).get("id")
        except Exception:
            aid = None
    if not aid:
        from services.deezer import _norm
        found = deezer("/search/artist", {"q": name, "limit": 5}) or {}
        sleep(DEEZER_GAP)
        hit = next((a for a in found.get("data") or [] if _norm(a.get("name", "")) == _norm(name)), None)
        aid = hit and hit.get("id")
    if not aid:
        _put(db, f"deezer:albums:{akey}", {"albums": [], "miss": True}, FRESH_TTL_DAYS)
        db.commit()
        return 0
    albums = _deezer_albums(aid, deezer, sleep)
    _put(db, f"deezer:albums:{akey}", {"albums": albums}, FRESH_TTL_DAYS)
    db.commit()
    return len(albums)


def non_album_kind(db: Session, name: str, title: str, deezer: Optional[Fetch] = None,
                   sleep: Callable[[float], None] = time.sleep) -> Optional[str]:
    """
    "single" / "compile" when Deezer lists `title` by `name` only as that,
    else None.  Fetches the artist's Deezer catalogue if it isn't cached yet
    (one or two keyless requests), so the last check before a suggestion
    enters the queue doesn't depend on the crawler having got there first.
    """
    from models import PopularityCache
    from services.discovery.albums import _in_keys, non_album_keys
    key = f"deezer:albums:{norm_artist(name)}"
    row = db.query(PopularityCache).filter_by(cache_key=key).first()
    if row is None and deezer is not None:
        try:
            refresh_catalogue(db, name, deezer, sleep)
        except Exception as exc:
            db.rollback()
            log.info("Release-type check: Deezer catalogue for '%s' failed: %s", name, exc)
        row = db.query(PopularityCache).filter_by(cache_key=key).first()
    if row is None:
        return None
    try:
        albums = (json.loads(row.payload) or {}).get("albums") or []
    except Exception:
        return None
    return _in_keys(title, non_album_keys(albums))


# ── Orchestration ────────────────────────────────────────────────────────────

def explore(db: Session, user_ids: list[str], lastfm: Optional[Fetch] = None,
            deezer: Optional[Fetch] = None, sleep: Callable[[float], None] = time.sleep,
            budget_expand: int = 25, budget_fresh: int = 40, use_default_fetchers: bool = True) -> dict:
    from services.discovery import engine
    from services.discovery.graph import invalidate

    if use_default_fetchers:
        if lastfm is None:
            lastfm = lastfm_fetcher(db)
        if deezer is None:
            from services.deezer import _default_fetch
            deezer = _default_fetch
    if lastfm is None and deezer is None:
        return {"expanded": 0, "catalogues": 0, "skipped": "no data sources"}

    expanded_marks = _fresh_keys(db, "frontier:")
    similar_fresh = _fresh_keys(db, "similar:")
    catalogue_fresh = _fresh_keys(db, "deezer:albums:")

    frontier: dict[str, tuple[float, str]] = {}
    loved: dict[str, tuple[float, str]] = {}
    for uid in user_ids:
        try:
            ctx = engine.build_context(db, uid)
        except Exception as exc:
            log.warning("Frontier: context failed for %s: %s", uid[:8], exc)
            continue
        if ctx is None:
            continue
        for k, aff in engine.kindred_affinity(ctx)[:400]:
            name = ctx.graph.name(k)
            if f"frontier:{k}" in expanded_marks or f"similar:{name.lower()}" in similar_fresh:
                continue
            if aff > frontier.get(k, (0.0, ""))[0]:
                frontier[k] = (aff, name)
        for k, love in engine._loved(ctx, engine.LOVED_FOR_FRESH):
            if f"deezer:albums:{k}" in catalogue_fresh:
                continue
            if love > loved.get(k, (0.0, ""))[0]:
                loved[k] = (love, ctx.model.artists[k].name)

    edges = albums = done = 0
    for k, (aff, name) in sorted(frontier.items(), key=lambda x: -x[1][0])[:budget_expand]:
        try:
            st = expand_artist(db, name, lastfm, deezer, sleep)
            edges += st["edges"]
            albums += st["albums"]
            done += 1
        except Exception as exc:
            db.rollback()
            log.warning("Frontier: expand '%s' failed: %s", name, exc)

    cats = 0
    if deezer is not None:
        for k, (love, name) in sorted(loved.items(), key=lambda x: -x[1][0])[:budget_fresh]:
            try:
                refresh_catalogue(db, name, deezer, sleep)
                cats += 1
            except Exception as exc:
                db.rollback()
                log.warning("Frontier: catalogue '%s' failed: %s", name, exc)

    invalidate()
    result = {"expanded": done, "new_edges": edges, "albums_cached": albums,
              "catalogues": cats, "frontier_size": len(frontier)}
    log.info("Frontier crawl: %s", result)
    return result
