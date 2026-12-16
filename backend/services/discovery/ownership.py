"""
"Do we already have this?" — one answer, used by every discovery path.

Suggestions come from Last.fm / Deezer / Lidarr spellings; the library comes
from Jellyfin tags.  They disagree constantly:

  artists  "Beyoncé" / "Beyonce", "Florence + the Machine" / "Florence and
           the Machine", "The Black Keys" / "Black Keys", "Ke$ha" / "Kesha"
  albums   "Midwest Princess" / "The Rise and Fall of a Midwest Princess",
           "Currents" / "Currents (Deluxe)", "÷" / "÷ (Deluxe)",
           "Album - EP" / "Album"

OwnedIndex normalises both sides aggressively and errs on the side of "you
already have it": a missed suggestion costs nothing, a duplicate download
costs disk, bandwidth and trust.  The one thing it refuses to merge is
different numbers ("Vol. 1" vs "Vol. 2", "1989" vs "1984").

It also indexes track titles per artist, so an album whose songs you mostly
own under another title (deluxe re-release, compilation, singles) counts.
"""
from __future__ import annotations

import re
import unicodedata
from collections import defaultdict
from difflib import SequenceMatcher
from typing import Iterable, Optional

from services.lidarr import norm_album

_FEAT = re.compile(r"\s+(?:feat\.?|ft\.?|featuring|with)\s+.*$", re.IGNORECASE)
_NON_WORD = re.compile(r"[^\w\s]")
_ALBUM_TAIL = re.compile(r"\s+-\s+(ep|single)\s*$|\s+(ep|single)\s*$", re.IGNORECASE)
_DIGITS = re.compile(r"\d+")
_SYMBOLS = {"×": " x ", "÷": " divide ", "+": " and ", "&": " and ", "$": "s", "@": "a"}


def _fold(s: str) -> str:
    s = unicodedata.normalize("NFKD", s or "")
    return "".join(ch for ch in s if not unicodedata.combining(ch))


def artist_key(name: str) -> str:
    """Spelling-proof artist key: accents, &/+/and, punctuation, leading 'The'."""
    s = _FEAT.sub("", (name or "").strip())
    s = _fold(s).lower()
    for k, v in _SYMBOLS.items():
        s = s.replace(k, v)
    s = _NON_WORD.sub(" ", s)
    s = " ".join(s.split())
    if s.startswith("the "):
        s = s[4:]
    return s


def album_key(title: str) -> str:
    s = _fold(title or "")
    for k in ("×", "÷"):
        s = s.replace(k, _SYMBOLS[k])
    s = _ALBUM_TAIL.sub("", s)
    s = norm_album(s)
    return s[4:] if s.startswith("the ") else s


def track_key(title: str) -> str:
    from services.deezer import norm_title
    return norm_title(_fold(title or ""))


def albums_match(a: str, b: str) -> bool:
    """Same record?  a, b are album_key() outputs."""
    if not a or not b:
        return False
    if a == b:
        return True
    if set(_DIGITS.findall(a)) != set(_DIGITS.findall(b)):
        return False
    if sorted(a.split()) == sorted(b.split()):
        return True
    short, long_ = (a, b) if len(a) <= len(b) else (b, a)
    if re.search(rf"(^|\s){re.escape(short)}($|\s)", long_):
        if len(short.split()) >= 2 or len(short) / len(long_) >= 0.6:
            return True
    return SequenceMatcher(None, a, b).ratio() >= 0.88


class OwnedIndex:
    def __init__(self):
        self.albums: dict[str, set[str]] = defaultdict(set)
        self.tracks: dict[str, set[str]] = defaultdict(set)
        self.display: dict[str, dict[str, str]] = defaultdict(dict)

    # ── build ──
    def add(self, artist: str, album: str = "", track: str = "") -> None:
        for part in _artist_variants(artist):
            k = artist_key(part)
            if not k:
                continue
            if album:
                ak = album_key(album)
                if ak:
                    self.albums[k].add(ak)
                    self.display[k].setdefault(ak, album)
            if track:
                tk = track_key(track)
                if tk:
                    self.tracks[k].add(tk)

    @classmethod
    def from_library(cls, db) -> "OwnedIndex":
        from models import LibraryTrack
        idx = cls()
        for r in db.query(LibraryTrack.artist_name, LibraryTrack.album_artist,
                          LibraryTrack.album_name, LibraryTrack.track_name).filter(
                LibraryTrack.missing_since.is_(None)).all():
            for who in {r.artist_name or "", r.album_artist or ""}:
                if who and who.strip().lower() not in ("various artists", "various", "va"):
                    idx.add(who, r.album_name or "", r.track_name or "")
        return idx

    # ── query ──
    def has_artist(self, artist: str) -> bool:
        return any(artist_key(p) in self.albums or artist_key(p) in self.tracks
                   for p in _artist_variants(artist))

    def owned_album_titles(self, artist: str) -> list[str]:
        out = []
        for p in _artist_variants(artist):
            out.extend(self.display.get(artist_key(p), {}).values())
        return out

    def match_album(self, artist: str, album: str) -> Optional[str]:
        """The library album title that IS this album, or None."""
        ak = album_key(album)
        if not ak:
            return None
        for p in _artist_variants(artist):
            k = artist_key(p)
            for owned in self.albums.get(k, ()):
                if albums_match(ak, owned):
                    return self.display[k].get(owned, owned)
        return None

    def owns_album(self, artist: str, album: str) -> bool:
        return self.match_album(artist, album) is not None

    def track_share(self, artist: str, titles: Iterable[str]) -> tuple[int, int]:
        """(owned, total) of these track titles, by this artist, under any album."""
        titles = [t for t in titles if t]
        owned_tracks: set[str] = set()
        for p in _artist_variants(artist):
            owned_tracks |= self.tracks.get(artist_key(p), set())
        n = sum(1 for t in titles if track_key(t) in owned_tracks)
        return n, len(titles)


def _artist_variants(name: str) -> list[str]:
    """The name itself, plus each credited artist of a 'A; B' / 'A / B' credit."""
    name = (name or "").strip()
    if not name:
        return []
    parts = [p.strip() for p in re.split(r"\s*;\s*|\s+/\s+", name) if p.strip()]
    return [name] + [p for p in parts if p != name]
