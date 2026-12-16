"""
Which album?  Three questions, three answers.

  entry_album(artist)      new-to-you artist → the album people actually play
                           most (Last.fm top albums by playcount), skipping
                           compilations, live records, remixes.
  gap_albums(artist)       artist you love → their most-loved albums you don't
                           own, with how loved each is relative to the rest
                           of their catalogue.
  fresh_albums(artist)     artist you love → studio albums / EPs released in
                           the last FRESH_DAYS (from the Deezer catalogue the
                           frontier crawler caches).

All reads are from PopularityCache (no network).  `Catalog` loads the needed
cache rows once per refresh.
"""
from __future__ import annotations

import json
import re
from dataclasses import dataclass
from datetime import date, datetime
from typing import Optional

from sqlalchemy.orm import Session

from typing import Callable

from services.lidarr import norm_album
from services.taste.model import norm_artist

FRESH_DAYS = 120

_BAD_ALBUM = re.compile(
    r"^(all )?the best\b|\bnumber ones\b|\b#1'?s\b|\bthe hits\b|\bhits (19|20)\d\d\b|"
    r"\bretrospective\b|\bselected works\b|"
    r"\bthe complete\b|\bcomplete (recordings|albums|works)\b|\bbox set\b|\byears\b.*\b(19|20)\d\d\b|"
    r"\b(greatest hits|best of|the very best|collection|essentials?|anthology|"
    r"ultimate|definitive|singles|hits|unplugged|in concert|remix(es)?|remixed|"
    r"karaoke|instrumentals?|tribute|covers|rarities|b-sides|playlist|christmas|holiday)\b"
    r"|\blive (at|in|from|on)\b|[\(\[]\s*live\b|\blive\s*$",
    re.IGNORECASE,
)


def is_bad_album(title: str, artist: str = "") -> bool:
    t = (title or "").strip()
    if not t or t.lower() in ("(null)", "null", "undefined"):
        return True
    if _BAD_ALBUM.search(t):
        return True
    # Last.fm sometimes lists a single named after the artist as an "album"
    # with junk metadata; a self-titled record is fine, but an empty-ish title isn't.
    return len(norm_album(t)) == 0


@dataclass
class AlbumPick:
    title: str
    image_url: Optional[str]
    rel: float                 # 0..1 relative popularity within the artist's catalogue
    rank: int                  # 1 = their most-played album
    release_date: Optional[str] = None
    record_type: str = "album"


class Catalog:
    """Lazy, per-refresh view of the cached discographies."""

    _PRELOAD = ("discography:", "top_album:", "deezer:albums:")

    def __init__(self, db: Session):
        from models import PopularityCache
        self._db = db
        self._raw: dict[str, str] = {}
        for row in db.query(PopularityCache.cache_key, PopularityCache.payload).filter(
                PopularityCache.cache_key.like("discography:%")
                | PopularityCache.cache_key.like("top_album:%")
                | PopularityCache.cache_key.like("deezer:albums:%")).all():
            self._raw[row.cache_key] = row.payload
        self._parsed: dict[str, Optional[dict]] = {}

    def _get(self, key: str) -> Optional[dict]:
        if key not in self._parsed:
            raw = self._raw.get(key)
            if raw is None and not key.startswith(self._PRELOAD):
                # artist:* rows are numerous; look up only the few we need.
                from models import PopularityCache
                row = self._db.query(PopularityCache.payload).filter_by(cache_key=key).first()
                raw = row.payload if row else None
            try:
                self._parsed[key] = json.loads(raw) if raw else None
            except Exception:
                self._parsed[key] = None
        return self._parsed[key]

    def _first(self, prefix: str, name: str, akey: str) -> Optional[dict]:
        for k in (f"{prefix}{(name or '').lower()}", f"{prefix}{akey}"):
            d = self._get(k)
            if d:
                return d
        return None

    def artist_info(self, name: str) -> dict:
        return self._first("artist:", name, norm_artist(name)) or {}

    def has_discography(self, name: str) -> bool:
        return bool(self._first("discography:", name, norm_artist(name)))

    def ranked_albums(self, name: str) -> list[AlbumPick]:
        """The artist's albums by popularity (most-played first), junk removed."""
        akey = norm_artist(name)
        out: list[AlbumPick] = []
        disco = self._first("discography:", name, akey)
        if disco:
            not_albums = non_album_keys(self.deezer_albums(name))
            albums = [a for a in disco.get("albums") or []
                      if not is_bad_album(a.get("name", "")) and not _in_keys(a.get("name", ""), not_albums)]
            # Prefer raw playcount when the crawler stored it; else the log score.
            def _pc(a: dict) -> float:
                if a.get("playcount"):
                    return float(a["playcount"])
                return 10 ** (float(a.get("popularity_score") or 0) / 100.0 * 6.7)
            albums.sort(key=_pc, reverse=True)
            top = _pc(albums[0]) if albums else 1.0
            seen: set[str] = set()
            for a in albums:
                n = norm_album(a["name"])
                if n in seen:
                    continue
                seen.add(n)
                out.append(AlbumPick(title=a["name"], image_url=a.get("image_url"),
                                     rel=round(_pc(a) / top, 4) if top > 0 else 0.0,
                                     rank=len(out) + 1))
        if not out:
            top_album = self._first("top_album:", name, akey)
            title = (top_album or {}).get("album") or (top_album or {}).get("name")
            if title and not is_bad_album(title):
                out.append(AlbumPick(title=title, image_url=(top_album or {}).get("image_url"),
                                     rel=1.0, rank=1))
        return out

    def deezer_albums(self, name: str) -> list[dict]:
        d = self._get(f"deezer:albums:{norm_artist(name)}")
        return (d or {}).get("albums") or []



def non_album_keys(deezer_albums: list[dict]) -> dict[str, str]:
    """
    album_key → Deezer type, for titles Deezer lists ONLY as a single or a
    compilation.  Last.fm's "top albums" mixes singles in ("The Subway"); a
    title Deezer also lists as an album/EP (a single named after its album,
    or a deluxe reissue) is kept.
    """
    from services.discovery.ownership import album_key
    kinds: dict[str, set[str]] = {}
    for a in deezer_albums or []:
        k = album_key(a.get("title") or "")
        if k:
            kinds.setdefault(k, set()).add((a.get("record_type") or "album").lower())
    return {k: sorted(t)[0] for k, t in kinds.items() if not (t & {"album", "ep"})}


def _in_keys(title: str, keys: dict[str, str]) -> Optional[str]:
    if not keys:
        return None
    from services.discovery.ownership import album_key
    return keys.get(album_key(title))


Owns = Callable[[str], bool]     # album title → already in the library?


def entry_album(cat: Catalog, name: str, owns: Owns) -> Optional[AlbumPick]:
    for pick in cat.ranked_albums(name):
        if not owns(pick.title):
            return pick
    return None


def gap_albums(cat: Catalog, name: str, owns: Owns, owned_count: int, min_rel: float = 0.2,
               limit: int = 2) -> list[AlbumPick]:
    if not owned_count:
        return []          # you don't own anything by them → that's kindred territory
    out = []
    for pick in cat.ranked_albums(name):
        if pick.rel < min_rel:
            break
        if not owns(pick.title):
            out.append(pick)
            if len(out) >= limit:
                break
    return out


def fresh_albums(cat: Catalog, name: str, owns: Owns, today: Optional[date] = None,
                 days: int = FRESH_DAYS) -> list[AlbumPick]:
    today = today or datetime.utcnow().date()
    out = []
    for a in cat.deezer_albums(name):
        rtype = (a.get("record_type") or "album").lower()
        if rtype not in ("album", "ep"):
            continue
        title = a.get("title") or ""
        if is_bad_album(title) or owns(title):
            continue
        try:
            released = date.fromisoformat((a.get("release_date") or "")[:10])
        except ValueError:
            continue
        age = (today - released).days
        if 0 <= age <= days:
            out.append(AlbumPick(title=title, image_url=a.get("cover"), rel=1.0 - age / (2.0 * days),
                                 rank=1, release_date=released.isoformat(), record_type=rtype))
    out.sort(key=lambda p: p.release_date or "", reverse=True)
    return out
