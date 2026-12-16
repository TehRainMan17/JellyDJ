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


# ── Profiles: use what the user configured, not "whatever is first" ─────────

def choose_profiles(root: dict, quality_profiles: list[dict], metadata_profiles: list[dict],
                    artists: list[dict]) -> tuple[int, int]:
    """
    Quality + metadata profile for a NEW artist, in order of intent:
      quality:  a profile named "JellyDJ" → the root folder's default →
                the profile most of the user's artists use → the first one
      metadata: the root folder's default → most used → the first one
    Picking profiles[0] blindly is how a request ends up with a profile that
    rejects every release ("Unknown" quality not wanted).
    """
    from collections import Counter

    def _most_used(field: str, valid: set) -> Optional[int]:
        c = Counter(a.get(field) for a in artists if a.get(field) in valid)
        return c.most_common(1)[0][0] if c else None

    q_ids = {p.get("id") for p in quality_profiles}
    m_ids = {p.get("id") for p in metadata_profiles}
    named = next((p["id"] for p in quality_profiles if (p.get("name") or "").lower() == "jellydj"), None)
    q = (named
         or (root.get("defaultQualityProfileId") if root.get("defaultQualityProfileId") in q_ids else None)
         or _most_used("qualityProfileId", q_ids)
         or (quality_profiles[0]["id"] if quality_profiles else 1))
    m = ((root.get("defaultMetadataProfileId") if root.get("defaultMetadataProfileId") in m_ids else None)
         or _most_used("metadataProfileId", m_ids)
         or (metadata_profiles[0]["id"] if metadata_profiles else 1))
    return q, m


def pick_lookup_album(results: list[dict], foreign_artist_id: str, title: str) -> Optional[dict]:
    """From /album/lookup results, the album by THIS artist that IS `title`."""
    mine = [a for a in results
            if ((a.get("artist") or {}).get("foreignArtistId") or a.get("foreignArtistId")) == foreign_artist_id]
    return pick_album(mine, title)


def request_artist_payload(lookup_artist: dict, quality_profile_id: int, metadata_profile_id: int,
                           root_path: str, foreign_album_id: str) -> dict:
    """
    Add an artist and want exactly ONE album, atomically.  Lidarr applies
    addOptions after its first scan: albumsToMonitor overrides `monitor`,
    monitoring that album and unmonitoring every other; searchForMissingAlbums
    then searches the (only) monitored album.  Doing it here instead of a PUT
    afterwards avoids the race where the post-scan step unmonitors our album.
    """
    p = safe_add_payload(lookup_artist, quality_profile_id, metadata_profile_id, root_path)
    p["addOptions"] = {
        "monitor": "none",
        "monitorNewItems": "none",
        "albumsToMonitor": [foreign_album_id],
        "monitored": True,
        "searchForMissingAlbums": True,
    }
    return p


# ── "What happened to my request?" ───────────────────────────────────────────

_BLOCKED_STATES = {"importpending", "importblocked", "importfailed", "failedpending", "failed"}


def summarise_status(artist: Optional[dict], album: Optional[dict], queue: list[dict],
                     history: list[dict]) -> dict:
    """Plain-language verdict for one requested album (pure; unit-tested)."""
    out: dict = {"artist_in_lidarr": artist is not None, "album_found": album is not None,
                 "monitored": bool(album and album.get("monitored")),
                 "queue": [], "history": [], "state": "unknown", "verdict": ""}
    if artist is None:
        out.update(state="not_in_lidarr", verdict="Lidarr doesn't have this artist. Use Search again.")
        return out
    if album is None:
        out.update(state="album_missing",
                   verdict="The artist is in Lidarr but this album isn't in its catalogue.")
        return out
    stats = album.get("statistics") or {}
    have, total = int(stats.get("trackFileCount") or 0), int(stats.get("totalTrackCount") or 0)
    out["tracks"] = {"have": have, "total": total}
    for q in queue:
        msgs = [m for sm in (q.get("statusMessages") or []) for m in (sm.get("messages") or [])]
        if q.get("errorMessage"):
            msgs.append(q["errorMessage"])
        size, left = float(q.get("size") or 0), float(q.get("sizeleft") or 0)
        out["queue"].append({
            "title": q.get("title", ""),
            "state": q.get("trackedDownloadState") or q.get("status") or "",
            "status": q.get("trackedDownloadStatus") or "",
            "quality": ((q.get("quality") or {}).get("quality") or {}).get("name"),
            "progress": round(100 * (1 - left / size)) if size else None,
            "messages": msgs,
        })
    for h in history[:6]:
        out["history"].append({"event": h.get("eventType", ""), "date": h.get("date"),
                               "source": h.get("sourceTitle", ""),
                               "message": (h.get("data") or {}).get("message")})

    blocked = [q for q in out["queue"]
               if q["state"].lower() in _BLOCKED_STATES or q["status"].lower() in ("warning", "error")]
    if total and have >= total:
        out.update(state="downloaded",
                   verdict="Downloaded. It shows up in Jellyfin after the next library scan.")
    elif blocked:
        why = "; ".join(blocked[0]["messages"]) or blocked[0]["state"]
        out.update(state="import_blocked",
                   verdict=f"Downloaded, but Lidarr won't import it: {why}. "
                           f"Fix it in Lidarr → Activity → Queue (Manual Import), or Search again "
                           f"for a different release.")
    elif out["queue"]:
        p = out["queue"][0]["progress"]
        out.update(state="downloading", verdict=f"Downloading{f' ({p}%)' if p is not None else ''}.")
    elif not out["monitored"]:
        out.update(state="not_monitored",
                   verdict="Lidarr isn't monitoring this album, so it will never search. Use Search again.")
    elif any(h["event"].lower() in ("downloadfailed", "albumimportincomplete", "downloadimportfailed")
             for h in out["history"]):
        out.update(state="failed",
                   verdict="Lidarr's last download attempt failed. Search again to try another release.")
    elif any(h["event"].lower() == "grabbed" for h in out["history"]):
        out.update(state="grabbed", verdict="Lidarr grabbed a release; waiting on the download client.")
    else:
        out.update(state="wanted",
                   verdict="Monitored, but no matching release found yet. Lidarr keeps checking "
                           "automatically; if this lasts days, check its quality profile and indexers.")
    return out


async def album_status(client, base_url: str, api_key: str, artist_name: str,
                       album_name: str) -> dict:
    from services.discovery.ownership import artist_key
    h = {"X-Api-Key": api_key}

    async def _get(path, **params):
        r = await client.get(f"{base_url}{path}", headers=h, params=params or None)
        return r.json() if r.status_code == 200 else []

    want = artist_key(artist_name)
    artist = next((a for a in await _get("/api/v1/artist")
                   if artist_key(a.get("artistName", "")) == want), None)
    album, queue, history = None, [], []
    if artist:
        album = pick_album(await _get("/api/v1/album", artistId=artist["id"]), album_name)
    if album:
        queue = [q for q in (await _get("/api/v1/queue/details", artistId=artist["id"]) or [])
                 if q.get("albumId") == album["id"]]
        history = await _get("/api/v1/history/artist", artistId=artist["id"], albumId=album["id"]) or []
        if isinstance(history, dict):
            history = history.get("records") or []
        history = sorted(history, key=lambda x: x.get("date") or "", reverse=True)
    return summarise_status(artist, album, queue, history)


# ── Errors that say what Lidarr actually said ────────────────────────────────

class LidarrError(RuntimeError):
    pass


def explain_response(resp, what: str) -> None:
    """Raise LidarrError with Lidarr's own message if resp isn't 2xx."""
    if resp.status_code < 400:
        return
    detail = ""
    try:
        body = resp.json()
        if isinstance(body, list):        # validation errors: [{propertyName, errorMessage}]
            detail = "; ".join(e.get("errorMessage", "") for e in body if isinstance(e, dict))
        elif isinstance(body, dict):
            detail = body.get("message") or body.get("description") or body.get("error") or ""
    except Exception:
        detail = (resp.text or "")[:200]
    hint = ""
    if what == "artist lookup" and resp.status_code >= 500:
        hint = " (Lidarr's metadata server may be down; try again later)"
    raise LidarrError(f"Lidarr {what} failed (HTTP {resp.status_code})"
                      f"{': ' + detail.strip() if detail.strip() else ''}{hint}")


def closest_titles(albums: list[dict], target: str, n: int = 4) -> list[str]:
    from difflib import SequenceMatcher
    t = norm_album(target)
    scored = sorted(((SequenceMatcher(None, t, norm_album(a.get("title", ""))).ratio(), a.get("title", ""))
                     for a in albums if a.get("title")), reverse=True)
    out = []
    for _, title in scored:
        if title not in out:
            out.append(title)
        if len(out) >= n:
            break
    return out
