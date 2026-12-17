"""
Discovery Queue router — Module 6

Manages the flow:
  1. Populate queue from recommender engine (run manually or on schedule)
  2. User approves / rejects / snoozes items in the UI
  3. Approved items get sent to Lidarr as album search requests
"""
from __future__ import annotations

import json
import logging
from datetime import datetime, timedelta
import asyncio
from typing import Optional

import httpx
from fastapi import APIRouter, Depends, HTTPException, Query, BackgroundTasks, status
from sqlalchemy.orm import Session
from pydantic import BaseModel

from auth import UserContext, get_current_user, require_admin
from database import get_db
from models import DiscoveryQueueItem, ConnectionSettings, ManagedUser
from services.events import log_event
from crypto import decrypt

log = logging.getLogger(__name__)
router = APIRouter(prefix="/api/discovery", tags=["discovery"])


# ── Schemas ───────────────────────────────────────────────────────────────────

class ActionPayload(BaseModel):
    status: str          # approved | rejected | snoozed


# ── Lidarr helpers ────────────────────────────────────────────────────────────

def _get_lidarr_creds(db: Session) -> tuple[str, str]:
    row = db.query(ConnectionSettings).filter_by(service="lidarr").first()
    if not row or not row.base_url or not row.api_key_encrypted:
        raise RuntimeError("Lidarr not configured")
    return row.base_url.rstrip("/"), decrypt(row.api_key_encrypted)


def _describe_error(e: Exception) -> str:
    """Never an empty message: httpx timeouts stringify to ''."""
    if isinstance(e, httpx.TimeoutException):
        return ("Lidarr didn't answer in time. Its artist/album search goes through Lidarr's online "
                "metadata server, which is sometimes slow. Try again in a minute.")
    if isinstance(e, httpx.ConnectError):
        return f"Couldn't connect to Lidarr: {e or 'connection refused'}"
    return str(e) or type(e).__name__


_WHAT = {"/api/v1/artist/lookup": "artist lookup", "/api/v1/album/lookup": "album lookup",
         "/api/v1/artist": "artist list", "/api/v1/album": "album list",
         "/api/v1/rootfolder": "root folder list", "/api/v1/qualityprofile": "quality profiles",
         "/api/v1/metadataprofile": "metadata profiles"}


async def _send_to_lidarr(artist_name: str, album_name: str, base_url: str, api_key: str,
                          transport=None, sleep=None, verify_attempts: int = 10) -> dict:
    """
    Request exactly ONE album from Lidarr and make sure Lidarr is actually
    searching for it.  See services/lidarr.py for the contract.

    New artist:  find the album in Lidarr's catalogue FIRST (nothing is added
                 if it isn't there), then add the artist with
                 addOptions.albumsToMonitor=[that album] + searchForMissingAlbums,
                 so Lidarr itself monitors and searches it after its first scan.
                 (Monitoring it ourselves right after the add raced Lidarr's
                 post-scan step, which unmonitored it again.)  Then wait until
                 Lidarr shows the album monitored and trigger an AlbumSearch.
    Existing:    monitor the album and AlbumSearch it.  If the artist itself
                 was unmonitored, monitor it with new releases still ignored.
    Profiles:    the root folder's defaults / the user's usual profiles, not
                 whichever happens to be listed first.

    Returns {"ok", "message", "album_name"}.
    """
    import asyncio
    from services.discovery.ownership import artist_key
    from services.lidarr import (LidarrError, choose_profiles, closest_titles, explain_response,
                                 pick_album, pick_lookup_album, request_artist_payload)

    sleep = sleep or asyncio.sleep
    headers = {"X-Api-Key": api_key}

    def _fail(msg: str, album: str = "") -> dict:
        return {"ok": False, "album_name": album, "message": msg}

    if not (album_name or "").strip():
        return _fail(f"No album specified for '{artist_name}' — JellyDJ only requests specific "
                     f"albums, never whole artists")

    async with httpx.AsyncClient(timeout=60.0, transport=transport) as client:
        async def _get(path, **params):
            r = await client.get(f"{base_url}{path}", headers=headers, params=params or None)
            explain_response(r, _WHAT.get(path, path))
            return r.json()

        async def _command(body):
            return await client.post(f"{base_url}/api/v1/command", headers=headers, json=body)

        # ── Which artist? Prefer an exact (spelling-proof) name match ─────────
        results = await _get("/api/v1/artist/lookup", term=artist_name)
        if not results:
            return _fail(f"Artist '{artist_name}' not found in Lidarr lookup")
        want = artist_key(artist_name)
        artist = next((r for r in results if artist_key(r.get("artistName", "")) == want), results[0])
        fid = artist.get("foreignArtistId")
        shown = artist.get("artistName", artist_name)

        existing_list = await _get("/api/v1/artist")
        existing = next((a for a in existing_list if a.get("foreignArtistId") == fid), None)

        # ── New artist: album first, then an atomic "add + want this one" ─────
        if existing is None:
            found = None
            for term in (f"{shown} {album_name}", album_name):
                found = pick_lookup_album(await _get("/api/v1/album/lookup", term=term), fid, album_name)
                if found:
                    break
            if not found:
                return _fail(f"Lidarr's catalogue has no album '{album_name}' by '{shown}' — "
                             f"nothing was added")
            foreign_album_id = found.get("foreignAlbumId")
            title = found.get("title", album_name)

            roots = await _get("/api/v1/rootfolder")
            if not roots:
                return _fail("No root folders configured in Lidarr")
            q_id, m_id = choose_profiles(roots[0], await _get("/api/v1/qualityprofile"),
                                         await _get("/api/v1/metadataprofile"), existing_list)
            add = await client.post(f"{base_url}/api/v1/artist", headers=headers,
                                    json=request_artist_payload(artist, q_id, m_id, roots[0]["path"],
                                                                foreign_album_id))
            explain_response(add, f"adding artist '{shown}'")
            artist_id = add.json().get("id")
            log.info(f"  Added '{shown}' (id={artist_id}, quality profile {q_id}) wanting only '{title}'")

            # Wait for Lidarr's first scan to list the album as monitored.
            album = None
            for attempt in range(verify_attempts):
                await sleep(4 if attempt else 2)
                albums = await _get("/api/v1/album", artistId=artist_id)
                album = next((a for a in albums if a.get("foreignAlbumId") == foreign_album_id), None)
                if album and album.get("monitored"):
                    break
            if album is None:
                return _fail(f"'{shown}' added to Lidarr, but Lidarr hasn't listed '{title}' yet — "
                             f"its metadata profile may exclude this release type", title)
            if not album.get("monitored"):
                # Scan still running; albumsToMonitor will keep it monitored afterwards.
                await client.put(f"{base_url}/api/v1/album/monitor", headers=headers,
                                 json={"albumIds": [album["id"]], "monitored": True})
            cmd = await _command({"name": "AlbumSearch", "albumIds": [album["id"]]})
            log.info(f"  AlbumSearch '{title}': HTTP {cmd.status_code}")
            return {"ok": True, "album_name": title,
                    "message": f"'{shown}' added to Lidarr — searching for '{title}'"}

        # ── Existing artist ───────────────────────────────────────────────────
        artist_id = existing.get("id")
        albums = await _get("/api/v1/album", artistId=artist_id)
        match = pick_album(albums, album_name)
        if match is None:
            await _command({"name": "RefreshArtist", "artistId": artist_id})
            for _ in range(2):
                await sleep(4)
                match = pick_album(await _get("/api/v1/album", artistId=artist_id), album_name)
                if match:
                    break
        if match is None:
            hidden = None
            try:
                hidden = pick_lookup_album(await _get("/api/v1/album/lookup", term=f"{shown} {album_name}"),
                                           existing.get("foreignArtistId"), album_name)
            except Exception:
                pass
            if hidden:
                kinds = [t.get("name") if isinstance(t, dict) else str(t)
                         for t in (hidden.get("secondaryTypes") or [])]
                kind = ", ".join(k for k in kinds if k) or hidden.get("albumType") or "release"
                return _fail(f"Lidarr knows '{hidden.get('title', album_name)}' ({kind}), but the "
                             f"metadata profile on '{shown}' hides that release type, so it can't be "
                             f"requested. Allow '{kind}' in that metadata profile, or skip this one.")
            near = closest_titles(albums, album_name)
            log.info(f"  No strict match for '{album_name}'; closest: {near}")
            return _fail(f"'{shown}' is already in Lidarr, but Lidarr lists no album called "
                         f"'{album_name}' (nothing was requested). "
                         + (f"Closest it has: {', '.join(near)}. " if near else
                            "Lidarr lists no albums for them at all. ")
                         + "If the album exists, its release type may be excluded by the artist's "
                           "metadata profile in Lidarr.")
        title = match.get("title", album_name)

        if not existing.get("monitored"):
            # An unmonitored artist's albums are never grabbed.  Monitor the
            # artist, but keep new releases ignored — they were off anyway.
            body = {**existing, "monitored": True, "monitorNewItems": "none"}
            await client.put(f"{base_url}/api/v1/artist/{artist_id}", headers=headers, json=body)

        mon = await client.put(f"{base_url}/api/v1/album/monitor", headers=headers,
                               json={"albumIds": [match["id"]], "monitored": True})
        if mon.status_code not in (200, 202):
            match["monitored"] = True
            mon = await client.put(f"{base_url}/api/v1/album/{match['id']}", headers=headers, json=match)
        if mon.status_code not in (200, 202):
            return _fail(f"Lidarr refused to monitor '{title}' (HTTP {mon.status_code})", title)

        cmd = await _command({"name": "AlbumSearch", "albumIds": [match["id"]]})
        log.info(f"  AlbumSearch '{title}': HTTP {cmd.status_code}")
        if cmd.status_code in (200, 201):
            return {"ok": True, "album_name": title,
                    "message": f"'{shown}' already in Lidarr — searching for '{title}'"}
        return {"ok": True, "album_name": title,
                "message": f"'{title}' monitored; Lidarr will pick it up on its next check "
                           f"(AlbumSearch HTTP {cmd.status_code})"}


LIDARR_LOOKUP_CONCURRENCY = 4   # parallel Lidarr metadata lookups during a refresh

# An album counts as "already owned" when this share of its tracks is in the
# library under any title (was 90%, which let reissues/deluxe editions through).
OWNED_TRACK_SHARE = 0.6


# ── Queue population ──────────────────────────────────────────────────────────

def _release_kind(artist: str, album: str) -> Optional[str]:
    """Own session: runs in a worker thread."""
    from database import SessionLocal
    from services.deezer import _default_fetch
    from services.discovery.frontier import non_album_kind
    db = SessionLocal()
    try:
        return non_album_kind(db, artist, album, _default_fetch)
    except Exception as exc:
        log.info(f"  Release-type check failed for '{artist}' / '{album}': {exc}")
        return None
    finally:
        db.close()


async def _populate_queue_for_user(
    user_id: str,
    db: Session,
    limit: int = 20,
    path_e_global_seen: set | None = None,
):
    """
    Run the recommender and add new items to the discovery queue.

    On each refresh:
    1. Wipe all non-pinned pending items using raw SQL (avoids SQLite 999-variable
       limit that breaks ORM bulk-delete on large queues).
    2. Build exclusion set from ONLY the items being kept (rejected/snoozed/
       approved + Lidarr live check). Deleted pending items must NOT be in the
       exclusion set or they block every new rec.
    3. Fill back up to exactly `limit` fresh recs.

    path_e_global_seen: shared set across all users in a single refresh run.
    Prevents Path E (hub-artist) recs from surfacing the same breakout artist
    for every user. Pass None (default) for single-user manual refreshes.
    """
    import httpx
    from sqlalchemy import text as satext
    from services.recommender import recommend_new_albums
    from services.library_dedup import validate_album_in_lidarr, tracks_in_library_for_album
    from services.discovery import engine as discovery_engine
    from services.discovery.ownership import OwnedIndex, album_key, artist_key

    def _k(artist: str, album: str) -> str:
        return f"{artist_key(artist)}::{album_key(album)}"

    # ── Lidarr creds ──────────────────────────────────────────────────────────
    lidarr_base_url = ""
    lidarr_api_key = ""
    try:
        lidarr_row = db.query(ConnectionSettings).filter_by(service="lidarr").first()
        if lidarr_row and lidarr_row.base_url and lidarr_row.api_key_encrypted:
            lidarr_base_url = lidarr_row.base_url.rstrip("/")
            lidarr_api_key = decrypt(lidarr_row.api_key_encrypted)
    except Exception:
        pass

    # ── Step 1: Old pending items are replaced at the END ────────────────────
    # The wipe used to happen here, which opened a SQLite write transaction
    # that stayed open through every Lidarr/Deezer network call below —
    # minutes during which login and token refresh (both writes) waited on
    # the lock and failed, logging everyone out.  Now nothing is written
    # until the new picks are ready; then delete + insert commit together.
    # (Sent items are KEPT — the outcome tracker learns from them.)
    new_items: list = []
    log.info(f"  Refilling pending queue for user {user_id[:8]} to {limit}")

    # ── Step 2: Build exclusion set from KEPT items only ─────────────────────
    # Only include rejected/snoozed/approved items (user decisions) and
    # pinned items. Do NOT include the items we just deleted — they're gone
    # and should be fair game for fresh recs.
    # Build exclusion set from KEPT items only — rejected/snoozed/approved
    # (user decisions that should be respected across refreshes).
    # Pending items were all wiped above so they must NOT be excluded or
    # they'd block themselves from being re-added with fresh recommendations.
    excluded: set[str] = set()
    kept_rows = db.query(DiscoveryQueueItem.artist_name, DiscoveryQueueItem.album_name
                         ).filter(
        DiscoveryQueueItem.user_id == user_id,
        DiscoveryQueueItem.status.in_(["approved", "rejected", "snoozed", "owned"]),
    ).all()
    for row in kept_rows:
        excluded.add(_k(row.artist_name, row.album_name or ""))

    # What's in Jellyfin right now, spelling-proof (artist + album + track titles)
    library_index = OwnedIndex.from_library(db)

    log.info(f"  Exclusion set: {len(excluded)} kept/actioned items")

    # `effective_limit` is how many new items we'll add this run
    effective_limit = limit

    # ── Step 3: Lidarr monitored albums — live exclusion ─────────────────────
    # Ask Lidarr what it's already monitoring. This catches albums that were
    # just downloaded but haven't shown up in LibraryTrack yet (pre-index).
    # Also catches albums that were manually added to Lidarr outside JellyDJ.
    lidarr_monitored_albums = OwnedIndex()       # albums Lidarr has files for or is fetching
    lidarr_monitored_artists: set[str] = set()  # artist names Lidarr already has

    if lidarr_base_url:
        try:
            async with httpx.AsyncClient(timeout=30.0) as client:
                headers = {"X-Api-Key": lidarr_api_key}
                artists_resp = await client.get(f"{lidarr_base_url}/api/v1/artist", headers=headers)
                albums_resp = await client.get(f"{lidarr_base_url}/api/v1/album", headers=headers)
                id_to_name: dict = {}
                if artists_resp.status_code == 200:
                    for a in artists_resp.json():
                        nm = (a.get("artistName") or "").lower()
                        lidarr_monitored_artists.add(nm)
                        id_to_name[a.get("id")] = nm
                if albums_resp.status_code == 200:
                    for alb in albums_resp.json():
                        # Only albums Lidarr is actually fetching or already has.
                        # An unmonitored, file-less album of a known artist is
                        # still a perfectly good suggestion.
                        has_files = ((alb.get("statistics") or {}).get("trackFileCount") or 0) > 0
                        if not (alb.get("monitored") or has_files):
                            continue
                        aname = id_to_name.get(alb.get("artistId")) or \
                            ((alb.get("artist") or {}).get("artistName") or "").lower()
                        albname = alb.get("title") or ""
                        if aname and albname:
                            lidarr_monitored_albums.add(aname, albname)

            log.info(
                f"  Lidarr: {len(lidarr_monitored_artists)} artists, "
                f"{sum(len(v) for v in lidarr_monitored_albums.albums.values())} wanted/owned albums"
            )
        except Exception as e:
            log.warning(f"  Could not fetch Lidarr albums: {e}")

    # ── Step 4: Get recommendations ──────────────────────────────────────────
    # Discovery Engine v3 first (taste-graph lanes + outcome learning).  The
    # legacy recommender only tops up a cold start (no listening history yet).
    # Pool is 3× the target so Lidarr validation rejects don't leave us short.
    pool_size = effective_limit * 3
    ordered: list = []
    try:
        ordered = discovery_engine.recommend(db, user_id, pool_size,
                                             global_seen=path_e_global_seen)
    except Exception as e:
        log.warning(f"  Discovery v3 failed for {user_id[:8]}: {e}", exc_info=True)
    if len(ordered) < effective_limit:
        legacy = recommend_new_albums(user_id, effective_limit * 4, db,
                                      path_e_global_seen=path_e_global_seen)
        have = {(r.artist_name.lower(), (r.album_name or "").lower()) for r in ordered}
        for r in legacy:
            if (r.artist_name.lower(), (r.album_name or "").lower()) not in have:
                r.lane = "legacy"
                r.evidence = {}
                ordered.append(r)
    log.info(f"  Candidates: {len(ordered)} for target {effective_limit} "
             f"(lanes: {', '.join(sorted({getattr(r, 'lane', 'legacy') for r in ordered}))})")

    # ── Lidarr checks, in parallel, before the (sequential) decisions ────────
    # Each is 1–2 lookups through Lidarr's online metadata server; one at a
    # time they made a refresh take many minutes.  Cheap local checks first,
    # then validate the likely picks a few at a time.
    import time as _time
    t0 = _time.monotonic()

    def _cheap_skip(r) -> bool:
        return (_k(r.artist_name, r.album_name or "") in excluded
                or bool(library_index.match_album(r.artist_name, r.album_name or ""))
                or lidarr_monitored_albums.owns_album(r.artist_name, r.album_name or ""))

    prefetched: dict[int, dict] = {}
    if lidarr_base_url:
        likely = [r for r in ordered if r.artist_name and r.album_name and not _cheap_skip(r)]
        likely = likely[:max(effective_limit * 2, effective_limit + 10)]
        sem = asyncio.Semaphore(LIDARR_LOOKUP_CONCURRENCY)

        async def _one(r):
            async with sem:
                prefetched[id(r)] = await validate_album_in_lidarr(
                    r.artist_name, r.album_name, lidarr_base_url, lidarr_api_key)

        await asyncio.gather(*(_one(r) for r in likely), return_exceptions=True)
        log.info(f"  Lidarr checks: {len(prefetched)} candidates in {_time.monotonic() - t0:.1f}s")

    added = 0
    for rec in ordered:
        if added >= effective_limit:
            break
        validation = None

        dedup_key = _k(rec.artist_name, rec.album_name or "")

        if dedup_key in excluded:
            continue

        # Already in Jellyfin (any spelling of artist or album)?
        have = library_index.match_album(rec.artist_name, rec.album_name or "")
        if have:
            log.info(f"  Skipping '{rec.artist_name}' / '{rec.album_name}' — in library as '{have}'")
            excluded.add(dedup_key)
            continue

        # Already downloaded or being fetched by Lidarr?
        if lidarr_monitored_albums.owns_album(rec.artist_name, rec.album_name or ""):
            log.info(f"  Skipping '{rec.artist_name}' / '{rec.album_name}' — already in Lidarr")
            excluded.add(dedup_key)
            continue

        # Also exclude by artist-level check from Lidarr if it's a missing_album rec:
        # if Lidarr already has this artist, we only skip missing_album recs that
        # Lidarr already monitors at album level (checked above). New-artist recs
        # are never excluded purely because Lidarr has the artist.

        album_name_to_use = rec.album_name or ""
        image_url = rec.image_url

        # ── Lidarr pre-validation ────────────────────────────────────────────
        if lidarr_base_url and rec.artist_name:
            try:
                validation = prefetched.get(id(rec)) or await validate_album_in_lidarr(
                    rec.artist_name, album_name_to_use,
                    lidarr_base_url, lidarr_api_key,
                )

                if validation["found"]:
                    if validation["is_compilation"]:
                        log.info(
                            f"  Skipping '{rec.artist_name}' / '{validation['lidarr_album_name']}'"
                            f" — Lidarr lists it as {validation['album_type'] or 'not an album'}"
                        )
                        excluded.add(dedup_key)
                        continue

                    album_name_to_use = validation["lidarr_album_name"] or album_name_to_use

                    # Re-check everything with Lidarr's canonical album name
                    canonical_key = _k(rec.artist_name, album_name_to_use)
                    if (canonical_key in excluded
                            or library_index.owns_album(rec.artist_name, album_name_to_use)
                            or lidarr_monitored_albums.owns_album(rec.artist_name, album_name_to_use)):
                        log.info(f"  Skipping '{rec.artist_name}' / '{album_name_to_use}' — "
                                 f"canonical name already owned/excluded")
                        excluded.add(dedup_key)
                        continue

                    # Same songs under a different album title (deluxe reissue,
                    # compilation, singles)?  Mostly-owned → don't suggest.
                    if validation["track_names"]:
                        owned, total = library_index.track_share(
                            rec.artist_name, validation["track_names"])
                        if total and owned / total < OWNED_TRACK_SHARE:
                            owned, total = tracks_in_library_for_album(
                                rec.artist_name, validation["track_names"], db)
                        if total > 0:
                            overlap_pct = owned / total
                            log.info(
                                f"  '{rec.artist_name}' / '{album_name_to_use}': "
                                f"{owned}/{total} tracks owned ({overlap_pct:.0%})"
                            )
                            if overlap_pct >= OWNED_TRACK_SHARE:
                                log.info(f"  Skipping — {overlap_pct:.0%} of its tracks already owned")
                                excluded.add(dedup_key)
                                continue
                else:
                    log.info(f"  '{rec.artist_name}' not in Lidarr yet — queuing anyway")

            except Exception as e:
                log.warning(f"  Lidarr validation error for '{rec.artist_name}': {e} — queuing anyway")

        # A single or a compilation?  Lidarr's answer (MusicBrainz release
        # types) wins; Deezer is the fallback when Lidarr doesn't know the
        # album or isn't configured.  (Last.fm's "top albums" mixes singles
        # and compilations in; Lidarr's default metadata profile hides both.)
        if not (validation and validation.get("found")) and rec.album_name \
                and getattr(rec, "lane", "") != "fresh":
            kind = await asyncio.to_thread(_release_kind, rec.artist_name, rec.album_name)
            if kind:
                log.info(f"  Skipping '{rec.artist_name}' / '{rec.album_name}' — Deezer lists it as a {kind}")
                excluded.add(dedup_key)
                continue

        evidence = dict(getattr(rec, "evidence", None) or {})
        if validation and validation.get("found"):
            evidence["release_type"] = validation.get("album_type") or "Album"
        release_year = rec.release_year or (validation or {}).get("release_year")

        new_items.append(DiscoveryQueueItem(
            user_id=user_id,
            artist_name=rec.artist_name,
            album_name=album_name_to_use,
            release_year=release_year,
            popularity_score=str(rec.popularity_score),
            image_url=image_url,
            why=rec.why,
            source_artist=rec.source_artist,
            source_affinity=str(rec.source_affinity),
            status="pending",
            lane=getattr(rec, "lane", None) or "legacy",
            evidence=json.dumps(evidence) or None,
        ))
        excluded.add(dedup_key)
        added += 1

    # One short write transaction.  Raw SQL: ORM .delete() builds
    # "WHERE id IN (...)" which hits SQLite's variable limit.
    db.rollback()          # end the read snapshot; nothing pending to lose
    db.execute(satext(
        "DELETE FROM discovery_queue "
        "WHERE user_id = :uid AND status = 'pending'"
    ), {"uid": user_id})
    db.add_all(new_items)
    db.commit()
    log.info(f"  Queue refill for {user_id[:8]}: +{added} in {_time.monotonic() - t0:.1f}s")

    if added:
        log_event(db, "discovery_refreshed",
                  f"Discovery refresh: +{added} new recommendation(s) added")
        try:
            from models import AutomationSettings
            s = db.query(AutomationSettings).first()
            if not s:
                s = AutomationSettings(); db.add(s)
            s.last_discovery_refresh = datetime.utcnow()
            db.commit()
        except Exception:
            pass
    return added


# ── Endpoints ─────────────────────────────────────────────────────────────────

@router.get("")
def get_queue(
    status: str = Query(default="pending"),
    user_id: Optional[str] = Query(default=None),
    db: Session = Depends(get_db),
    current_user: UserContext = Depends(get_current_user),
):
    """Return discovery queue items. Non-admins always see only their own items."""
    q = db.query(DiscoveryQueueItem)
    if status != "all":
        q = q.filter_by(status=status)

    # Non-admins are scoped to their own user_id regardless of query param
    if not current_user.is_admin:
        q = q.filter_by(user_id=current_user.user_id)
    elif user_id:
        q = q.filter_by(user_id=user_id)

    from sqlalchemy import Float as _F, cast as _cast
    q = q.order_by(_cast(DiscoveryQueueItem.popularity_score, _F).desc(),
                   DiscoveryQueueItem.added_at.desc())
    items = q.all()

    # Attach username for display
    user_map = {
        u.jellyfin_user_id: u.username
        for u in db.query(ManagedUser).all()
    }

    return [
        {
            "id": item.id,
            "user_id": item.user_id,
            "username": user_map.get(item.user_id, item.user_id),
            "artist_name": item.artist_name,
            "album_name": item.album_name,
            "release_year": item.release_year,
            "popularity_score": float(item.popularity_score),
            "image_url": item.image_url,
            "why": item.why,
            "source_artist": item.source_artist,
            "source_affinity": float(item.source_affinity),
            "status": item.status,
            "lidarr_sent": item.lidarr_sent,
            "lidarr_response": item.lidarr_response,
            "auto_queued": bool(item.auto_queued),
            "auto_skip": bool(item.auto_skip),
            "added_at": item.added_at,
            "actioned_at": item.actioned_at,
            "lane": item.lane or "legacy",
            "evidence": _evidence_json(item.evidence),
            "outcome": item.outcome,
            "outcome_score": item.outcome_score,
            "outcome_plays": item.outcome_plays,
            "arrived_at": item.arrived_at,
        }
        for item in items
    ]


def _evidence_json(raw: Optional[str]) -> dict:
    try:
        return json.loads(raw) if raw else {}
    except Exception:
        return {}


@router.get("/engine")
def discovery_engine_report(
    user_id: Optional[str] = Query(default=None),
    db: Session = Depends(get_db),
    current_user: UserContext = Depends(get_current_user),
):
    """How discovery is thinking and learning: lane hit-rates, recent outcomes,
    best/worst 'guide' favourites, and how much of the music map is explored."""
    from services.discovery.engine import report
    uid = user_id if (current_user.is_admin and user_id) else current_user.user_id
    return report(db, uid)


@router.post("/engine/evaluate")
async def discovery_evaluate_outcomes(
    db: Session = Depends(get_db),
    _: UserContext = Depends(require_admin),
):
    """Re-judge outcomes of sent albums now (normally runs with every refresh)."""
    import asyncio
    from services.discovery.signals import evaluate_outcomes

    def _run():
        from database import SessionLocal
        d = SessionLocal()
        try:
            return evaluate_outcomes(d)
        finally:
            d.close()
    return {"ok": True, "outcomes": await asyncio.to_thread(_run)}


@router.get("/ownership-check")
def ownership_check(
    artist: str = Query(...),
    album: str = Query(""),
    db: Session = Depends(get_db),
    _: UserContext = Depends(require_admin),
):
    """
    Why does discovery think you do / don't have this?  Shows how the names
    normalise, whether the artist is known, which library album matched,
    and the library albums on file for that artist.
    """
    from services.discovery.ownership import OwnedIndex, album_key, artist_key
    idx = OwnedIndex.from_library(db)
    return {
        "artist_key": artist_key(artist),
        "album_key": album_key(album) if album else "",
        "artist_in_library": idx.has_artist(artist),
        "matched_library_album": idx.match_album(artist, album) if album else None,
        "library_albums_for_artist": sorted(set(idx.owned_album_titles(artist))),
    }


# ── Lidarr safety ─────────────────────────────────────────────────────────────

@router.get("/lidarr/new-release-monitoring")
async def lidarr_new_release_monitoring(
    db: Session = Depends(get_db),
    _: UserContext = Depends(require_admin),
):
    """Lidarr artists that will auto-download every new release they put out."""
    from services.lidarr import fetch_new_release_risk
    try:
        base_url, api_key = _get_lidarr_creds(db)
    except RuntimeError as e:
        raise HTTPException(400, str(e))
    try:
        async with httpx.AsyncClient(timeout=30.0) as client:
            artists = await fetch_new_release_risk(client, base_url, api_key)
    except Exception as e:
        raise HTTPException(502, f"Lidarr: {e}")
    return {"count": len(artists), "artists": artists}


class StopMonitoringPayload(BaseModel):
    artist_ids: Optional[list[int]] = None   # None = every artist in the risk list


@router.post("/lidarr/stop-new-release-monitoring")
async def lidarr_stop_new_release_monitoring(
    payload: StopMonitoringPayload,
    db: Session = Depends(get_db),
    _: UserContext = Depends(require_admin),
):
    """
    Set Lidarr 'Monitor New Albums' to None for the given artists (or all that
    currently grab new releases).  Albums already monitored stay monitored —
    this only stops future releases from being grabbed automatically.
    """
    from services.lidarr import fetch_new_release_risk, stop_new_release_monitoring
    try:
        base_url, api_key = _get_lidarr_creds(db)
    except RuntimeError as e:
        raise HTTPException(400, str(e))
    try:
        async with httpx.AsyncClient(timeout=60.0) as client:
            risky = await fetch_new_release_risk(client, base_url, api_key)
            allowed = {a["id"] for a in risky}
            ids = [i for i in (payload.artist_ids or list(allowed)) if i in allowed]
            changed = await stop_new_release_monitoring(client, base_url, api_key, ids)
    except Exception as e:
        raise HTTPException(502, f"Lidarr: {e}")
    log_event(db, "lidarr_safety",
              f"Stopped new-release auto-download for {changed} Lidarr artist(s)")
    return {"ok": True, "changed": changed}


@router.get("/counts")
def get_counts(
    user_id: Optional[str] = Query(default=None),
    db: Session = Depends(get_db),
    current_user: UserContext = Depends(get_current_user),
):
    """Return item counts per status. Non-admins see only their own counts."""
    from sqlalchemy import func
    q = db.query(DiscoveryQueueItem.status, func.count(DiscoveryQueueItem.id))

    if not current_user.is_admin:
        q = q.filter(DiscoveryQueueItem.user_id == current_user.user_id)
    elif user_id:
        q = q.filter(DiscoveryQueueItem.user_id == user_id)

    rows = q.group_by(DiscoveryQueueItem.status).all()
    counts = {s: count for s, count in rows}
    return {
        "pending": counts.get("pending", 0),
        "approved": counts.get("approved", 0),
        "rejected": counts.get("rejected", 0),
        "snoozed": counts.get("snoozed", 0),
        "owned": counts.get("owned", 0),
        "total": sum(counts.values()),
    }


@router.post("/populate")
async def populate_queue(
    background_tasks: BackgroundTasks,
    db: Session = Depends(get_db),
    _: UserContext = Depends(require_admin),
):
    """
    Populate queue for all enabled users.
    Returns immediately and runs work in a background task so the event loop
    stays free. Limit is always read from AutomationSettings.
    """
    from routers.automation import _get_job_state
    users = db.query(ManagedUser).filter_by(has_activated=True).all()
    if not users:
        raise HTTPException(400, "No enabled managed users found.")
    if _get_job_state("discovery").get("running"):
        return {"ok": True, "already_running": True, "message": "Discovery refresh already running"}

    # Same path as the scheduled refresh: outcome learning + frontier crawl,
    # then every user, with live progress at /api/automation/trigger/discovery/status.
    background_tasks.add_task(_refresh_and_reschedule)
    return {"ok": True, "message": "Discovery refresh started"}


async def _refresh_and_reschedule():
    from routers.automation import _run_discovery_refresh
    await _run_discovery_refresh()
    # Keep the scheduler's next fire time in step with the manual run.
    try:
        from database import SessionLocal as _SL
        _db = _SL()
        try:
            from scheduler import reschedule_automation_jobs
            reschedule_automation_jobs(_db)
        finally:
            _db.close()
    except Exception as _e:
        log.debug("populate: reschedule skipped — %s", _e)


@router.post("/{item_id}/action")
def action_item(
    item_id: int,
    payload: ActionPayload,
    db: Session = Depends(get_db),
    current_user: UserContext = Depends(require_admin),
):
    """Approve, reject, or snooze a queue item. Admin-only."""
    if payload.status not in ("approved", "rejected", "snoozed", "pending", "owned"):
        raise HTTPException(400, f"Invalid status '{payload.status}'")

    item = db.query(DiscoveryQueueItem).filter_by(id=item_id).first()
    if not item:
        raise HTTPException(404, "Item not found")

    item.status = payload.status
    item.actioned_at = datetime.utcnow()
    db.commit()
    log_event(db, f"track_{payload.status}",
              f"{payload.status.capitalize()}: {item.artist_name} — {item.album_name or 'unknown album'}")
    return {"ok": True, "id": item_id, "status": item.status}


@router.post("/{item_id}/send-to-lidarr")
async def send_to_lidarr(
    item_id: int,
    db: Session = Depends(get_db),
    current_user: UserContext = Depends(require_admin),
):
    """Send an approved item to Lidarr. Admin-only."""
    item = db.query(DiscoveryQueueItem).filter_by(id=item_id).first()
    if not item:
        raise HTTPException(404, "Item not found")

    try:
        base_url, api_key = _get_lidarr_creds(db)
    except RuntimeError as e:
        raise HTTPException(400, str(e))

    try:
        result = await _send_to_lidarr(item.artist_name, item.album_name, base_url, api_key)
    except Exception as e:
        result = {"ok": False, "message": _describe_error(e)}

    item.lidarr_sent = result["ok"]
    item.lidarr_response = result["message"]
    if result["ok"]:
        item.status = "approved"
        item.actioned_at = datetime.utcnow()
    db.commit()

    if not result["ok"]:
        raise HTTPException(502, result["message"])

    return {"ok": True, "message": result["message"]}


@router.get("/{item_id}/lidarr-status")
async def lidarr_status(
    item_id: int,
    db: Session = Depends(get_db),
    current_user: UserContext = Depends(get_current_user),
):
    """What Lidarr is doing with this request: monitored, searching, downloading,
    import blocked (with Lidarr's own reason), downloaded."""
    from services.lidarr import album_status
    item = db.query(DiscoveryQueueItem).filter_by(id=item_id).first()
    if not item:
        raise HTTPException(404, "Item not found")
    if not current_user.is_admin and item.user_id != current_user.user_id:
        raise HTTPException(status.HTTP_403_FORBIDDEN, "Not your item")
    try:
        base_url, api_key = _get_lidarr_creds(db)
    except RuntimeError as e:
        raise HTTPException(400, str(e))
    try:
        async with httpx.AsyncClient(timeout=30.0) as client:
            return await album_status(client, base_url, api_key, item.artist_name, item.album_name)
    except Exception as e:
        raise HTTPException(502, f"Lidarr: {e}")


@router.post("/{item_id}/pin")
def pin_item(
    item_id: int,
    db: Session = Depends(get_db),
    current_user: UserContext = Depends(get_current_user),
):
    """
    Mark an item as 'getting this next' for auto-download.
    Users may only pin items that belong to them.
    Clears the pin from any other item for this user first (only one can be pinned).
    """
    item = db.query(DiscoveryQueueItem).filter_by(id=item_id).first()
    if not item:
        raise HTTPException(404, "Item not found")
    if not current_user.is_admin and item.user_id != current_user.user_id:
        raise HTTPException(status.HTTP_403_FORBIDDEN, "You can only pin your own items")
    if item.lidarr_sent:
        raise HTTPException(400, "Item already sent to Lidarr")

    # Clear existing pin for this user
    db.query(DiscoveryQueueItem).filter_by(
        user_id=item.user_id, auto_queued=True
    ).update({"auto_queued": False})

    item.auto_queued = True
    item.auto_skip = False  # unmark skip if they're re-pinning
    db.commit()
    return {"ok": True, "id": item_id, "pinned": True}


@router.post("/{item_id}/skip-auto")
def skip_auto_item(
    item_id: int,
    db: Session = Depends(get_db),
    current_user: UserContext = Depends(require_admin),
):
    """
    Mark 'not that one' — exclude this item from auto-download selection.
    Admin-only. Does not reject the item from the queue; stays visible for manual approval.
    """
    item = db.query(DiscoveryQueueItem).filter_by(id=item_id).first()
    if not item:
        raise HTTPException(404, "Item not found")

    item.auto_skip = True
    item.auto_queued = False  # remove pin if it was pinned
    db.commit()
    return {"ok": True, "id": item_id, "auto_skip": True}


@router.get("/auto-status")
def auto_download_status(user_id: str, db: Session = Depends(get_db),
                         current_user: UserContext = Depends(get_current_user)):
    """
    Returns the current auto-download candidate for a user:
    - pinned item (user said 'getting this next'), if any
    - otherwise top-scored pending item not marked auto_skip
    Also returns cooldown/enabled status.
    """
    from models import AutomationSettings
    from sqlalchemy import text as satext

    if not current_user.is_admin and user_id != current_user.user_id:
        raise HTTPException(status.HTTP_403_FORBIDDEN, "You can only view your own status")

    s = db.query(AutomationSettings).first()
    enabled = bool(s.auto_download_enabled) if s else False
    cooldown_days = s.auto_download_cooldown_days if s else 7
    last_dl = s.last_auto_download if s else None

    from datetime import timedelta
    cooldown_remaining_hours = None
    if last_dl:
        elapsed = datetime.utcnow() - last_dl
        remaining = timedelta(days=cooldown_days) - elapsed
        if remaining.total_seconds() > 0:
            cooldown_remaining_hours = round(remaining.total_seconds() / 3600, 1)

    pinned = (
        db.query(DiscoveryQueueItem)
        .filter_by(user_id=user_id, status="pending", lidarr_sent=False, auto_queued=True)
        .filter(DiscoveryQueueItem.auto_skip == False)
        .first()
    )

    next_candidate = pinned
    if not next_candidate:
        next_candidate = (
            db.query(DiscoveryQueueItem)
            .filter_by(user_id=user_id, status="pending", lidarr_sent=False)
            .filter(DiscoveryQueueItem.auto_skip == False)
            .filter(DiscoveryQueueItem.auto_queued == False)
            .order_by(satext("CAST(popularity_score AS REAL) DESC"))
            .first()
        )

    return {
        "enabled": enabled,
        "cooldown_days": cooldown_days,
        "cooldown_remaining_hours": cooldown_remaining_hours,
        "last_auto_download": last_dl,
        "next_candidate": {
            "id": next_candidate.id,
            "artist_name": next_candidate.artist_name,
            "album_name": next_candidate.album_name,
            "popularity_score": next_candidate.popularity_score,
            "image_url": next_candidate.image_url,
            "why": next_candidate.why,
            "auto_queued": bool(next_candidate.auto_queued),
        } if next_candidate else None,
    }


@router.delete("/{item_id}")
def delete_item(item_id: int, db: Session = Depends(get_db),
                current_user: UserContext = Depends(get_current_user)):
    """Permanently remove an item from the queue (your own, or any as admin)."""
    item = db.query(DiscoveryQueueItem).filter_by(id=item_id).first()
    if not item:
        raise HTTPException(404, "Item not found")
    if not current_user.is_admin and item.user_id != current_user.user_id:
        raise HTTPException(status.HTTP_403_FORBIDDEN, "You can only remove your own items")
    db.delete(item)
    db.commit()
    return {"ok": True}



@router.post("/purge-duplicates")
def purge_duplicate_queue_items(
    user_id: Optional[str] = Query(default=None),
    db: Session = Depends(get_db),
    _: UserContext = Depends(require_admin),
):
    """
    Scan all pending queue items and remove any that are already in the library.
    Run this after updating the dedup logic to clean up stale entries.
    """
    from services.library_dedup import album_in_library
    from models import LibraryTrack

    # Build known_albums set same as recommender
    known_albums = set()
    lib_rows = db.query(
        LibraryTrack.artist_name, LibraryTrack.album_name, LibraryTrack.album_artist
    ).filter(LibraryTrack.missing_since.is_(None)).all()
    for row in lib_rows:
        for name in (row.artist_name, row.album_artist):
            if name and row.album_name:
                known_albums.add(f"{name.lower()}::{row.album_name.lower()}")

    q = db.query(DiscoveryQueueItem).filter_by(status="pending")
    if user_id:
        q = q.filter_by(user_id=user_id)
    items = q.all()

    removed = []
    for item in items:
        exact_key = f"{item.artist_name.lower()}::{(item.album_name or '').lower()}"
        in_exact = exact_key in known_albums
        in_fuzzy = bool(item.album_name and album_in_library(item.artist_name, item.album_name, db))
        if in_exact or in_fuzzy:
            removed.append({"artist": item.artist_name, "album": item.album_name,
                            "match": "exact" if in_exact else "fuzzy"})
            db.delete(item)

    db.commit()
    return {"purged": len(removed), "items": removed}

@router.get("/debug/library/{user_id}")
def debug_library_dedup(user_id: str, db: Session = Depends(get_db),
                        _: UserContext = Depends(require_admin)):
    """
    Shows exactly what albums are in the library dedup sets for a user.
    Use this to diagnose why recommendations contain albums you already own.
    """
    from models import LibraryTrack, Play
    from services.library_dedup import album_in_library

    # Build same sets as recommender
    known_albums = set()
    known_artists = set()

    lib_rows = db.query(
        LibraryTrack.artist_name, LibraryTrack.album_name, LibraryTrack.album_artist
    ).filter(LibraryTrack.missing_since.is_(None)).all()

    for row in lib_rows:
        for name in (row.artist_name, row.album_artist):
            if name:
                known_artists.add(name.lower())
        if row.artist_name and row.album_name:
            known_albums.add(f"{row.artist_name.lower()}::{row.album_name.lower()}")
        if row.album_artist and row.album_name:
            known_albums.add(f"{row.album_artist.lower()}::{row.album_name.lower()}")

    # Current queue items
    queue_items = db.query(DiscoveryQueueItem).filter_by(user_id=user_id).all()
    flagged = []
    for item in queue_items:
        exact_key = f"{item.artist_name.lower()}::{(item.album_name or '').lower()}"
        in_exact = exact_key in known_albums
        in_fuzzy = bool(item.album_name and album_in_library(item.artist_name, item.album_name, db))
        if in_exact or in_fuzzy:
            flagged.append({
                "id": item.id,
                "artist": item.artist_name,
                "album": item.album_name,
                "in_exact_set": in_exact,
                "in_fuzzy_match": in_fuzzy,
                "status": item.status,
            })

    return {
        "library_stats": {
            "total_library_tracks": len(lib_rows),
            "unique_albums_in_dedup_set": len(known_albums),
            "unique_artists_in_dedup_set": len(known_artists),
        },
        "queue_items_that_are_already_in_library": flagged,
        "sample_known_albums": sorted(list(known_albums))[:30],
    }


@router.get("/debug/recommend/{user_id}")
async def debug_recommend(user_id: str, db: Session = Depends(get_db),
                          _: UserContext = Depends(require_admin)):
    """
    Runs the recommender with verbose output — shows raw candidates before
    dedup/filtering, so you can see exactly what's being suggested and why
    each item is kept or dropped.
    """
    import logging
    # Temporarily set recommender logger to DEBUG
    rec_logger = logging.getLogger("services.recommender")
    old_level = rec_logger.level
    rec_logger.setLevel(logging.DEBUG)

    from services.recommender import recommend_new_albums
    from models import LibraryTrack

    lib_count = db.query(LibraryTrack).filter(LibraryTrack.missing_since.is_(None)).count()

    try:
        recs = recommend_new_albums(user_id, limit=20, db=db)
    finally:
        rec_logger.setLevel(old_level)

    return {
        "library_tracks": lib_count,
        "recommendations_returned": len(recs),
        "recommendations": [
            {
                "artist": r.artist_name,
                "album": r.album_name,
                "score": r.popularity_score,
                "why": r.why,
                "source_artist": r.source_artist,
                "rec_type": r.rec_type,
            }
            for r in recs
        ],
    }


@router.get("/debug/maroon5-dedup/{user_id}")
async def debug_maroon5_dedup(user_id: str, artist: str = "Maroon 5", album: str = "Overexposed",
                              db: Session = Depends(get_db),
                              _: UserContext = Depends(require_admin)):
    """
    Diagnostic endpoint — shows exactly what the recommender sees when
    deciding whether an artist/album is already in the library.
    Call: GET /api/discovery/debug/maroon5-dedup/{user_id}?artist=Maroon+5&album=Overexposed
    """
    import json
    from models import LibraryTrack, Play, ArtistEnrichment
    from services.library_dedup import album_in_library, get_artist_tracks_in_library
    from services.recommender import _norm_track

    # 1. What the known_albums set contains for this artist
    lib_rows = db.query(
        LibraryTrack.artist_name, LibraryTrack.album_name, LibraryTrack.album_artist
    ).filter(LibraryTrack.missing_since.is_(None)).all()

    known_albums = set()
    for row in lib_rows:
        for name in (row.artist_name, row.album_artist):
            if name:
                known_albums.add(f"{name.lower()}::{(row.album_name or '').lower()}")

    play_rows = db.query(Play.artist_name, Play.album_name).filter_by(user_id=user_id).distinct().all()
    for row in play_rows:
        if row.artist_name and row.album_name:
            known_albums.add(f"{row.artist_name.lower()}::{row.album_name.lower()}")

    artist_albums_in_set = sorted([k for k in known_albums if artist.lower() in k])

    # 2. known_track_names for this artist
    track_rows = db.query(LibraryTrack.track_name, LibraryTrack.artist_name).filter(
        LibraryTrack.missing_since.is_(None)
    ).all()
    known_track_names = set()
    for row in track_rows:
        if row.track_name and row.artist_name:
            known_track_names.add(f"{row.artist_name.lower()}::{_norm_track(row.track_name)}")
    artist_tracks_in_set = sorted([k for k in known_track_names if artist.lower() in k])

    # 3. What _get_best_album_for_artist would see in top_tracks
    ae = db.query(ArtistEnrichment).filter_by(artist_name_lower=artist.lower()).first()
    top_tracks = []
    if ae and ae.top_tracks:
        try:
            top_tracks = json.loads(ae.top_tracks)
        except Exception:
            pass

    # 4. Check each dedup gate manually
    exact_key = f"{artist.lower()}::{album.lower()}"
    exact_hit = exact_key in known_albums
    fuzzy_hit = album_in_library(artist, album, db)

    # 5. For each top track, show whether it matches known_track_names
    track_checks = []
    for t in top_tracks:
        name = t.get("name", "")
        norm = _norm_track(name)
        key = f"{artist.lower()}::{norm}"
        track_checks.append({
            "lastfm_name": name,
            "normalised": norm,
            "lookup_key": key,
            "in_library": key in known_track_names,
            "album_attr": t.get("album"),
            "rank": t.get("rank"),
        })

    owned_count = sum(1 for t in track_checks if t["in_library"])
    attributed = [t for t in track_checks if t.get("album_attr")]
    owned_attributed = sum(1 for t in attributed if t["in_library"])

    return {
        "query": {"artist": artist, "album": album, "user_id": user_id},
        "dedup_checks": {
            "exact_key_checked": exact_key,
            "exact_key_in_known_albums": exact_hit,
            "album_in_library_fuzzy": fuzzy_hit,
            "would_be_skipped": exact_hit or fuzzy_hit,
        },
        "track_overlap": {
            "total_top_tracks": len(top_tracks),
            "tracks_with_album_attribution": len(attributed),
            "owned_of_all_tracks": f"{owned_count}/{len(top_tracks)}",
            "owned_of_attributed_tracks": f"{owned_attributed}/{len(attributed)}",
            "overlap_pct_all": round(owned_count / len(top_tracks) * 100, 1) if top_tracks else 0,
            "overlap_pct_attributed": round(owned_attributed / len(attributed) * 100, 1) if attributed else 0,
            "would_skip_at_50pct_attributed": (owned_attributed / len(attributed) >= 0.50) if attributed else False,
        },
        "artist_albums_in_known_set": artist_albums_in_set,
        "artist_tracks_in_known_set": artist_tracks_in_set[:30],
        "top_tracks_detail": track_checks,
    }
