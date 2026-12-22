"""
Smart Mixes — Spotify-style, auto-refreshing mixes built on the TasteModel.

  your_mix         "Your Mix"          every 4h   blend of everything; car default
  daily_1..4       "<Genre> Mix"       daily      one per taste cluster
  on_repeat        "On Repeat"         daily      what you're into right now
  rediscover       "Rediscover"        daily      loved, not heard in 60+ days
  discover_weekly  "Discover Weekly"   Mondays    unheard tracks from your library
  new_arrivals     "New Arrivals"      daily      recently added, ranked for you
  holiday_<slug>   "Christmas" etc.    daily      every song tagged for the holiday in
                                                  Jellyfin, shuffled; in season only, and
                                                  shared by everyone (see refresh_holidays)

Radio (artist / track seeded) is built on demand and not persisted.

Every generated track is logged to MixExposure so the model can discount
plays of things JellyDJ itself served and so we can measure coverage.
"""
from __future__ import annotations

import json
import logging
import random
from dataclasses import dataclass
from datetime import date, datetime, timedelta, timezone
from typing import Optional

from sqlalchemy.orm import Session

from services.taste.clusters import Cluster, build_clusters, neighbours
from services.taste.model import (
    TasteModel, TrackTaste, get_model, invalidate, is_discoverable, norm_artist,
)
from services.taste.selection import Picked, SelectionState, interleave, pick, space_artists

log = logging.getLogger(__name__)


@dataclass
class MixResult:
    key: str
    kind: str
    title: str
    subtitle: str
    description: str
    items: list[Picked]
    position: int = 0

    @property
    def item_ids(self) -> list[str]:
        return [p.track.item_id for p in self.items]

    def cover_ids(self, n: int = 4) -> list[str]:
        seen_albums, out = set(), []
        for p in self.items:
            if p.track.album_key in seen_albums:
                continue
            seen_albums.add(p.track.album_key)
            out.append(p.track.item_id)
            if len(out) >= n:
                break
        return out


REFRESH_HOURS = {
    "your_mix": 4,
    "daily": 24,
    "on_repeat": 24,
    "rediscover": 24,
    "new_arrivals": 24,
    "discover_weekly": 24 * 7,
    "library_hits": 24,
}


def _kind_of(key: str) -> str:
    return "daily" if key.startswith("daily_") else key


# ── Pools ────────────────────────────────────────────────────────────────────

def _familiar(model: TasteModel, keys: Optional[set[str]] = None, min_mean: float = 0.6):
    return [t for t in model.heard()
            if t.pos > 0 and t.mean >= min_mean and (keys is None or t.artist_key in keys)]


def _rediscover(model: TasteModel, keys: Optional[set[str]] = None, days: float = 60):
    out = []
    for t in model.heard():
        if t.pos < 1.0 or t.mean < 0.65:
            continue
        d = t.days_since_played
        if d is None or d < days:
            continue
        if keys is not None and t.artist_key not in keys:
            continue
        out.append(t)
    return out


def _deep_cuts(model: TasteModel, keys: set[str]):
    return [t for t in model.tracks.values() if t.artist_key in keys and is_discoverable(t)]


def _explore(model: TasteModel, max_artist_pos: float = 2.0):
    """Unheard tracks by artists the user barely knows."""
    out = []
    for t in model.tracks.values():
        if not is_discoverable(t):
            continue
        a = model.artists.get(t.artist_key)
        if a is not None and a.pos > max_artist_pos:
            continue
        out.append(t)
    return out


def _liked_boost(t: TrackTaste) -> float:
    """
    For familiar slots: sharpen preference so fatigue rotates *among* the
    favourites instead of dropping to so-so tracks.  Heavy listeners have
    hundreds of heard tracks with mean > 0.9; without this, a small fatigue
    penalty on a 0.98 track let a fresh 0.75 track win.  (0.98³ ≈ 0.94,
    0.75³ ≈ 0.42.)
    """
    return t.mean ** 3


def _prior_boost(t: TrackTaste) -> float:
    """For unheard pools: lean harder on the prior so weak matches lose."""
    return t.prior_mean ** 1.5


# ── Builders ─────────────────────────────────────────────────────────────────

def build_your_mix(model: TasteModel, rng: random.Random, batch_used: set[str],
                   size: int = 50) -> MixResult:
    st = SelectionState(batch_used=batch_used)
    rot = model.artist_rotation
    top_keys = {a.key for a in model.top_artists(25)}
    familiar = pick(_familiar(model), round(size * 0.55), rng, st, "familiar", artist_cap=2,
                    boost=_liked_boost, artist_rotation=rot)
    redisc = pick(_rediscover(model), round(size * 0.15), rng, st, "rediscover", artist_cap=2,
                  artist_rotation=rot)
    deep = pick(_deep_cuts(model, top_keys), round(size * 0.15), rng, st, "deep",
                artist_cap=2, boost=_prior_boost, artist_rotation=rot)
    explore = pick(_explore(model), round(size * 0.15), rng, st, "explore",
                   artist_cap=1, boost=_prior_boost)
    items = interleave([familiar, redisc, deep, explore])
    items = _top_up(items, model, rng, st, size)
    return MixResult("your_mix", "your_mix", "Your Mix",
                     "Favourites, rediscoveries and a few new finds",
                     "Rebuilt every few hours so every drive feels fresh.",
                     space_artists(items))


# Daily Mix artist caps (totals for the whole 50-track mix).  Kept low so a
# mix spans 20+ artists; the old 5/6/8 caps let one artist take 8 slots.
DAILY_ARTIST_CAP = 3
DAILY_ARTIST_CAP_THIN = 4      # only if the cluster is too small to fill the mix
FAMILIAR_ROTATION_DAYS = 3     # a profile's familiar songs rotate over ~this many days
DAILY_MIN_FAMILIAR = 12        # …but every Daily Mix keeps at least this many


def build_daily_mix(model: TasteModel, cluster: Cluster, index: int, rng: random.Random,
                    batch_used: set[str], size: int = 50) -> MixResult:
    st = SelectionState(batch_used=batch_used)
    rot = model.artist_rotation
    keys = cluster.keys
    near = set(neighbours(model, keys, limit=40))
    cap = DAILY_ARTIST_CAP
    fam_pool = _familiar(model, keys, min_mean=0.55)
    # Small taste profiles have few familiar songs; using 27 of 60 every day
    # repeated half the mix daily.  Use at most ~1/FAMILIAR_ROTATION_DAYS of
    # the pool per day and give the spare slots to deep cuts and neighbours.
    n_fam = min(round(size * 0.55), max(DAILY_MIN_FAMILIAR, len(fam_pool) // FAMILIAR_ROTATION_DAYS))
    spare = round(size * 0.55) - n_fam
    familiar = pick(fam_pool, n_fam, rng, st,
                    "familiar", artist_cap=cap, boost=_liked_boost, artist_rotation=rot)
    redisc = pick(_rediscover(model, keys, days=45), round(size * 0.10), rng, st,
                  "rediscover", artist_cap=cap, artist_rotation=rot)
    deep = pick(_deep_cuts(model, keys), round(size * 0.20) + spare // 2, rng, st, "deep",
                artist_cap=cap, boost=_prior_boost, artist_rotation=rot)
    near_pool = [t for t in model.selectable() if t.artist_key in near
                 and (t.is_heard or is_discoverable(t))]
    nb = pick(near_pool, round(size * 0.15) + spare - spare // 2, rng, st, "explore",
              artist_cap=2, boost=_prior_boost, artist_rotation=rot)
    items = interleave([familiar, redisc, deep, nb])
    pool_keys = keys | near
    fill_pool = [t for t in model.selectable() if t.artist_key in pool_keys
                 and (t.is_heard or is_discoverable(t))]
    # Top up: first within the normal cap, then (small clusters only) one more each.
    for fill_cap in (cap, DAILY_ARTIST_CAP_THIN):
        if len(items) >= size:
            break
        items += pick(fill_pool, size - len(items), rng, st, "familiar",
                      artist_cap=fill_cap, artist_rotation=rot,
                      boost=lambda t: _liked_boost(t) if t.is_heard else _prior_boost(t))
    names = [a.name for a in cluster.artists[:3]]
    title = f"{cluster.label} Mix" if cluster.label else f"Daily Mix {index}"
    subtitle = ", ".join(names) + (" and more" if len(cluster.artists) > 3 else "")
    return MixResult(f"daily_{index}", "daily", title, subtitle,
                     f"Built around {subtitle}.", space_artists(items), position=index)


def build_on_repeat(model: TasteModel, rng: random.Random, batch_used: set[str],
                    size: int = 30) -> MixResult:
    st = SelectionState()   # intentionally ignores batch overlap and fatigue
    pool = [t for t in model.heard() if t.plays_60d >= 2 and t.mean >= 0.55]
    items = pick(pool, size, rng, st, "familiar", artist_cap=4, use_fatigue=False,
                 boost=lambda t: 1.0 + 0.15 * min(t.plays_60d, 10))
    return MixResult("on_repeat", "on_repeat", "On Repeat",
                     "The songs you can't stop playing", "Your most-played lately.",
                     items)


def build_rediscover(model: TasteModel, rng: random.Random, batch_used: set[str],
                     size: int = 40) -> MixResult:
    st = SelectionState(batch_used=batch_used)
    items = pick(_rediscover(model), size, rng, st, "rediscover", artist_cap=2)
    return MixResult("rediscover", "rediscover", "Rediscover",
                     "Old favourites you haven't heard in a while",
                     "Tracks you loved that slipped out of rotation.", space_artists(items))


def build_discover_weekly(model: TasteModel, rng: random.Random, batch_used: set[str],
                          size: int = 30) -> MixResult:
    st = SelectionState(batch_used=batch_used)
    new_artists = pick(_explore(model), round(size * 0.75), rng, st, "explore",
                       artist_cap=1, album_cap=1, boost=_prior_boost)
    top_keys = {a.key for a in model.top_artists(30)}
    deep = pick(_deep_cuts(model, top_keys), size - len(new_artists), rng, st, "deep",
                artist_cap=1, album_cap=1, boost=_prior_boost)
    items = interleave([new_artists, deep])
    return MixResult("discover_weekly", "discover_weekly", "Discover Weekly",
                     "Music from your library you haven't heard yet",
                     "Picked for you every Monday.", items)


def build_new_arrivals(model: TasteModel, rng: random.Random, batch_used: set[str],
                       size: int = 40, days: int = 45) -> MixResult:
    st = SelectionState(batch_used=batch_used)
    cutoff = datetime.utcnow() - timedelta(days=days)
    pool = [t for t in model.selectable() if t.date_added and t.date_added >= cutoff
            and (t.duration_s is None or t.duration_s >= 60)]
    items = pick(pool, size, rng, st, "fresh", artist_cap=3, album_cap=4,
                 boost=lambda t: (t.prior_mean if not t.is_heard else t.mean) ** 1.2)
    return MixResult("new_arrivals", "new_arrivals", "New Arrivals",
                     "Fresh additions to the library, ranked for you",
                     f"Added in the last {days} days.", space_artists(items))


def build_library_hits(model: TasteModel, rng: random.Random, batch_used: set[str],
                       size: int = 50) -> MixResult:
    """Cold start: the library's most popular tracks, nudged by any taste we have."""
    st = SelectionState(batch_used=batch_used)
    pool = [t for t in model.selectable()
            if (t.duration_s is None or t.duration_s >= 60)]
    items = pick(pool, size, rng, st, "explore", artist_cap=2, use_fatigue=True,
                 boost=lambda t: (0.25 + (t.popularity or 0) / 100.0) ** 2 * (t.mean / 0.35))
    return MixResult("library_hits", "library_hits", "Library Hits",
                     "The biggest songs in your library",
                     "A starting point while JellyDJ learns your taste.", space_artists(items))


# ── Holiday mixes ───────────────────────────────────────────────────────────
#
# Christmas is Christmas: these belong to the household, not to one listener.
# Each is stored once, under SHARED_USER, and mirrored to one Jellyfin playlist.

HOLIDAY_PREFIX = "holiday_"
SHARED_USER = "shared"      # SmartMix.user_id of mixes everyone sees


def visible_mixes(db: Session, user_id: str):
    """Query for the mixes a user sees: their own plus the shared ones."""
    from models import SmartMix
    return db.query(SmartMix).filter(SmartMix.user_id.in_([user_id, SHARED_USER]))


def build_holiday_mix(db: Session, slug: str, rng: random.Random,
                      position: int = -1) -> MixResult:
    """
    Every song tagged for one holiday, freshly shuffled.  No size cap and no
    personal taste, dislikes or cooldowns; only albums excluded from JellyDJ stay
    out.  Negative positions list it first while in season.
    """
    from models import LibraryTrack
    from services.holiday import HOLIDAY_TITLES
    from services.playlist_utils import get_excluded_item_ids
    excluded = get_excluded_item_ids(db)
    items = []
    for r in db.query(LibraryTrack).filter(LibraryTrack.jellyfin_holiday == slug,
                                           LibraryTrack.missing_since.is_(None)):
        if r.jellyfin_item_id in excluded:
            continue
        artist = r.artist_name or r.album_artist or ""
        items.append(Picked(TrackTaste(
            item_id=r.jellyfin_item_id, track_name=r.track_name or "", artist=artist,
            artist_key=norm_artist(artist), album=r.album_name or "",
            album_key=r.jellyfin_album_id or r.album_name or "", album_id=r.jellyfin_album_id,
            duration_s=None, date_added=r.date_added, year=r.year), "holiday"))
    rng.shuffle(items)
    title = HOLIDAY_TITLES[slug]
    return MixResult(f"{HOLIDAY_PREFIX}{slug}", "holiday", title,
                     f"{title} songs, shuffled daily",
                     "Every song tagged for the holiday in Jellyfin.",
                     space_artists(items), position=position)


def refresh_holidays(db: Session, now: Optional[datetime] = None,
                     rng: Optional[random.Random] = None) -> list[str]:
    """
    Retire holiday mixes that are over and reshuffle the ones not yet built
    today (local midnight, not every 24 h).  Returns the keys built.
    """
    from models import SmartMix
    from services.holiday import active_playlist_holidays
    today = _local_date(now or datetime.utcnow())
    active = active_playlist_holidays(db, today)
    keys = {f"{HOLIDAY_PREFIX}{s}" for s in active}
    current: dict[str, SmartMix] = {}
    for row in db.query(SmartMix).filter_by(kind="holiday").all():
        # v1.10.0 made one per user; those are retired like an ended season.
        if row.user_id == SHARED_USER and row.mix_key in keys:
            current[row.mix_key] = row
        elif row.jellyfin_playlist_id:
            # Hide it, but keep the row so the push step can still find and
            # remove the Jellyfin playlist; it deletes the row afterwards.
            row.item_ids = row.cover_item_ids = "[]"
        else:
            db.delete(row)
    db.commit()

    built = []
    for i, slug in enumerate(active):
        row = current.get(f"{HOLIDAY_PREFIX}{slug}")
        if row is None or row.generated_at is None or _local_date(row.generated_at) != today:
            built.append(build_holiday_mix(db, slug, rng or random.Random(), i - len(active)))
    if built:
        save_mixes(db, SHARED_USER, built)
    return [m.key for m in built]


def _local_date(utc_naive: datetime) -> date:
    return utc_naive.replace(tzinfo=timezone.utc).astimezone().date()


COLD_START_HEARD = 25


def build_radio(model: TasteModel, *, seed_artist: Optional[str] = None,
                seed_item: Optional[str] = None, size: int = 50,
                rng: Optional[random.Random] = None) -> MixResult:
    rng = rng or random.Random()
    seed_track = model.tracks.get(seed_item) if seed_item else None
    akey = seed_track.artist_key if seed_track else norm_artist(seed_artist or "")
    keys = {akey} | set(neighbours(model, {akey}, limit=15))
    st = SelectionState()
    head: list[Picked] = []
    if seed_track:
        head = [Picked(seed_track, "seed")]
        st.used.add(seed_track.item_id)
        st.artist_counts[seed_track.artist_key] += 1
    seed_pool = [t for t in model.selectable() if t.artist_key == akey
                 and (t.is_heard or is_discoverable(t))]
    near_pool = [t for t in model.selectable() if t.artist_key in keys and t.artist_key != akey
                 and (t.is_heard or is_discoverable(t))]
    a = pick(seed_pool, round(size * 0.3), rng, st, "familiar", artist_cap=size)
    b = pick(near_pool, size - len(a) - len(head), rng, st, "explore", artist_cap=3,
             boost=lambda t: t.mean if t.is_heard else t.prior_mean)
    items = head + space_artists(interleave([b, a]))
    name = seed_track.artist if seed_track else (model.artists.get(akey).name
                                                if akey in model.artists else seed_artist or "")
    return MixResult(f"radio:{akey}", "radio", f"{name} Radio",
                     f"{name} and similar artists", "", items)


def _top_up(items: list[Picked], model: TasteModel, rng: random.Random,
            st: SelectionState, size: int) -> list[Picked]:
    if len(items) >= size:
        return items[:size]
    extra = pick(_familiar(model, min_mean=0.45), size - len(items), rng, st, "familiar",
                 artist_cap=3)
    return items + extra


# ── Batch generation, persistence, exposure ─────────────────────────────────

# One Daily Mix per taste profile (see clusters.py), like Spotify: a listener
# with Pop, Classic Rock and Indie Folk sides gets three.  Capped so the home
# screen stays manageable; clusters under 4 % of listening don't get one.
MAX_DAILY = 8


def dedupe_titles(dailies: list[tuple[MixResult, Cluster]]) -> None:
    """
    Make Daily Mix titles unique, in place.  Two "Pop Mix" clusters from
    different decades become "2000s Pop Mix" / "2020s Pop Mix"; otherwise the
    second becomes "Pop Mix 2".  (The subtitle always lists the artists.)
    """
    by_title: dict[str, list[tuple[MixResult, Cluster]]] = {}
    for m, c in dailies:
        by_title.setdefault(m.title, []).append((m, c))
    for title, group in by_title.items():
        if len(group) < 2:
            continue
        decades = [(c.era // 10) * 10 if c.era else None for _, c in group]
        if None not in decades and len(set(decades)) == len(decades):
            for (m, _), d in zip(group, decades):
                m.title = f"{d}s {title}"
        else:
            for n, (m, _) in enumerate(group[1:], start=2):
                m.title = f"{title} {n}"


def build_all(model: TasteModel, rng: Optional[random.Random] = None,
              keys: Optional[set[str]] = None, max_daily: int = MAX_DAILY) -> list[MixResult]:
    """Build every mix (or only `keys`) for one user, de-overlapping across mixes."""
    rng = rng or random.Random()
    batch_used: set[str] = set()
    out: list[MixResult] = []

    def want(k: str) -> bool:
        return keys is None or k in keys or (k.startswith("daily_") and "daily" in keys)

    def add(m: MixResult):
        out.append(m)
        batch_used.update(m.item_ids)

    if want("your_mix"):
        add(build_your_mix(model, rng, batch_used))
    if any(want(f"daily_{i}") for i in range(1, max_daily + 1)):
        dailies = []
        for i, c in enumerate(build_clusters(model, max_clusters=max_daily), start=1):
            if want(f"daily_{i}"):
                m = build_daily_mix(model, c, i, rng, batch_used)
                dailies.append((m, c))
                add(m)
        dedupe_titles(dailies)
    if want("on_repeat"):
        add(build_on_repeat(model, rng, batch_used))
    if want("discover_weekly"):
        add(build_discover_weekly(model, rng, batch_used))
    if want("new_arrivals"):
        add(build_new_arrivals(model, rng, batch_used))
    if want("rediscover"):
        add(build_rediscover(model, rng, batch_used))
    if want("library_hits") or (keys is None and len(model.heard()) < COLD_START_HEARD):
        add(build_library_hits(model, rng, batch_used))

    order = (["your_mix"] + [f"daily_{i}" for i in range(1, MAX_DAILY + 1)]
             + ["discover_weekly", "on_repeat", "new_arrivals", "rediscover", "library_hits"])
    for m in out:
        m.position = order.index(m.key) if m.key in order else 99
    # Empty/thin mixes are returned too: they're saved (so their refresh clock
    # advances) but hidden by the API until they reach MIN_ITEMS.
    return sorted(out, key=lambda m: m.position)


MIN_ITEMS = 8


def is_visible(kind: str, n_items: int) -> bool:
    """Thin mixes are stored (to keep their refresh clock) but not shown."""
    if kind == "holiday":       # hand-tagged, so even a few songs are wanted
        return n_items >= 1
    return n_items >= (5 if kind == "on_repeat" else MIN_ITEMS)


def due_keys(db: Session, user_id: str, now: Optional[datetime] = None) -> set[str]:
    """Mix keys whose refresh interval has passed (or that don't exist yet)."""
    from models import SmartMix
    now = now or datetime.utcnow()
    existing = {m.mix_key: m for m in db.query(SmartMix).filter_by(user_id=user_id).all()}
    due: set[str] = set()
    for base in ("your_mix", "on_repeat", "rediscover", "new_arrivals", "discover_weekly"):
        m = existing.get(base)
        if m is None or m.generated_at is None:
            due.add(base)
            continue
        if base == "discover_weekly":
            monday = (now - timedelta(days=now.weekday())).replace(hour=0, minute=0, second=0,
                                                                     microsecond=0)
            if m.generated_at < monday:
                due.add(base)
        elif now - m.generated_at >= timedelta(hours=REFRESH_HOURS[base]):
            due.add(base)
    lh = existing.get("library_hits")
    if lh is not None and (lh.generated_at is None or
                           now - lh.generated_at >= timedelta(hours=REFRESH_HOURS["library_hits"])):
        due.add("library_hits")
    dailies = [m for k, m in existing.items() if k.startswith("daily_")]
    if not dailies or any(m.generated_at is None or
                          now - m.generated_at >= timedelta(hours=REFRESH_HOURS["daily"])
                          for m in dailies):
        due.add("daily")
    return due


def save_mixes(db: Session, user_id: str, mixes: list[MixResult],
               replaced_kinds: Optional[set[str]] = None) -> None:
    """Upsert SmartMix rows and log exposures. Stale daily mixes are removed."""
    from models import SmartMix, MixExposure
    now = datetime.utcnow()
    existing = {m.mix_key: m for m in db.query(SmartMix).filter_by(user_id=user_id).all()}
    new_keys = {m.key for m in mixes}
    for m in mixes:
        visible = is_visible(m.kind, len(m.items))
        row = existing.get(m.key)
        if row is None:
            row = SmartMix(user_id=user_id, mix_key=m.key)
            db.add(row)
        row.kind = m.kind
        row.title = m.title
        row.subtitle = m.subtitle
        row.description = m.description
        row.item_ids = json.dumps(m.item_ids)
        row.cover_item_ids = json.dumps(m.cover_ids())
        row.position = m.position
        row.generated_at = now
        # Holiday mixes serve the whole tagged set every day; logging that would
        # swamp the variety stats and the artist rotation of the other mixes.
        for p in (m.items if visible and m.kind != "holiday" else ()):
            db.add(MixExposure(user_id=user_id, jellyfin_item_id=p.track.item_id,
                               mix_key=m.key, slot=p.slot, exposed_at=now))
    # If we regenerated the daily mixes and there are now fewer clusters,
    # remove the leftovers so the UI doesn't show a stale Daily Mix 4.
    if replaced_kinds and "daily" in replaced_kinds:
        for k, row in existing.items():
            if k.startswith("daily_") and k not in new_keys:
                db.delete(row)
    db.commit()


def refresh_user(db: Session, user_id: str, force: bool = False,
                 rng: Optional[random.Random] = None) -> list[str]:
    """Regenerate due (or all, with force) mixes for one user. Returns keys built."""
    keys = None if force else due_keys(db, user_id)
    if keys is not None and not keys:
        return []
    invalidate(user_id)
    model = get_model(db, user_id)
    mixes = build_all(model, rng=rng, keys=keys)
    kinds = {"daily"} if keys is None or "daily" in keys else set()
    save_mixes(db, user_id, mixes, replaced_kinds=kinds)
    return [m.key for m in mixes]


def prune_exposures(db: Session, days: int = 120) -> int:
    from models import MixExposure
    cutoff = datetime.utcnow() - timedelta(days=days)
    n = db.query(MixExposure).filter(MixExposure.exposed_at < cutoff).delete()
    db.commit()
    return n


def log_exposure(db: Session, user_id: str, item_ids: list[str], mix_key: str,
                 slot: Optional[str] = None) -> None:
    from models import MixExposure
    now = datetime.utcnow()
    for iid in item_ids:
        db.add(MixExposure(user_id=user_id, jellyfin_item_id=iid, mix_key=mix_key,
                           slot=slot, exposed_at=now))
    db.commit()


# ── Diagnostics ──────────────────────────────────────────────────────────────

def diagnostics(db: Session, user_id: str, days: int = 30) -> dict:
    """
    Echo-chamber health for one user over the last N days:
      surfaced_unique   distinct tracks JellyDJ served
      surfaced_total    total placements
      repeat_ratio      placements per distinct track (lower = more variety)
      played_share      share of distinct surfaced tracks the user then played
      discovery_share   share of placements that were unheard-at-the-time slots
      discovery_hit     share of surfaced discovery tracks completed afterwards
    """
    from models import MixExposure, PlaybackEvent
    since = datetime.utcnow() - timedelta(days=days)
    exp = db.query(MixExposure.jellyfin_item_id, MixExposure.slot, MixExposure.exposed_at).filter(
        MixExposure.user_id == user_id, MixExposure.exposed_at >= since).all()
    ev = db.query(PlaybackEvent.jellyfin_item_id, PlaybackEvent.was_skip,
                  PlaybackEvent.completion_pct, PlaybackEvent.received_at).filter(
        PlaybackEvent.user_id == user_id, PlaybackEvent.received_at >= since).all()
    first_exposed: dict[str, datetime] = {}
    disc_ids: set[str] = set()
    for e in exp:
        if e.jellyfin_item_id not in first_exposed or e.exposed_at < first_exposed[e.jellyfin_item_id]:
            first_exposed[e.jellyfin_item_id] = e.exposed_at
        if e.slot in ("deep", "explore", "fresh"):
            disc_ids.add(e.jellyfin_item_id)
    played, completed = set(), set()
    skips = total = 0
    for e in ev:
        fe = first_exposed.get(e.jellyfin_item_id)
        if fe is None or e.received_at < fe:
            continue
        total += 1
        played.add(e.jellyfin_item_id)
        if e.was_skip:
            skips += 1
        else:
            try:
                if float(e.completion_pct or 0) >= 0.8:
                    completed.add(e.jellyfin_item_id)
            except (TypeError, ValueError):
                pass
    uniq = len(first_exposed)
    return {
        "days": days,
        "surfaced_total": len(exp),
        "surfaced_unique": uniq,
        "repeat_ratio": round(len(exp) / uniq, 2) if uniq else None,
        "played_share": round(len(played) / uniq, 3) if uniq else None,
        "skip_rate_on_surfaced": round(skips / total, 3) if total else None,
        "discovery_share": round(sum(1 for e in exp if e.slot in ("deep", "explore", "fresh"))
                                 / len(exp), 3) if exp else None,
        "discovery_hit": round(len(completed & disc_ids) / len(disc_ids), 3) if disc_ids else None,
    }
