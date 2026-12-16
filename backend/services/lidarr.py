"""
Lidarr request safety — the one place JellyDJ decides HOW it talks to Lidarr.

Contract (v1.6):
  * JellyDJ only ever asks for ONE specific album.  No album name → no request.
  * Artists JellyDJ adds are added with
        monitorNewItems = "none"          (don't auto-grab future releases)
        addOptions.monitor = "none"       (don't monitor any existing album)
        searchForMissingAlbums = False
    so adding an artist downloads nothing by itself.
  * The requested album must match strictly (normalised title equality or a
    near-containment like "Currents" ↔ "Currents (Deluxe)").  If nothing
    matches we FAIL — we never fall back to "the artist's first album".
  * Only an AlbumSearch for that album is triggered — never an ArtistSearch.

Why: Lidarr's default for a new artist is monitorNewItems="all", and the old
code added artists with monitor="future".  Every artist JellyDJ ever touched
then silently grabbed each new release forever, with auto-download "off".
"""
from __future__ import annotations

import logging
import re
from typing import Optional

log = logging.getLogger(__name__)

# ── Album title matching ─────────────────────────────────────────────────────

_EDITION_NOISE = re.compile(
    r"\s*[\(\[][^\)\]]*\b(deluxe|expanded|remaster(?:ed)?|anniversary|special|edition|"
    r"version|bonus|explicit|clean|super|collector'?s?|reissue|mono|stereo)\b[^\)\]]*[\)\]]",
    re.IGNORECASE,
)
_SUFFIX_NOISE = re.compile(
    r"\s+-\s+(\d{4}\s+)?(deluxe|expanded|remaster(?:ed)?|special|anniversary)\b.*$", re.IGNORECASE)
_PUNCT = re.compile(r"[^\w\s]")


def norm_album(title: str) -> str:
    """'Currents (Deluxe Edition)' → 'currents'; '÷ (Divide)' keeps its words."""
    s = (title or "").lower().replace("&", "and")
    s = _EDITION_NOISE.sub("", s)
    s = _SUFFIX_NOISE.sub("", s)
    s = _PUNCT.sub(" ", s)
    return " ".join(s.split())


def album_match_score(target: str, candidate: str) -> float:
    """
    0..1 — how sure we are `candidate` is the album the user asked for.
    1.0 exact (normalised); 0.9 one contains the other with ≥60 % length
    overlap; otherwise 0.  Deliberately strict: a wrong album is worse than
    no album.
    """
    t, c = norm_album(target), norm_album(candidate)
    if not t or not c:
        return 0.0
    if t == c:
        return 1.0
    short, long_ = (t, c) if len(t) <= len(c) else (c, t)
    if re.search(rf"(^|\s){re.escape(short)}($|\s)", long_) and len(short) / len(long_) >= 0.6:
        return 0.9
    return 0.0


_TYPE_RANK = {"album": 0, "ep": 1, "single": 2}


def pick_album(albums: list[dict], target: str) -> Optional[dict]:
    """
    Choose the Lidarr album that IS `target`, or None.
    Ties (e.g. standard vs deluxe both scoring 0.9) prefer albumType "Album",
    then the one already having files, then the earliest release.
    """
    if not target or not target.strip():
        return None
    best: Optional[tuple] = None
    for alb in albums:
        score = album_match_score(target, alb.get("title", ""))
        if score <= 0:
            continue
        rank = (
            -score,
            _TYPE_RANK.get((alb.get("albumType") or "").lower(), 3),
            -int(((alb.get("statistics") or {}).get("trackFileCount")) or 0),
            alb.get("releaseDate") or "9999",
        )
        if best is None or rank < best[0]:
            best = (rank, alb)
    return best[1] if best else None


# ── Artist add payload ───────────────────────────────────────────────────────

def safe_add_payload(lookup_artist: dict, quality_profile_id: int, metadata_profile_id: int,
                     root_path: str) -> dict:
    """
    Payload for POST /api/v1/artist that adds the artist WITHOUT monitoring
    or searching anything.  The caller then monitors exactly one album.
    """
    safe = {**lookup_artist}
    if "albums" in safe:
        safe["albums"] = [{**a, "monitored": False} for a in (safe.get("albums") or [])]
    return {
        **safe,
        "qualityProfileId": quality_profile_id,
        "metadataProfileId": metadata_profile_id,
        "rootFolderPath": root_path,
        # Artist must be monitored for its monitored album to be searched/grabbed,
        # but with monitorNewItems=none nothing else ever becomes monitored.
        "monitored": True,
        "monitorNewItems": "none",
        "addOptions": {
            "monitor": "none",
            "monitorNewItems": "none",
            "searchForMissingAlbums": False,
        },
    }


# ── New-release monitoring audit / cleanup ───────────────────────────────────

def artists_grabbing_new_releases(artists: list[dict]) -> list[dict]:
    """Lidarr artists that will auto-monitor (and so auto-download) new releases."""
    out = []
    for a in artists:
        mode = (a.get("monitorNewItems") or "all").lower()
        if a.get("monitored") and mode != "none":
            out.append({
                "id": a.get("id"),
                "artist_name": a.get("artistName", ""),
                "monitor_new_items": mode,
            })
    out.sort(key=lambda x: x["artist_name"].lower())
    return out


async def fetch_new_release_risk(client, base_url: str, api_key: str) -> list[dict]:
    r = await client.get(f"{base_url}/api/v1/artist", headers={"X-Api-Key": api_key})
    r.raise_for_status()
    return artists_grabbing_new_releases(r.json())


async def stop_new_release_monitoring(client, base_url: str, api_key: str,
                                      artist_ids: list[int]) -> int:
    """
    Set monitorNewItems=none on the given artists.  Existing monitored albums
    are left alone (anything already wanted stays wanted).
    Uses the bulk editor endpoint; falls back to per-artist PUT on old Lidarr.
    """
    if not artist_ids:
        return 0
    headers = {"X-Api-Key": api_key}
    r = await client.put(f"{base_url}/api/v1/artist/editor", headers=headers,
                         json={"artistIds": artist_ids, "monitorNewItems": "none"})
    if r.status_code in (200, 202):
        return len(artist_ids)
    log.warning("Lidarr bulk editor returned HTTP %s — falling back to per-artist PUT",
                r.status_code)
    changed = 0
    for aid in artist_ids:
        g = await client.get(f"{base_url}/api/v1/artist/{aid}", headers=headers)
        if g.status_code != 200:
            continue
        body = g.json()
        body["monitorNewItems"] = "none"
        p = await client.put(f"{base_url}/api/v1/artist/{aid}", headers=headers, json=body)
        if p.status_code in (200, 202):
            changed += 1
    return changed
