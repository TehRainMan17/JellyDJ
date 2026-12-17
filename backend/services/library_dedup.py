"""
JellyDJ Library Dedup — Module 8b

Fuzzy matching utilities that check candidate albums/tracks against the
LibraryTrack table before they enter the discovery queue or trigger downloads.

Core problem solved:
  - User has "Shape of You" from an Ed Sheeran Greatest Hits compilation.
    LibraryTrack knows this as artist="Ed Sheeran", album="Greatest Hits".
    Recommender suggests album "÷ (Divide)" by Ed Sheeran.
    Before queuing ÷ (Divide), we check how many of its tracks we already
    own (by title fuzzy-match against LibraryTrack for the same artist).
    If the *unreleased* tracks have high enough quality signal, we still
    suggest it. If not, we skip.

  - User has no Ed Sheeran at all. Recommender suggests "÷ (Divide)".
    No library tracks match → suggest normally.

Fuzzy matching strategy:
  - Artist match: token-sort ratio >= 85 (handles "The Beatles" vs "Beatles")
  - Track match: token-sort ratio >= 80 (handles minor title variations,
    "(Acoustic)", "(Remastered)", trailing punctuation)
  - Album match: used for queue dedup, ratio >= 75

We avoid the difflib SequenceMatcher for this — we implement a simple
token-sort comparison that handles the most common cases without
external dependencies.
"""
from __future__ import annotations

import re
import logging
from typing import Optional

from sqlalchemy.orm import Session
from sqlalchemy import func

from models import LibraryTrack

log = logging.getLogger(__name__)


# ── String normalisation ──────────────────────────────────────────────────────

# Tokens to strip before comparing (articles, common suffixes)
_STRIP_WORDS = {"the", "a", "an"}

# Phase 1: strip entire parenthetical/bracketed blocks that contain edition noise.
# Catches: (2015 Remaster), [Super Deluxe Edition], (20th Anniversary Edition),
#          (Explicit), [Bonus Track], (feat. X), (Live at Wembley), etc.
# The key insight: we strip the WHOLE bracket group if it contains any noise word,
# rather than trying to match exact patterns — this handles arbitrary combinations
# like "(2015 Super Deluxe Remastered Anniversary Edition)".
_STRIP_BRACKET_NOISE = re.compile(
    r"\s*[\(\[][^\)\]]*\b("
    r"remaster(?:ed)?|deluxe|expanded|bonus|anniversary|edition|explicit|clean"
    r"|acoustic|live|radio\s*edit|single\s*version|album\s*version|re-?issue"
    r"|collector|limited|special|super|feat\.?|ft\.?|with\s"
    r").*?[\)\]]",
    re.IGNORECASE,
)

# Phase 2: strip bare suffixes that appear without brackets at end of string.
# Catches: "Nevermind - Remastered", "Abbey Road (2019 Mix)" already handled above,
# but also "Something Remastered 2011" with no brackets.
_STRIP_BARE_SUFFIX = re.compile(
    r"\s*[-–]\s*(?:\d{4}\s+)?(?:remaster(?:ed)?|deluxe|re-?issue|re-?master)(?:\s+\d{4})?$",
    re.IGNORECASE,
)

# Phase 3: after all bracket/suffix stripping, remove any orphaned 4-digit years
# and common noise words that the above passes might leave behind.
_STRIP_ORPHAN_YEAR = re.compile(r"\b(19|20)\d{2}\b")
_STRIP_NOISE_WORDS = re.compile(
    r"\b(remaster(?:ed)?|deluxe|expanded|bonus|anniversary|edition|explicit"
    r"|super|special|collector|limited|version|reissue|re-?issue)\b",
    re.IGNORECASE,
)


def _normalise(s: str) -> str:
    """
    Lowercase, strip all edition/remaster/year noise, remove punctuation, sort tokens.

    Three-phase approach:
      1. Strip whole bracket groups containing noise keywords
         → removes (2015 Remaster), [Super Deluxe Edition], (feat. X), etc.
      2. Strip bare end-of-string remaster suffixes without brackets
         → removes "- Remastered 2011", "- Deluxe"
      3. Strip orphaned years and leftover noise words
         → removes stray "2015", "Remastered" tokens left after phase 1/2

    This makes "Jagged Little Pill (2015 Remaster)" normalise to the same
    token-sorted string as "Jagged Little Pill".

    Unicode transliteration (phase 0):
      Jellyfin and streaming services use unicode symbols as album titles
      (Ed Sheeran's "×", "÷", Taylor Swift's "1989", etc.). The multiply
      sign × (U+00D7) and division sign ÷ (U+00F7) would be stripped as
      punctuation, leaving an empty string that matches nothing.
      We map known music-title unicode symbols to ASCII equivalents first.
    """
    if not s:
        return ""
    # Phase 0: transliterate unicode symbols used as album/artist titles
    _UNICODE_MAP = {
        "×": "x",   # Ed Sheeran ×  (U+00D7 multiplication sign)
        "÷": "/",   # Ed Sheeran ÷  (U+00F7 division sign)
        "–": "-",   # en dash → hyphen
        "—": "-",   # em dash → hyphen
        "\u2019": "'",  # right single quotation mark
        "\u2018": "'",  # left single quotation mark
        "\u201c": '"',  # left double quotation mark
        "\u201d": '"',  # right double quotation mark
        "\u2026": "...",  # ellipsis
        "\u00e9": "e",  # é → e (common in French loanwords)
        "\u00e8": "e",  # è → e
        "\u00ea": "e",  # ê → e
        "\u00e0": "a",  # à → a
        "\u00e2": "a",  # â → a
        "\u00f6": "o",  # ö → o
        "\u00fc": "u",  # ü → u
        "\u00e4": "a",  # ä → a
        "\u00f1": "n",  # ñ → n
    }
    for uni, asc in _UNICODE_MAP.items():
        s = s.replace(uni, asc)
    s = s.lower()
    s = _STRIP_BRACKET_NOISE.sub("", s)
    s = _STRIP_BARE_SUFFIX.sub("", s)
    s = _STRIP_ORPHAN_YEAR.sub("", s)
    s = _STRIP_NOISE_WORDS.sub("", s)
    # Remove punctuation except spaces
    s = re.sub(r"[^\w\s]", " ", s)
    tokens = [t for t in s.split() if t not in _STRIP_WORDS]
    return " ".join(sorted(tokens))


def _similarity(a: str, b: str) -> float:
    """
    Token-sort similarity ratio (0.0–1.0) using longest common subsequence.

    Why not difflib.SequenceMatcher?
      - SequenceMatcher is character-level and doesn't handle token reordering
        well (e.g. "Abbey Road Remastered" vs "Remastered Abbey Road").
      - This implementation normalises then sorts tokens first, so word-order
        differences don't reduce the score.

    Why not a third-party library like rapidfuzz?
      - Keeping dependencies minimal for a self-hosted project.
      - The LCS approach is accurate enough for artist/album names.

    Performance: O(m*n) DP where m,n are normalised string lengths.
    Typical album names are < 50 chars, so this is fine at < 5000 comparisons.
    For very large libraries (100k+ tracks) consider adding a prefix index.
    """
    na, nb = _normalise(a), _normalise(b)
    if na == nb:
        return 1.0
    if not na or not nb:
        return 0.0
    # LCS-based ratio
    la, lb = len(na), len(nb)
    # Quick prefix check
    shorter, longer = (na, nb) if la <= lb else (nb, na)
    if shorter in longer:
        return len(shorter) / len(longer)
    # DP LCS
    prev = [0] * (len(shorter) + 1)
    for ch in longer:
        curr = [0] * (len(shorter) + 1)
        for i, c in enumerate(shorter):
            curr[i + 1] = prev[i] + 1 if c == ch else max(curr[i], prev[i + 1])
        prev = curr
    lcs = prev[-1]
    return (2 * lcs) / (la + lb)


def artist_matches(a: str, b: str, threshold: float = 0.85) -> bool:
    return _similarity(a, b) >= threshold


def album_matches(a: str, b: str, threshold: float = 0.75) -> bool:
    return _similarity(a, b) >= threshold


def track_matches(a: str, b: str, threshold: float = 0.80) -> bool:
    return _similarity(a, b) >= threshold


# ── Library lookup ────────────────────────────────────────────────────────────

def get_artist_tracks_in_library(
    artist_name: str,
    db: Session,
) -> list[LibraryTrack]:
    """
    Return all LibraryTrack rows for a given artist (fuzzy name match).
    Checks both artist_name and album_artist fields.
    """
    # Exact match first (fast path)
    exact = (
        db.query(LibraryTrack)
        .filter(
            LibraryTrack.missing_since.is_(None),
            func.lower(LibraryTrack.artist_name) == artist_name.lower(),
        )
        .all()
    )
    if exact:
        return exact

    # Fuzzy match — fetch all and filter in Python
    # This is fine at <5000 tracks; would need an index for 100k+
    all_tracks = (
        db.query(LibraryTrack)
        .filter(LibraryTrack.missing_since.is_(None))
        .all()
    )
    return [
        t for t in all_tracks
        if artist_matches(t.artist_name, artist_name)
        or artist_matches(t.album_artist, artist_name)
    ]


def artist_in_library(artist_name: str, db: Session) -> bool:
    """Quick check — does this artist exist anywhere in the library?"""
    return len(get_artist_tracks_in_library(artist_name, db)) > 0


def album_in_library(artist_name: str, album_name: str, db: Session) -> bool:
    """
    Check if we already have this album (by artist+album fuzzy match).
    Used for quick queue dedup.
    """
    artist_tracks = get_artist_tracks_in_library(artist_name, db)
    return any(album_matches(t.album_name, album_name) for t in artist_tracks)


def tracks_in_library_for_album(
    artist_name: str,
    track_names: list[str],
    db: Session,
) -> tuple[int, int]:
    """
    Given a list of track names from an album, count how many we already own
    by this artist (regardless of which album they're tagged under).
    Returns (owned_count, total_count).
    """
    if not track_names:
        return 0, 0

    artist_tracks = get_artist_tracks_in_library(artist_name, db)
    owned_names = {_normalise(t.track_name) for t in artist_tracks}

    owned = sum(
        1 for name in track_names
        if _normalise(name) in owned_names
        or any(track_matches(t.track_name, name) for t in artist_tracks)
    )
    return owned, len(track_names)


# ── Lidarr pre-validation ─────────────────────────────────────────────────────

# Lidarr lookups go through Lidarr's online metadata server and an artist's
# album lookup carries every track of every release: seconds per call.  The
# answers barely change, so they're remembered per process for a few days and
# shared by every user and run.
_LOOKUP_TTL = 3 * 86400
_artist_cache: dict[str, tuple[float, Optional[dict]]] = {}
_albums_cache: dict[str, tuple[float, list[dict]]] = {}

# Primary types Lidarr uses that aren't albums, and secondary types that make
# a release something other than a studio album.  "Compilation" is a
# SECONDARY type in Lidarr (primary stays "Album"); checking only albumType
# let greatest-hits sets through.
NON_ALBUM_PRIMARY = {"single", "broadcast", "other"}
NON_ALBUM_SECONDARY = {"compilation", "soundtrack", "live", "remix", "dj-mix", "mixtape/street",
                       "spokenword", "interview", "audiobook", "audio drama", "demo", "field recording"}
_COMPILATION_TITLE = re.compile(
    r"\b(greatest hits?|best of|essential|collection|anthology"
    r"|platinum|gold|singles|hits|complete|definitive)\b",
    re.IGNORECASE,
)


def release_kind(album: dict) -> tuple[str, bool]:
    """(display type, is-not-a-studio-album) for a Lidarr album resource."""
    primary = (album.get("albumType") or "").strip()
    secondary = [(t.get("name") if isinstance(t, dict) else str(t) or "").strip()
                 for t in (album.get("secondaryTypes") or [])]
    secondary = [t for t in secondary if t]
    bad_secondary = [t for t in secondary if t.lower() in NON_ALBUM_SECONDARY]
    if bad_secondary:
        return bad_secondary[0], True
    if primary.lower() in NON_ALBUM_PRIMARY:
        return primary, True
    if _COMPILATION_TITLE.search(album.get("title") or ""):
        return "Compilation", True
    return primary or "Album", False


def _slim(albums: list[dict]) -> list[dict]:
    out = []
    for a in albums or []:
        tracks = [t.get("trackName") or t.get("title") or ""
                  for m in (a.get("media") or []) for t in (m.get("tracks") or [])]
        out.append({"title": a.get("title", ""), "albumType": a.get("albumType", ""),
                    "secondaryTypes": a.get("secondaryTypes") or [],
                    "releaseDate": a.get("releaseDate"), "tracks": [t for t in tracks if t]})
    return out


def clear_lookup_cache() -> None:
    _artist_cache.clear()
    _albums_cache.clear()


async def validate_album_in_lidarr(
    artist_name: str,
    album_name: str,
    base_url: str,
    api_key: str,
    transport=None,
) -> dict:
    """
    Check whether Lidarr can find this artist+album before we add it to the queue.
    Returns:
      {
        "found": bool,
        "lidarr_artist_name": str,
        "lidarr_album_name": str,
        "album_type": str,       # "Album" | "Single" | "EP" | "Compilation" | "Live" | ...
        "is_compilation": bool,  # True for anything that isn't a studio album/EP
        "release_year": int | None,
        "foreign_artist_id": str,
        "track_count": int,
        "track_names": list[str],
      }
    """
    import time
    import httpx

    headers = {"X-Api-Key": api_key}
    result = {
        "found": False,
        "lidarr_artist_name": "",
        "lidarr_album_name": "",
        "album_type": "",
        "is_compilation": False,
        "release_year": None,
        "foreign_artist_id": "",
        "track_count": 0,
        "track_names": [],
    }
    now = time.time()

    try:
        async with httpx.AsyncClient(timeout=30.0, transport=transport) as client:
            # Step 1: look up artist (cached)
            akey = (artist_name or "").strip().lower()
            hit = _artist_cache.get(akey)
            if hit and now - hit[0] < _LOOKUP_TTL:
                best_artist = hit[1]
            else:
                r = await client.get(f"{base_url}/api/v1/artist/lookup", headers=headers,
                                     params={"term": artist_name})
                if r.status_code != 200:
                    return result          # transient: don't cache
                best_artist, best_score = None, 0.0
                for c in (r.json() or [])[:5]:
                    score = _similarity(c.get("artistName", ""), artist_name)
                    if score > best_score:
                        best_score, best_artist = score, c
                if best_score < 0.7:
                    best_artist = None
                if best_artist:
                    best_artist = {"artistName": best_artist.get("artistName", ""),
                                   "foreignArtistId": best_artist.get("foreignArtistId", "")}
                _artist_cache[akey] = (now, best_artist)

            if not best_artist or not best_artist.get("foreignArtistId"):
                log.debug(f"  Lidarr validation: no good artist match for '{artist_name}'")
                return result
            foreign_id = best_artist["foreignArtistId"]
            result["lidarr_artist_name"] = best_artist.get("artistName", "")
            result["foreign_artist_id"] = foreign_id

            # Step 2: the artist's release groups (cached, slimmed)
            hit = _albums_cache.get(foreign_id)
            if hit and now - hit[0] < _LOOKUP_TTL:
                albums = hit[1]
            else:
                alb_r = await client.get(f"{base_url}/api/v1/album/lookup", headers=headers,
                                         params={"term": f"lidarr:{foreign_id}"})
                if alb_r.status_code != 200:
                    return result
                albums = _slim(alb_r.json())
                _albums_cache[foreign_id] = (now, albums)
            if not albums or not album_name:
                return result

            # Best title match.  Prefer a studio album when titles tie (a title
            # track single and its album share a name).
            scored = [(_similarity(a.get("title", ""), album_name), not release_kind(a)[1], a)
                      for a in albums]
            scored.sort(key=lambda x: (x[0], x[1]), reverse=True)
            if not scored or scored[0][0] <= 0.55:
                log.debug(f"  Lidarr validation: no album match for '{album_name}' by '{artist_name}'")
                return result
            best_album = scored[0][2]
            kind, not_album = release_kind(best_album)
            year = None
            try:
                year = int((best_album.get("releaseDate") or "")[:4]) or None
            except ValueError:
                pass
            result.update({
                "found": True,
                "lidarr_album_name": best_album.get("title", ""),
                "album_type": kind,
                "is_compilation": not_album,
                "release_year": year,
                "track_count": len(best_album["tracks"]),
                "track_names": best_album["tracks"],
            })

    except Exception as e:
        log.warning(f"  Lidarr validation error for '{artist_name}'/'{album_name}': {e}")

    return result
