"""
JellyDJ — Central background job scheduler.

Uses APScheduler's AsyncIOScheduler so that scheduled jobs can be async
coroutines and share the same event loop as FastAPI.

Registered jobs
───────────────
  play_history_index      Run library scan + per-user play history sync + score rebuild.
                          Default: every 6 hours. Configurable in Automation settings.

  discovery_refresh       Populate the discovery queue with new album recommendations
                          for all enabled users. Default: every 24 hours.

  user_playlist_autopush  Check all UserPlaylist rows with schedule_enabled=True and
                          push any that are past their next scheduled run time.
                          Runs every 15 minutes (fine-grained poll; actual pushes are
                          gated by each playlist's own interval).

  auto_download           Send top-scored pending discovery items to Lidarr.
                          Starts paused; only runs when auto_download_enabled=True.
                          Interval matches the cooldown_days setting.

  popularity_cache_refresh  Refresh the artist-level popularity cache (listener counts,
                          tags, similar artists) from Last.fm and other adapters.
                          Default: every 24 hours. Configurable in Automation settings.

  playlist_backup         Automatically back up all non-excluded Jellyfin playlists.
                          Default: every 24 hours. Configurable in Playlist Backups settings.

All intervals are re-read from the AutomationSettings database row on startup
via reschedule_automation_jobs(), so changes made in the UI take effect after
the next container restart (or immediately if the user saves settings, which
calls reschedule_automation_jobs() again).
"""
from __future__ import annotations

import asyncio
import logging
from datetime import datetime, timezone, timedelta
from apscheduler.schedulers.asyncio import AsyncIOScheduler
from apscheduler.triggers.interval import IntervalTrigger

log = logging.getLogger(__name__)

scheduler = AsyncIOScheduler()

# Stable job IDs — used to reschedule or pause individual jobs
INDEX_JOB_ID               = "play_history_index"
DISCOVERY_JOB_ID           = "discovery_refresh"
USER_PLAYLIST_AUTOPUSH_ID  = "user_playlist_autopush"
AUTO_DOWNLOAD_JOB_ID       = "auto_download"
BILLBOARD_JOB_ID           = "billboard_refresh"
ENRICHMENT_JOB_ID          = "enrichment"
POPULARITY_CACHE_JOB_ID    = "popularity_cache_refresh"
PLAYLIST_BACKUP_JOB_ID     = "playlist_backup"
AUDIO_ANALYSIS_JOB_ID      = "audio_analysis"


def _get_settings(db):
    """
    Read AutomationSettings from the database.
    Returns a Defaults fallback object if the row doesn't exist yet
    (i.e. on a fresh install before the user has visited the Automation page).
    """
    try:
        from models import AutomationSettings
        row = db.query(AutomationSettings).first()
        if row:
            return row
    except Exception:
        pass

    # Inline defaults — mirrors the column defaults in models.py
    class Defaults:
        index_interval_hours              = 6
        discovery_refresh_enabled         = True
        discovery_refresh_interval_hours  = 24
        discovery_items_per_run           = 10
        auto_download_enabled             = False
        auto_download_cooldown_days       = 7
    return Defaults()


def _sync_wrap(async_fn, *args, **kwargs):
    """
    Run an async job function synchronously in a fresh event loop.

    APScheduler's AsyncIOScheduler dispatches async jobs via
    asyncio.ensure_future() on its internal event loop reference.
    When that reference is None or mismatched with FastAPI's loop,
    the coroutine is silently never awaited and the job appears permanently
    overdue (next_run stays in the past).

    Wrapping each scheduled job in a plain synchronous function that calls
    asyncio.run() sidesteps this entirely — each job gets a clean, isolated
    event loop that runs to completion and is then discarded.
    This is safe because none of the job functions share state with
    FastAPI's request-handling loop.
    """
    import asyncio
    asyncio.run(async_fn(*args, **kwargs))


def _job_run_index():
    import asyncio
    from services.indexer import run_full_index, _index_lock
    import logging as _log
    # Acquire the lock in the sync wrapper — before creating an event loop —
    # so two scheduler threads can never both enter run_full_index concurrently.
    if not _index_lock.acquire(blocking=False):
        _log.getLogger(__name__).warning(
            "Index already running (lock held) — skipping duplicate scheduler trigger."
        )
        return
    try:
        asyncio.run(run_full_index(_lock_already_held=True))
    finally:
        _index_lock.release()


def _job_discovery_refresh():
    from routers.automation import _run_discovery_refresh
    _sync_wrap(_run_discovery_refresh)


def _job_auto_download():
    from routers.automation import _run_auto_download
    _sync_wrap(_run_auto_download)


def _job_billboard_refresh():
    """Fetch Billboard Hot 100 and update the chart entries table."""
    from database import SessionLocal
    from services.indexer import sync_billboard_chart
    db = SessionLocal()
    try:
        sync_billboard_chart(db)
    except Exception as e:
        log.error(f"Billboard refresh job failed: {e}")
    finally:
        db.close()


def _job_enrichment():
    """
    Periodic job: fetch per-song and per-artist Last.fm data (listeners, tags, similar).
    Runs in a daemon thread so the scheduler thread is never blocked — enrichment
    makes hundreds of sequential HTTP calls and holds the DB for the full run,
    which was causing 499s on every other request while it ran.
    """
    import threading

    # ── Duplicate-run guard ───────────────────────────────────────────────────
    # Enrichment can run for 37+ minutes on a large library. If the scheduler
    # interval is shorter than the actual run time, or if a manual trigger fires
    # while the scheduled run is still in progress, we would spin up a second
    # thread writing to the same TrackEnrichment/ArtistEnrichment rows concurrently.
    # Reading from the DB state (not an in-memory flag) means all 4 workers agree.
    try:
        from routers.automation import _get_job_state
        if _get_job_state("enrichment").get("running"):
            log.warning("Enrichment already running — skipping scheduled trigger")
            return
    except Exception as e:
        log.warning(f"Enrichment guard check failed ({e}) — proceeding anyway")

    def _run():
        from database import SessionLocal
        from services.enrichment import run_enrichment
        db = SessionLocal()
        try:
            result = run_enrichment(db)
            log.info(f"Enrichment job complete: {result}")
        except Exception as e:
            log.error(f"Enrichment job failed: {e}", exc_info=True)
        finally:
            db.close()

    threading.Thread(target=_run, daemon=True, name="scheduled-enrichment").start()


def _job_popularity_cache_refresh():
    """Periodic job: refresh artist-level popularity cache from Last.fm and other adapters."""
    from routers.automation import _run_popularity_cache_refresh
    _sync_wrap(_run_popularity_cache_refresh)


def _job_holiday_flags():
    """Nightly job: flip holiday_exclude flags as seasons open and close."""
    from database import SessionLocal
    from services.holiday import refresh_exclude_flags
    db = SessionLocal()
    try:
        result = refresh_exclude_flags(db)
        log.info(f"Holiday flags refreshed: {result}")
    except Exception as e:
        log.error(f"Holiday flags refresh failed: {e}")
    finally:
        db.close()


def _job_playlist_backup():
    """Periodic job: back up all non-excluded Jellyfin playlists."""
    from playlist_backup_scheduler import _run_auto_backup
    from database import SessionLocal
    _run_auto_backup(SessionLocal)


def _job_audio_analysis():
    """
    Periodic job: analyze audio waveforms for unprocessed library tracks.
    Extracts BPM, musical key, energy, loudness, beat strength, time signature,
    and acousticness via librosa.  Requires media library path mappings to be
    configured in Settings → Audio Analysis.
    """
    try:
        from routers.automation import _get_job_state
        if _get_job_state("audio_analysis").get("running"):
            log.warning("Audio analysis already running — skipping scheduled trigger")
            return
    except Exception as e:
        log.warning(f"Audio analysis guard check failed ({e}) — proceeding anyway")

    import threading

    def _run():
        import asyncio
        from database import SessionLocal
        from services.audio_analysis import analyze_new_tracks
        from routers.automation import _set_job_state, _stamp_setting

        _set_job_state("audio_analysis", running=True, phase="Starting…",
                       tracks_done=0, tracks_total=0, tracks_failed=0, error=None)
        db = SessionLocal()
        try:
            def _progress(done, total, failed, phase):
                _set_job_state("audio_analysis", running=True, phase=phase,
                               tracks_done=done, tracks_total=total, tracks_failed=failed)

            result = asyncio.run(analyze_new_tracks(db, set_state=_progress))
            _stamp_setting("last_audio_analysis", __import__("datetime").datetime.utcnow())
            _set_job_state("audio_analysis", running=False, phase="Complete",
                           tracks_done=result["done"], tracks_total=result["total"],
                           tracks_failed=result["failed"])
            log.info("Audio analysis job complete: %s", result)
        except Exception as e:
            log.error(f"Audio analysis job failed: {e}", exc_info=True)
            _set_job_state("audio_analysis", running=False, phase="Error", error=str(e))
        finally:
            db.close()

    threading.Thread(target=_run, daemon=True, name="scheduled-audio-analysis").start()


# Maximum time (hours) a job is allowed to stay running=True before the watchdog
# forcibly resets it. Jobs that legitimately run long (enrichment, cache refresh)
# still complete well under this ceiling.
_STALE_JOB_THRESHOLD_HOURS = 4

def _job_stale_watchdog():
    """
    Hourly watchdog: reset any job that has been stuck at running=True for longer
    than _STALE_JOB_THRESHOLD_HOURS.

    This is the last-resort safety net for the daemon-thread fire-and-forget
    pattern used by the popularity cache and enrichment jobs.  If a daemon thread
    dies (container restart, OOM, unhandled exception that bypasses the finally
    block), its finally block never runs, the DB row stays running=True, and
    every subsequent scheduler tick skips the job — permanently, until the next
    container restart clears it.

    The watchdog breaks that deadlock without waiting for a full restart.
    """
    from datetime import datetime, timezone, timedelta
    from database import SessionLocal
    from models import JobState

    threshold = datetime.now(timezone.utc) - timedelta(hours=_STALE_JOB_THRESHOLD_HOURS)
    db = SessionLocal()
    try:
        stale = (
            db.query(JobState)
            .filter(
                JobState.running == True,  # noqa: E712
                JobState.started_at.isnot(None),
                JobState.started_at < threshold,
            )
            .all()
        )
        if stale:
            for row in stale:
                age_h = (datetime.now(timezone.utc) - row.started_at.replace(tzinfo=timezone.utc)).total_seconds() / 3600
                log.warning(
                    "Stale job watchdog: resetting job_id=%s (running for %.1fh, threshold=%dh)",
                    row.job_id, age_h, _STALE_JOB_THRESHOLD_HOURS,
                )
                row.running = False
                row.phase = f"Reset by stale-job watchdog after {age_h:.1f}h"
                row.finished_at = datetime.now(timezone.utc)
            db.commit()
            log.info("Stale job watchdog: reset %d stale job(s).", len(stale))
    except Exception as e:
        log.error("Stale job watchdog failed: %s", e)
    finally:
        db.close()


async def _run_user_playlist_autopush():
    """
    Poll all UserPlaylist rows with schedule_enabled=True and push any whose
    next scheduled run time has passed.

    Next run = last_generated_at + schedule_interval_h.
    If the playlist has never been pushed (last_generated_at is None), we
    treat created_at as the base so it fires one interval after creation
    rather than immediately on first boot.

    This job runs every 15 minutes so the maximum push latency is 15 minutes
    past the user's chosen interval.
    """
    from datetime import timedelta
    from database import SessionLocal
    from models import UserPlaylist

    db = SessionLocal()
    try:
        now = datetime.now(timezone.utc)
        due_playlists = (
            db.query(UserPlaylist)
            .filter(UserPlaylist.schedule_enabled == True)  # noqa: E712
            .all()
        )

        if not due_playlists:
            return

        # Import push logic — reuse the same code path as the manual push endpoint
        from services.playlist_engine import generate_from_template
        from services.playlist_writer import (
            _add_to_playlist,
            _clear_playlist,
            _create_playlist,
            _find_playlist,
            _jellyfin_creds,
        )

        try:
            base_url, api_key = _jellyfin_creds(db)
        except RuntimeError as e:
            log.warning(f"UserPlaylist autopush skipped — Jellyfin not configured: {e}")
            return

        import httpx
        async with httpx.AsyncClient(timeout=10.0) as client:
            resp = await client.get(
                f"{base_url}/Users",
                headers={"X-Emby-Token": api_key},
            )
            if resp.status_code != 200:
                log.warning("UserPlaylist autopush: could not reach Jellyfin to get admin user ID")
                return
            users_json = resp.json()
            admin = next((u for u in users_json if u.get("Policy", {}).get("IsAdministrator")), None)
            jf_admin_id = (admin or (users_json[0] if users_json else None) or {}).get("Id")

        if not jf_admin_id:
            log.warning("UserPlaylist autopush: could not determine Jellyfin admin user ID")
            return

        from models import ManagedUser, PlaylistRunItem

        # Build a set of active user IDs once for the whole run so we can
        # cheaply skip orphaned playlists without a per-row DB query.
        active_user_ids: set[str] = {
            row.jellyfin_user_id
            for row in db.query(ManagedUser).filter_by(has_activated=True).all()
        }

        pushed = 0
        skipped = 0

        for playlist in due_playlists:
            try:
                # ── Ghost-user guard ───────────────────────────────────────
                # A playlist whose owner is no longer an active managed user
                # (deleted via the admin panel, or de-activated) must never
                # be pushed.  Without this check, de-activated users get
                # empty playlists created in Jellyfin on every autopush tick.
                if playlist.owner_user_id not in active_user_ids:
                    log.warning(
                        "UserPlaylist id=%d belongs to inactive/deleted user %s "
                        "— skipping autopush and disabling schedule",
                        playlist.id, playlist.owner_user_id,
                    )
                    # Disable the schedule so this warning only fires once
                    # rather than every 15 minutes until someone cleans up.
                    playlist.schedule_enabled = False
                    db.commit()
                    skipped += 1
                    continue

                interval = timedelta(hours=playlist.schedule_interval_h or 24)

                # Determine the base time for computing next_due
                if playlist.last_generated_at is not None:
                    base = playlist.last_generated_at
                    if base.tzinfo is None:
                        base = base.replace(tzinfo=timezone.utc)
                else:
                    # Never pushed — use created_at so it doesn't fire immediately
                    # on every boot before the user has ever manually pushed
                    base = playlist.created_at
                    if base is None:
                        base = now
                    if base.tzinfo is None:
                        base = base.replace(tzinfo=timezone.utc)

                next_due = base + interval

                if next_due > now:
                    skipped += 1
                    continue  # not yet due

                if playlist.template_id is None:
                    log.warning(
                        "UserPlaylist id=%d has no template, skipping autopush", playlist.id
                    )
                    skipped += 1
                    continue

                # Look up the owner's username
                user_row = db.query(ManagedUser).filter_by(
                    jellyfin_user_id=playlist.owner_user_id
                ).first()
                username = user_row.username if user_row else playlist.owner_user_id
                jf_name  = f"{playlist.base_name} - {username}"

                # Generate track list
                track_ids = await generate_from_template(
                    playlist.template_id, playlist.owner_user_id, db
                )

                # Push to Jellyfin
                existing_id = await _find_playlist(base_url, api_key, jf_name, jf_admin_id)
                if existing_id:
                    await _clear_playlist(base_url, api_key, existing_id, jf_admin_id)
                    await _add_to_playlist(base_url, api_key, existing_id, track_ids, jf_admin_id)
                    action = "updated"
                    jf_playlist_id = existing_id
                else:
                    jf_playlist_id = await _create_playlist(
                        base_url, api_key, jf_name, jf_admin_id, track_ids
                    )
                    action = "created"

                if not jf_playlist_id:
                    log.error(
                        "UserPlaylist autopush: Jellyfin op failed for playlist id=%d", playlist.id
                    )
                    skipped += 1
                    continue

                # Taste Engine: remember what we served so plays of it are
                # discounted (stops the playlist from reinforcing itself).
                try:
                    from services.taste.mixes import log_exposure
                    log_exposure(db, playlist.owner_user_id, track_ids,
                                 f"template:{playlist.template_id}")
                except Exception as _exc:
                    log.debug("exposure log failed: %s", _exc)

                # Stamp last_generated_at — this is the clock that drives the next push
                push_time = datetime.utcnow()
                playlist.last_generated_at = push_time
                playlist.last_track_count  = len(track_ids)
                # Do NOT touch updated_at — that's the user's edit timestamp,
                # not the push timestamp, and the frontend uses updated_at for
                # optimistic display.  last_generated_at is the correct field.

                db.add(PlaylistRunItem(
                    run_id=0,
                    user_id=playlist.owner_user_id,
                    username=username,
                    playlist_type="template",
                    playlist_name=jf_name,
                    jellyfin_playlist_id=jf_playlist_id or "",
                    tracks_added=len(track_ids),
                    action=action,
                    status="ok",
                    created_at=push_time,
                    user_playlist_id=playlist.id,
                ))

                db.commit()
                pushed += 1
                log.info(
                    "UserPlaylist autopush: id=%d (%s) → %d tracks, action=%s",
                    playlist.id, jf_name, len(track_ids), action,
                )

                # Brief pause between playlist pushes so Jellyfin can handle
                # other requests (auth, playback) between bulk write operations.
                await asyncio.sleep(0.5)

            except Exception as exc:
                log.error(
                    "UserPlaylist autopush failed for id=%d: %s", playlist.id, exc, exc_info=True
                )
                db.rollback()

        if pushed or skipped:
            log.info(
                "UserPlaylist autopush complete: %d pushed, %d not yet due", pushed, skipped
            )

    except Exception as exc:
        log.error("UserPlaylist autopush job crashed: %s", exc, exc_info=True)
    finally:
        db.close()


# ── Taste Engine v2: Smart Mixes ─────────────────────────────────────────────

SMART_MIX_JOB_ID = "smart_mixes"
_smart_mix_last_prune: datetime | None = None


async def _run_smart_mixes(force: bool = False, only_user: str | None = None):
    """
    Regenerate any Smart Mix whose refresh interval has passed, for every
    activated user, then (optionally) push changed mixes to Jellyfin.
    Runs every 20 minutes; each mix has its own cadence (see mixes.REFRESH_HOURS).
    """
    global _smart_mix_last_prune
    from database import SessionLocal
    from models import ManagedUser, AutomationSettings
    from services.taste.mixes import SHARED_USER, prune_exposures, refresh_holidays, refresh_user
    from services.taste.push import push_user_mixes

    db = SessionLocal()
    try:
        settings = db.query(AutomationSettings).first()
        push_enabled = True if settings is None else bool(
            getattr(settings, "smart_mix_push_enabled", True) in (True, 1, None))
        try:
            built = refresh_holidays(db)
            if built:
                log.info("Holiday mixes: rebuilt %s", ", ".join(built))
            if push_enabled:
                await push_user_mixes(db, SHARED_USER)
        except Exception as exc:
            log.error("Holiday mix refresh failed: %s", exc, exc_info=True)
            db.rollback()
        users = db.query(ManagedUser).filter_by(has_activated=True).all()
        for u in users:
            if only_user and u.jellyfin_user_id != only_user:
                continue
            try:
                built = refresh_user(db, u.jellyfin_user_id, force=force)
                if built:
                    log.info("Smart mixes for %s: rebuilt %s", u.username, ", ".join(built))
                if push_enabled:
                    await push_user_mixes(db, u.jellyfin_user_id)
            except Exception as exc:
                log.error("Smart mix refresh failed for %s: %s", u.username, exc, exc_info=True)
                db.rollback()
        now = datetime.utcnow()
        if _smart_mix_last_prune is None or now - _smart_mix_last_prune > timedelta(days=1):
            prune_exposures(db)
            _smart_mix_last_prune = now
    finally:
        db.close()


def _job_smart_mixes():
    asyncio.run(_run_smart_mixes())


DEEZER_JOB_ID = "deezer_enrichment"


def _job_deezer_enrichment():
    """Daily: free Deezer similar-artist + popularity data (no API key)."""
    from database import SessionLocal
    from services.deezer import enrich
    db = SessionLocal()
    try:
        enrich(db, max_artists=200)
    except Exception as exc:
        log.error("Deezer enrichment failed: %s", exc, exc_info=True)
    finally:
        db.close()


def _job_user_playlist_autopush():
    """Sync wrapper for the async autopush job — called by APScheduler."""
    asyncio.run(_run_user_playlist_autopush())


def _run_billboard_if_empty():
    """
    Run a billboard sync immediately if the table has never been populated.
    This ensures the dashboard shows chart data on first launch without waiting
    a full week for the scheduler to fire.
    """
    import threading
    from database import SessionLocal
    from models import BillboardChartEntry

    def _check_and_run():
        db = SessionLocal()
        try:
            count = db.query(BillboardChartEntry).count()
            if count == 0:
                log.info("Billboard table empty — running initial chart fetch...")
                from services.indexer import sync_billboard_chart
                sync_billboard_chart(db)
        except Exception as e:
            log.warning(f"Initial billboard fetch failed (non-fatal): {e}")
        finally:
            db.close()

    t = threading.Thread(target=_check_and_run, daemon=True, name="billboard-init")
    t.start()


def start_scheduler(db_session_factory):
    """
    Register all jobs and start the scheduler.
    Called once from the FastAPI lifespan in main.py.

    Jobs are registered with their default intervals first, then
    reschedule_automation_jobs() immediately corrects them from the database.
    The two-step approach ensures the scheduler is running before any
    database access, which avoids startup order issues.

    All scheduled functions are plain synchronous wrappers around their async
    implementations — see _sync_wrap(). This avoids the APScheduler/asyncio
    event loop mismatch that causes jobs to appear perpetually overdue.
    """

    # Register jobs with conservative defaults — reschedule() below will override
    scheduler.add_job(
        _job_run_index,
        trigger=IntervalTrigger(hours=6),
        id=INDEX_JOB_ID,
        replace_existing=True,
        misfire_grace_time=300,
    )
    scheduler.add_job(
        _job_discovery_refresh,
        trigger=IntervalTrigger(hours=24),
        id=DISCOVERY_JOB_ID,
        replace_existing=True,
        misfire_grace_time=600,
    )

    # UserPlaylist per-row auto-push — polls every 15 minutes
    # Actual push frequency is gated by each playlist's schedule_interval_h
    scheduler.add_job(
        _job_user_playlist_autopush,
        trigger=IntervalTrigger(minutes=15),
        id=USER_PLAYLIST_AUTOPUSH_ID,
        replace_existing=True,
        misfire_grace_time=300,
    )

    scheduler.add_job(
        _job_auto_download,
        trigger=IntervalTrigger(days=1),
        id=AUTO_DOWNLOAD_JOB_ID,
        replace_existing=True,
        misfire_grace_time=600,
    )

    scheduler.add_job(
        _job_billboard_refresh,
        trigger=IntervalTrigger(hours=168),  # weekly default
        id=BILLBOARD_JOB_ID,
        replace_existing=True,
        misfire_grace_time=3600,
    )

    scheduler.add_job(
        _job_enrichment,
        trigger=IntervalTrigger(hours=6),
        id=ENRICHMENT_JOB_ID,
        replace_existing=True,
        misfire_grace_time=3600,
    )

    scheduler.add_job(
        _job_popularity_cache_refresh,
        trigger=IntervalTrigger(hours=24),  # default; reschedule() below corrects from DB
        id=POPULARITY_CACHE_JOB_ID,
        replace_existing=True,
        misfire_grace_time=3600,
    )

    scheduler.add_job(
        _job_holiday_flags,
        trigger=IntervalTrigger(hours=24, start_date=datetime.now(timezone.utc)),
        id="holiday_flags",
        name="Holiday Flag Refresh",
        replace_existing=True,
    )

    # Playlist backup job — registered last; interval corrected from DB below
    scheduler.add_job(
        _job_playlist_backup,
        trigger=IntervalTrigger(hours=24),
        id=PLAYLIST_BACKUP_JOB_ID,
        replace_existing=True,
        misfire_grace_time=3600,
        name="Playlist auto-backup",
    )

    # Audio waveform analysis — BPM, key, energy, beat strength, time signature, acousticness
    scheduler.add_job(
        _job_audio_analysis,
        trigger=IntervalTrigger(hours=24),
        id=AUDIO_ANALYSIS_JOB_ID,
        replace_existing=True,
        misfire_grace_time=3600,
        name="Audio waveform analysis",
    )

    # Stale-job watchdog — runs every hour and resets any job that has been
    # stuck at running=True longer than _STALE_JOB_THRESHOLD_HOURS.
    scheduler.add_job(
        _job_stale_watchdog,
        trigger=IntervalTrigger(hours=1),
        id="stale_job_watchdog",
        replace_existing=True,
        name="Stale-job watchdog",
    )

    # Taste Engine v2 — Smart Mixes (each mix has its own cadence internally)
    scheduler.add_job(
        _job_smart_mixes,
        trigger=IntervalTrigger(minutes=20, start_date=datetime.now(timezone.utc) + timedelta(minutes=2)),
        id=SMART_MIX_JOB_ID,
        replace_existing=True,
        misfire_grace_time=600,
        name="Smart mixes",
    )

    scheduler.add_job(
        _job_deezer_enrichment,
        trigger=IntervalTrigger(hours=24, start_date=datetime.now(timezone.utc) + timedelta(minutes=10)),
        id=DEEZER_JOB_ID,
        replace_existing=True,
        misfire_grace_time=3600,
        name="Deezer similarity + popularity",
    )

    scheduler.start()

    # Auto-download starts paused — reschedule_automation_jobs will enable it
    # only if auto_download_enabled=True is saved in the database
    scheduler.pause_job(AUTO_DOWNLOAD_JOB_ID)
    log.info("Scheduler started (10 jobs registered, including user_playlist_autopush, playlist_backup, and stale-job watchdog).")

    # Run billboard sync immediately on first start if table is empty
    _run_billboard_if_empty()

    # Immediately apply stored settings so intervals are correct from the first run
    from database import SessionLocal
    db = SessionLocal()
    try:
        reschedule_automation_jobs(db)
        # Apply playlist backup settings from DB
        from playlist_backup_scheduler import reschedule_backup_job
        reschedule_backup_job(db)
    finally:
        db.close()


def reschedule_index_job(db):
    """
    Update only the indexer job interval.
    Called when the user changes index_interval_hours in the Automation settings.
    """
    s = _get_settings(db)
    from datetime import timedelta as _td
    _ix_interval = _td(hours=s.index_interval_hours)
    _ix_last     = getattr(s, "last_index", None)
    _now         = datetime.now(timezone.utc)
    if _ix_last is None:
        _ix_next = _now + _td(minutes=2)   # never run — fire soon after startup
    else:
        if _ix_last.tzinfo is None:
            _ix_last = _ix_last.replace(tzinfo=timezone.utc)
        _ix_next = _ix_last + _ix_interval
        if _ix_next < _now:
            _ix_next = _now + _td(minutes=2)  # overdue — run soon but not instantly
    scheduler.reschedule_job(
        INDEX_JOB_ID,
        trigger=IntervalTrigger(
            hours=s.index_interval_hours,
            start_date=_ix_next,
        ),
    )
    log.info(f"Index job rescheduled: every {s.index_interval_hours}h, next run {_ix_next.strftime('%H:%M UTC')}")


def reschedule_automation_jobs(db):
    """
    Apply current AutomationSettings to all scheduler jobs.

    Called:
      - On startup (after registering jobs with defaults)
      - When the user saves Automation settings in the UI
      - After any manual trigger that might change settings

    Disabled jobs are paused rather than removed so they can be re-enabled
    without re-registering.
    """
    s = _get_settings(db)

    # Indexer always runs — only the interval changes.
    # Use last_index to compute start_date so container restarts and settings saves
    # don't reset the clock and fire the index immediately every time.
    from datetime import timedelta as _td
    _ix_interval = _td(hours=s.index_interval_hours)
    _ix_last     = getattr(s, "last_index", None)
    _now_ix      = datetime.now(timezone.utc)
    if _ix_last is None:
        _ix_next = _now_ix + _td(minutes=2)
    else:
        if _ix_last.tzinfo is None:
            _ix_last = _ix_last.replace(tzinfo=timezone.utc)
        _ix_next = _ix_last + _ix_interval
        if _ix_next < _now_ix:
            _ix_next = _now_ix + _td(minutes=2)  # overdue — run soon but not instantly
    scheduler.reschedule_job(
        INDEX_JOB_ID,
        trigger=IntervalTrigger(
            hours=s.index_interval_hours,
            start_date=_ix_next,
        ),
    )

    # Discovery refresh — can be fully disabled
    if s.discovery_refresh_enabled:
        from datetime import timedelta as _td
        _disc_interval = _td(hours=s.discovery_refresh_interval_hours)
        _disc_last     = getattr(s, "last_discovery_refresh", None)
        _now           = datetime.now(timezone.utc)
        if _disc_last is None:
            _disc_next = _now + _td(minutes=2)   # never run — fire soon after startup
        else:
            if _disc_last.tzinfo is None:
                _disc_last = _disc_last.replace(tzinfo=timezone.utc)
            _disc_next = _disc_last + _disc_interval
            if _disc_next < _now:
                _disc_next = _now + _td(minutes=2)
        scheduler.reschedule_job(
            DISCOVERY_JOB_ID,
            trigger=IntervalTrigger(
                hours=s.discovery_refresh_interval_hours,
                start_date=_disc_next,
            ),
        )
        try:
            scheduler.resume_job(DISCOVERY_JOB_ID)
        except Exception:
            pass
    else:
        try:
            scheduler.pause_job(DISCOVERY_JOB_ID)
        except Exception:
            pass

    # Auto-download — disabled by default; interval = cooldown_days
    # The job itself also enforces the cooldown internally as a safety net.
    auto_dl_enabled = getattr(s, "auto_download_enabled", False)
    cooldown_days   = getattr(s, "auto_download_cooldown_days", 7) or 1
    if auto_dl_enabled:
        from datetime import timedelta as _td
        interval = _td(days=cooldown_days)
        now      = datetime.now(timezone.utc)
        last_run = getattr(s, "last_auto_download", None)

        if last_run is None:
            # Never run — schedule one interval from now so it doesn't fire immediately
            next_run = now + interval
        else:
            # Base next run on last_run + interval, not on now + interval.
            # This way container restarts and settings saves don't reset the clock —
            # if the job ran 3 days ago with a 7-day cooldown it stays due in 4 days,
            # not pushed back to 7 days from now.
            if last_run.tzinfo is None:
                last_run = last_run.replace(tzinfo=timezone.utc)
            next_run = last_run + interval
            # If overdue (next_run in the past), run shortly after startup
            if next_run < now:
                next_run = now + _td(minutes=5)

        scheduler.reschedule_job(
            AUTO_DOWNLOAD_JOB_ID,
            trigger=IntervalTrigger(days=cooldown_days, start_date=next_run),
        )
        try:
            scheduler.resume_job(AUTO_DOWNLOAD_JOB_ID)
        except Exception:
            pass
        log.info(
            f"Auto-download scheduled: every {cooldown_days}d, "
            f"next run {next_run.strftime('%Y-%m-%d %H:%M UTC')}"
        )
    else:
        try:
            scheduler.pause_job(AUTO_DOWNLOAD_JOB_ID)
        except Exception:
            pass

    # Billboard chart refresh — weekly by default
    billboard_enabled  = getattr(s, "billboard_refresh_enabled", True)
    billboard_interval = getattr(s, "billboard_refresh_interval_hours", 168) or 168
    if billboard_enabled:
        from datetime import timedelta as _td
        _bb_interval = _td(hours=billboard_interval)
        _bb_last     = getattr(s, "last_billboard_refresh", None)
        _now         = datetime.now(timezone.utc)
        if _bb_last is None:
            _bb_next = _now + _td(minutes=1)   # run soon if never run
        else:
            if _bb_last.tzinfo is None:
                _bb_last = _bb_last.replace(tzinfo=timezone.utc)
            _bb_next = _bb_last + _bb_interval
            if _bb_next < _now:
                _bb_next = _now + _td(minutes=1)
        try:
            scheduler.reschedule_job(
                BILLBOARD_JOB_ID,
                trigger=IntervalTrigger(hours=billboard_interval, start_date=_bb_next),
            )
            scheduler.resume_job(BILLBOARD_JOB_ID)
        except Exception:
            pass
    else:
        try:
            scheduler.pause_job(BILLBOARD_JOB_ID)
        except Exception:
            pass

    # Enrichment — always enabled, interval from AutomationSettings
    enrich_interval = getattr(s, "enrichment_interval_hours", 48) or 48
    try:
        scheduler.reschedule_job(
            ENRICHMENT_JOB_ID,
            trigger=IntervalTrigger(hours=enrich_interval),
        )
        scheduler.resume_job(ENRICHMENT_JOB_ID)
    except Exception:
        pass

    # Popularity cache refresh — always enabled, last-run-based scheduling
    pop_cache_interval = getattr(s, "popularity_cache_refresh_interval_hours", 24) or 24
    _pc_last = getattr(s, "last_popularity_cache_refresh", None)
    _now = datetime.now(timezone.utc)
    from datetime import timedelta as _td
    if _pc_last is None:
        # Never run — fire shortly after startup so new installs populate quickly
        _pc_next = _now + _td(minutes=10)
    else:
        if _pc_last.tzinfo is None:
            _pc_last = _pc_last.replace(tzinfo=timezone.utc)
        _pc_next = _pc_last + _td(hours=pop_cache_interval)
        if _pc_next < _now:
            _pc_next = _now + _td(minutes=10)
    try:
        scheduler.reschedule_job(
            POPULARITY_CACHE_JOB_ID,
            trigger=IntervalTrigger(hours=pop_cache_interval, start_date=_pc_next),
        )
        scheduler.resume_job(POPULARITY_CACHE_JOB_ID)
    except Exception:
        pass

    # Audio analysis — enabled/disabled, last-run-based scheduling
    audio_enabled  = getattr(s, "audio_analysis_enabled", True)
    audio_interval = getattr(s, "audio_analysis_interval_hours", 24) or 24
    if audio_enabled:
        from datetime import timedelta as _td
        _aa_last = getattr(s, "last_audio_analysis", None)
        _now_aa  = datetime.now(timezone.utc)
        if _aa_last is None:
            _aa_next = _now_aa + _td(hours=1)  # first run: 1h after startup
        else:
            if _aa_last.tzinfo is None:
                _aa_last = _aa_last.replace(tzinfo=timezone.utc)
            _aa_next = _aa_last + _td(hours=audio_interval)
            if _aa_next < _now_aa:
                _aa_next = _now_aa + _td(minutes=5)
        try:
            scheduler.reschedule_job(
                AUDIO_ANALYSIS_JOB_ID,
                trigger=IntervalTrigger(hours=audio_interval, start_date=_aa_next),
            )
            scheduler.resume_job(AUDIO_ANALYSIS_JOB_ID)
        except Exception:
            pass
    else:
        try:
            scheduler.pause_job(AUDIO_ANALYSIS_JOB_ID)
        except Exception:
            pass

    log.info(
        f"Automation rescheduled: index={s.index_interval_hours}h | "
        f"discovery={'on' if s.discovery_refresh_enabled else 'off'} "
        f"({s.discovery_refresh_interval_hours}h) | "
        f"user_playlist_autopush=on (poll every 15m) | "
        f"auto_download={'on' if auto_dl_enabled else 'off'} "
        f"(every {cooldown_days}d) | "
        f"billboard={'on' if billboard_enabled else 'off'} "
        f"(every {billboard_interval}h) | "
        f"enrichment=on (every {enrich_interval}h) | "
        f"popularity_cache=on (every {pop_cache_interval}h) | "
        f"audio_analysis={'on' if audio_enabled else 'off'} "
        f"(every {audio_interval}h)"
    )


async def trigger_index_now():
    """
    Immediately fire the indexer outside of its normal schedule.
    Called by the manual "Index Now" button in the UI via the automation router.
    """
    from services.indexer import run_full_index
    log.info("Manual index triggered.")
    await run_full_index()


def get_job_status() -> dict:
    """
    Return the next scheduled run time for all registered jobs.
    next_run is None when a job is paused.
    Used by the Dashboard and the Automation page to show upcoming run times.
    """
    statuses = {}
    for job in scheduler.get_jobs():
        statuses[job.id] = {
            "next_run": job.next_run_time.isoformat() if job.next_run_time else None,
            "paused":   job.next_run_time is None,
            "name":     job.name or job.id,
        }
    return statuses
