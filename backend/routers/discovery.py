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


async def _send_to_lidarr(artist_name: str, album_name: str, base_url: str, api_key: str,
                          transport=None, sleep=None) -> dict:
    """
    Request exactly ONE album from Lidarr.  See services/lidarr.py for the
    contract: no album → no request; new artists are added with nothing
    monitored and monitorNewItems=none; the album must match strictly; only
    an AlbumSearch for that album is ever triggered.

    Returns {"ok", "message", "album_name"}.  ok=False leaves the queue item
    unsent so it can be retried or fixed.
    """
    import asyncio
    from services.lidarr import pick_album, safe_add_payload

    sleep = sleep or asyncio.sleep
    headers = {"X-Api-Key": api_key}

    if not (album_name or "").strip():
        return {"ok": False, "album_name": "",
                "message": f"No album specified for '{artist_name}' — JellyDJ only requests "
                           f"specific albums, never whole artists"}

    async with httpx.AsyncClient(timeout=60.0, transport=transport) as client:
        # Step 1: look the artist up
        search_resp = await client.get(f"{base_url}/api/v1/artist/lookup",
                                       headers=headers, params={"term": artist_name})
        search_resp.raise_for_status()
        results = search_resp.json()
        if not results:
            return {"ok": False, "album_name": "",
                    "message": f"Artist '{artist_name}' not found in Lidarr lookup"}

        artist = results[0]
        foreign_artist_id = artist.get("foreignArtistId")
        artist_name_found = artist.get("artistName", artist_name)

        # Step 2: already in Lidarr?
        existing_resp = await client.get(f"{base_url}/api/v1/artist", headers=headers)
        existing_resp.raise_for_status()
        existing_map = {a.get("foreignArtistId"): a for a in existing_resp.json()}
        artist_already_exists = foreign_artist_id in existing_map

        if artist_already_exists:
            lidarr_artist_id = existing_map[foreign_artist_id].get("id")
            log.info(f"  '{artist_name_found}' already in Lidarr (id={lidarr_artist_id})")
        else:
            root_resp = await client.get(f"{base_url}/api/v1/rootfolder", headers=headers)
            root_resp.raise_for_status()
            roots = root_resp.json()
            if not roots:
                return {"ok": False, "album_name": "",
                        "message": "No root folders configured in Lidarr"}

            qp_resp = await client.get(f"{base_url}/api/v1/qualityprofile", headers=headers)
            qp_resp.raise_for_status()
            profiles = qp_resp.json()
            quality_profile_id = next(
                (p["id"] for p in profiles if p.get("name", "").lower() == "jellydj"),
                profiles[0]["id"] if profiles else 1,
            )
            mp_resp = await client.get(f"{base_url}/api/v1/metadataprofile", headers=headers)
            mp_resp.raise_for_status()
            meta_profiles = mp_resp.json()
            metadata_profile_id = meta_profiles[0]["id"] if meta_profiles else 1

            add_resp = await client.post(
                f"{base_url}/api/v1/artist", headers=headers,
                json=safe_add_payload(artist, quality_profile_id, metadata_profile_id,
                                      roots[0]["path"]),
            )
            add_resp.raise_for_status()
            lidarr_artist_id = add_resp.json().get("id")
            log.info(f"  Added '{artist_name_found}' to Lidarr (id={lidarr_artist_id}, "
                     f"nothing monitored, new releases ignored)")

        if not lidarr_artist_id:
            return {"ok": False, "album_name": "",
                    "message": f"Lidarr returned no id for '{artist_name_found}'"}

        # Step 3: refresh + find the album (new artists need a moment to scan)
        await client.post(f"{base_url}/api/v1/command", headers=headers,
                          json={"name": "RefreshArtist", "artistId": lidarr_artist_id})
        albums: list = []
        max_attempts = 5 if not artist_already_exists else 2
        for attempt in range(max_attempts):
            if attempt > 0:
                await sleep(4)
            albums_resp = await client.get(f"{base_url}/api/v1/album", headers=headers,
                                           params={"artistId": lidarr_artist_id})
            if albums_resp.status_code == 200:
                albums = albums_resp.json() or []
                if albums:
                    break
            log.info(f"  Waiting for Lidarr albums (attempt {attempt+1}/{max_attempts})...")

        action = "already in" if artist_already_exists else "added to"
        prefix = f"'{artist_name_found}' {action} Lidarr"
        if not albums:
            return {"ok": False, "album_name": "",
                    "message": f"{prefix} — Lidarr returned no albums for '{artist_name_found}'"}

        match = pick_album(albums, album_name)
        if match is None:
            titles = ", ".join(sorted({a.get('title', '') for a in albums})[:6])
            log.info(f"  No strict match for '{album_name}' among: {titles}")
            return {"ok": False, "album_name": "",
                    "message": f"{prefix} — could not find album '{album_name}' "
                               f"(nothing was requested)"}

        album_id = match["id"]
        album_title = match.get("title", album_name)

        # Step 4: monitor exactly this album
        mon = await client.put(f"{base_url}/api/v1/album/monitor", headers=headers,
                               json={"albumIds": [album_id], "monitored": True})
        if mon.status_code not in (200, 202):
            match["monitored"] = True
            mon = await client.put(f"{base_url}/api/v1/album/{album_id}", headers=headers,
                                   json=match)
        if mon.status_code not in (200, 202):
            return {"ok": False, "album_name": album_title,
                    "message": f"{prefix} — Lidarr refused to monitor '{album_title}' "
                               f"(HTTP {mon.status_code})"}

        # Step 5: search for exactly this album.  No ArtistSearch fallback — a
        # failed search still leaves the album monitored, so Lidarr's RSS sync
        # picks it up when a release appears.
        cmd = await client.post(f"{base_url}/api/v1/command", headers=headers,
                                json={"name": "AlbumSearch", "albumIds": [album_id]})
        log.info(f"  AlbumSearch '{album_title}': HTTP {cmd.status_code}")
        if cmd.status_code in (200, 201):
            return {"ok": True, "album_name": album_title,
                    "message": f"{prefix} — search triggered for '{album_title}'"}
        return {"ok": True, "album_name": album_title,
                "message": f"{prefix} — '{album_title}' monitored; search will retry "
                           f"(AlbumSearch HTTP {cmd.status_code})"}


# ── Queue population ──────────────────────────────────────────────────────────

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

    # ── Step 1: Wipe non-pinned pending items via raw SQL ─────────────────────
    # ORM .delete() translates to DELETE ... WHERE id IN (...all ids...) which
    # hits SQLite's 999-variable limit and silently deletes only ~300 rows.
    # Raw SQL WHERE clause avoids this entirely.
    db.execute(satext(
        "DELETE FROM discovery_queue "
        "WHERE user_id = :uid AND status = 'pending'"
    ), {"uid": user_id})

    # NOTE: sent items are KEPT.  They used to be deleted here, which threw
    # away the only record of what was requested — the outcome tracker
    # (services/discovery/signals.py) now learns from them.

    db.flush()
    log.info(f"  Wiped pending queue for user {user_id[:8]}, refilling to {limit}")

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
        DiscoveryQueueItem.status.in_(["approved", "rejected", "snoozed"]),
    ).all()
    for row in kept_rows:
        excluded.add(f"{row.artist_name.lower()}::{(row.album_name or '').lower()}")

    log.info(f"  Exclusion set: {len(excluded)} kept/actioned items")

    # `effective_limit` is how many new items we'll add this run
    effective_limit = limit

    # ── Step 3: Lidarr monitored albums — live exclusion ─────────────────────
    # Ask Lidarr what it's already monitoring. This catches albums that were
    # just downloaded but haven't shown up in LibraryTrack yet (pre-index).
    # Also catches albums that were manually added to Lidarr outside JellyDJ.
    lidarr_monitored_albums: set[str] = set()   # "artist_lower::album_lower"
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
                        albname = (alb.get("title") or "").lower()
                        if aname and albname:
                            lidarr_monitored_albums.add(f"{aname}::{albname}")

            log.info(
                f"  Lidarr: {len(lidarr_monitored_artists)} artists, "
                f"{len(lidarr_monitored_albums)} wanted/owned albums"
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

    added = 0
    for rec in ordered:
        if added >= effective_limit:
            break

        alow = rec.artist_name.lower()
        alblow = (rec.album_name or "").lower()
        dedup_key = f"{alow}::{alblow}"

        if dedup_key in excluded:
            continue

        # Check Lidarr monitored albums (live exclusion)
        if dedup_key in lidarr_monitored_albums:
            log.info(f"  Skipping '{rec.artist_name}' / '{rec.album_name}' — already monitored in Lidarr")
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
                validation = await validate_album_in_lidarr(
                    rec.artist_name, album_name_to_use,
                    lidarr_base_url, lidarr_api_key,
                )

                if validation["found"]:
                    if validation["is_compilation"]:
                        log.info(
                            f"  Skipping '{rec.artist_name}' / '{validation['lidarr_album_name']}'"
                            f" — Lidarr confirms compilation"
                        )
                        excluded.add(dedup_key)
                        continue

                    album_name_to_use = validation["lidarr_album_name"] or album_name_to_use

                    # Re-check dedup with canonical Lidarr album name
                    canonical_key = f"{alow}::{album_name_to_use.lower()}"
                    if canonical_key in excluded or canonical_key in lidarr_monitored_albums:
                        log.info(f"  Skipping '{rec.artist_name}' / '{album_name_to_use}' — canonical name already excluded")
                        excluded.add(dedup_key)
                        continue

                    if validation["track_names"]:
                        owned, total = tracks_in_library_for_album(
                            rec.artist_name, validation["track_names"], db
                        )
                        if total > 0:
                            overlap_pct = owned / total
                            log.info(
                                f"  '{rec.artist_name}' / '{album_name_to_use}': "
                                f"{owned}/{total} tracks owned ({overlap_pct:.0%})"
                            )
                            if overlap_pct >= 0.90:
                                log.info(f"  Skipping — >90% tracks already owned")
                                excluded.add(dedup_key)
                                continue
                else:
                    log.info(f"  '{rec.artist_name}' not in Lidarr yet — queuing anyway")

            except Exception as e:
                log.warning(f"  Lidarr validation error for '{rec.artist_name}': {e} — queuing anyway")

        db.add(DiscoveryQueueItem(
            user_id=user_id,
            artist_name=rec.artist_name,
            album_name=album_name_to_use,
            release_year=rec.release_year,
            popularity_score=str(rec.popularity_score),
            image_url=image_url,
            why=rec.why,
            source_artist=rec.source_artist,
            source_affinity=str(rec.source_affinity),
            status="pending",
            lane=getattr(rec, "lane", None) or "legacy",
            evidence=json.dumps(getattr(rec, "evidence", None) or {}) or None,
        ))
        excluded.add(dedup_key)
        added += 1

    db.commit()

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
    if payload.status not in ("approved", "rejected", "snoozed", "pending"):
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
        result = {"ok": False, "message": str(e)}

    item.lidarr_sent = result["ok"]
    item.lidarr_response = result["message"]
    if result["ok"]:
        item.status = "approved"
        item.actioned_at = datetime.utcnow()
    db.commit()

    if not result["ok"]:
        raise HTTPException(502, result["message"])

    return {"ok": True, "message": result["message"]}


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
