"""
TasteModel — per-user estimate of "how much will this person enjoy this track
right now?"

Two independent quantities per track:

  preference  Beta(alpha, beta) posterior over P(user enjoys the track).
              mean = alpha / (alpha + beta).  Few observations → wide
              distribution → Thompson sampling explores it; many → narrow.

  fatigue     0..1 multiplier: how "worn out" the track is from recent
              listening.  Loved tracks recover over days, so they rotate back
              instead of being picked every single time.

Evidence (decays with age so taste can drift):
  + completed play (>= 80 %)                  +1.0
      … if JellyDJ itself served the track     ×0.6  (exposure discount)
  + partial play that wasn't a skip            +0.3
  + historic Jellyfin plays not covered by
    webhook events                             +1.2·log1p(n)  (diminishing)
  + favourite                                  +5
  − early skip (< 30 %)                        +1.0 to beta
  − late skip                                  +0.5 to beta
  − permanent dislike                          +25 to beta

Prior for each track (what we believe before the track's own evidence):
  weighted blend of album, artist, similar-artist, genre and a base rate,
  nudged by the track's popularity within its artist's catalogue.  Prior
  strength is PRIOR_STRENGTH pseudo-observations, so a handful of real plays
  quickly dominates it.

Everything here is pure computation over rows loaded once per build; there is
no per-track DB access.  Building a model for a 5k-track library takes well
under a second.
"""
from __future__ import annotations

import json
import math
import random
import re
import threading
import time
from collections import defaultdict
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from typing import Iterable, Optional

from sqlalchemy.orm import Session

# ── Tunables ─────────────────────────────────────────────────────────────────

PRIOR_STRENGTH          = 4.0     # pseudo-observations behind the prior mean
BASE_RATE_UNKNOWN       = 0.35    # P(like) for a random library track, no info
EVIDENCE_HALF_LIFE_DAYS = 180.0   # event weight halves every N days
LEGACY_HALF_LIFE_DAYS   = 365.0
COMPLETE_THRESHOLD      = 0.80
EARLY_SKIP_THRESHOLD    = 0.30
EXPOSURE_DISCOUNT       = 0.6     # completed plays of JellyDJ-served tracks
EXPOSURE_WINDOW_DAYS    = 14
FAVORITE_EVIDENCE       = 5.0
DISLIKE_EVIDENCE        = 25.0
ARTIST_SHRINK           = 3.0     # pseudo-counts when estimating artist means
ALBUM_SHRINK            = 3.0
MIN_DISCOVERY_SECONDS   = 60      # skip intros/skits/interludes in discovery slots

# Exposure fatigue: a track JellyDJ served recently is "worn" even if it wasn't
# played, so tomorrow's mixes reach for something else.  Each distinct day the
# track was served counts once (Your Mix rebuilds every 4 h and must not count
# six times), weighted by exp(-age / EXPOSURE_FATIGUE_TAU_DAYS).
EXPOSURE_FATIGUE_TAU_DAYS = 3.0
EXPOSURE_FATIGUE_K        = 0.5   # multiplier = exp(-K * weighted days served)
EXPOSURE_FATIGUE_LOOKBACK = 10    # days of exposure history considered
# Loved tracks (hearted, or mean >= LOVED_MEAN) never drop below this, so
# favourites still come round every few days instead of vanishing.
EXPOSURE_FATIGUE_LOVED_FLOOR = 0.75
LOVED_MEAN                   = 0.85
# Artist rotation: an artist served more than the average served artist is
# gently held back -- by at most ARTIST_ROTATION_FLOOR (a 25 % nudge).  Relative,
# because absolute slot counts grow with how many mixes a user has.
ARTIST_ROTATION_K         = 0.15
ARTIST_ROTATION_FLOOR     = 0.75

MODEL_CACHE_TTL_SECS    = 600

_FEAT_RE = re.compile(r"\s+(?:feat\.?|ft\.?|featuring|with)\s+.*$", re.IGNORECASE)
_VARIOUS = {"various artists", "various", "va", "soundtrack", ""}


def norm_artist(name: str) -> str:
    """Lowercased primary artist: strips 'feat. X' / 'ft. X' tails."""
    s = (name or "").strip()
    s = _FEAT_RE.sub("", s)
    return s.lower().strip()


def norm_genre(tag: str) -> str:
    return (tag or "").lower().replace("-", " ").replace("_", " ").strip()


def _decay(age_days: float, half_life: float) -> float:
    if age_days <= 0:
        return 1.0
    return 0.5 ** (age_days / half_life)


# ── Data containers ──────────────────────────────────────────────────────────

@dataclass
class TrackTaste:
    item_id: str
    track_name: str
    artist: str               # display name
    artist_key: str           # norm_artist()
    album: str
    album_key: str
    album_id: Optional[str]
    duration_s: Optional[float]
    date_added: Optional[datetime]
    year: Optional[int]

    pos: float = 0.0          # positive evidence
    neg: float = 0.0          # negative evidence
    prior_mean: float = BASE_RATE_UNKNOWN
    alpha: float = 1.0
    beta: float = 1.0
    fatigue: float = 1.0          # from recent plays
    exposure_fatigue: float = 1.0 # from recently being served in a mix
    favorite: bool = False
    disliked: bool = False
    on_cooldown: bool = False
    excluded: bool = False
    play_count: int = 0
    plays_3d: int = 0
    plays_14d: int = 0
    plays_60d: int = 0
    last_played: Optional[datetime] = None
    popularity: Optional[float] = None   # 0..100, catalogue popularity
    genres: dict = field(default_factory=dict)

    @property
    def mean(self) -> float:
        return self.alpha / (self.alpha + self.beta)

    @property
    def evidence(self) -> float:
        return self.pos + self.neg

    @property
    def is_heard(self) -> bool:
        return self.pos > 0 or self.neg > 0 or self.play_count > 0

    @property
    def days_since_played(self) -> Optional[float]:
        if not self.last_played:
            return None
        return (datetime.utcnow() - self.last_played).total_seconds() / 86400.0

    def sample(self, rng: random.Random) -> float:
        """Thompson sample of P(like)."""
        return rng.betavariate(max(self.alpha, 1e-3), max(self.beta, 1e-3))

    def why(self) -> str:
        """Short human explanation used in UI tooltips / debugging."""
        if self.favorite:
            return "One of your favourites"
        if self.is_heard:
            if self.mean >= 0.75:
                return "You keep coming back to this"
            return "From your listening history"
        return "Similar to artists you love"


@dataclass
class ArtistTaste:
    key: str
    name: str
    pos: float = 0.0
    neg: float = 0.0
    tracks_heard: int = 0
    mean: float = BASE_RATE_UNKNOWN
    confidence: float = 0.0
    genres: dict = field(default_factory=dict)   # genre -> weight (sums ~1)


@dataclass
class TasteModel:
    user_id: str
    tracks: dict[str, TrackTaste]
    artists: dict[str, ArtistTaste]
    related: dict[str, dict[str, float]]          # artist_key -> {artist_key: match}
    genre_affinity: dict[str, float]               # genre -> 0..1
    sessions: list[set[str]]                       # artist_keys co-played per session
    # artist_key -> 0..1 multiplier; < 1 for artists heavily served lately.
    artist_rotation: dict[str, float] = field(default_factory=dict)
    built_at: float = field(default_factory=time.time)

    # ── helpers ──
    def heard(self) -> list[TrackTaste]:
        return [t for t in self.tracks.values() if t.is_heard and not t.excluded]

    def unheard(self) -> list[TrackTaste]:
        return [t for t in self.tracks.values() if not t.is_heard and not t.excluded]

    def selectable(self) -> list[TrackTaste]:
        return [t for t in self.tracks.values() if not t.excluded]

    def by_artist(self) -> dict[str, list[TrackTaste]]:
        out: dict[str, list[TrackTaste]] = defaultdict(list)
        for t in self.tracks.values():
            out[t.artist_key].append(t)
        return out

    def top_artists(self, n: int = 40, min_pos: float = 1.0) -> list[ArtistTaste]:
        rows = [a for a in self.artists.values()
                if a.pos >= min_pos and not a.key.startswith("~")]
        rows.sort(key=lambda a: a.pos * a.mean, reverse=True)
        return rows[:n]


# ── Build ────────────────────────────────────────────────────────────────────

_cache: dict[str, TasteModel] = {}
_build_locks: dict[str, threading.Lock] = defaultdict(threading.Lock)


def invalidate(user_id: Optional[str] = None) -> None:
    if user_id is None:
        _cache.clear()
    else:
        _cache.pop(user_id, None)


def get_model(db: Session, user_id: str, max_age: float = MODEL_CACHE_TTL_SECS) -> TasteModel:
    m = _cache.get(user_id)
    if m is not None and time.time() - m.built_at < max_age:
        return m
    # Requests arriving together wait for one build instead of each doing it.
    with _build_locks[user_id]:
        m = _cache.get(user_id)
        if m is None or time.time() - m.built_at >= max_age:
            m = build_model(db, user_id)
            _cache[user_id] = m
    return m


def _parse_tags(raw: Optional[str]) -> list[str]:
    if not raw:
        return []
    try:
        v = json.loads(raw)
    except Exception:
        return [s.strip() for s in raw.split(",") if s.strip()]
    if isinstance(v, list):
        out = []
        for x in v:
            if isinstance(x, str):
                out.append(x)
            elif isinstance(x, dict) and x.get("name"):
                out.append(x["name"])
        return out
    return []


def _genre_weights_from_tags(tags: list[str], non_genre: frozenset) -> dict[str, float]:
    weights = [0.50, 0.25, 0.14, 0.07, 0.04]
    acc: dict[str, float] = {}
    i = 0
    for tag in tags:
        g = norm_genre(tag)
        if not g or len(g) < 2 or g in non_genre:
            continue
        if i >= len(weights):
            break
        acc[g] = acc.get(g, 0.0) + weights[i]
        i += 1
    total = sum(acc.values())
    return {g: w / total for g, w in acc.items()} if total else {}


def build_model(db: Session, user_id: str, now: Optional[datetime] = None) -> TasteModel:
    from models import (
        LibraryTrack, Play, PlaybackEvent, TrackScore, TrackCooldown,
        ArtistProfile, ArtistEnrichment, ArtistRelation, GenreProfile, MixExposure,
    )
    from services.playback_context import is_served_context
    from services.playlist_utils import (
        get_excluded_item_ids, get_holiday_excluded_ids, get_artist_cooled_down_ids,
    )
    try:
        from services.scoring_engine import _NON_GENRE_TAGS as NON_GENRE
    except Exception:  # pragma: no cover
        NON_GENRE = frozenset()

    now = now or datetime.utcnow()

    # ── Library ──────────────────────────────────────────────────────────────
    tracks: dict[str, TrackTaste] = {}
    lib_rows = (
        db.query(
            LibraryTrack.jellyfin_item_id, LibraryTrack.track_name, LibraryTrack.artist_name,
            LibraryTrack.album_artist, LibraryTrack.album_name, LibraryTrack.jellyfin_album_id,
            LibraryTrack.duration_ticks, LibraryTrack.date_added, LibraryTrack.year,
            LibraryTrack.genre,
        )
        .filter(LibraryTrack.missing_since.is_(None))
        .all()
    )
    for r in lib_rows:
        artist_disp = r.artist_name or r.album_artist or ""
        akey = norm_artist(artist_disp)
        if not akey and r.album_artist:
            akey = norm_artist(r.album_artist)
        album_owner = r.album_artist if (r.album_artist or "").lower() not in _VARIOUS else ""
        if akey in _VARIOUS:
            # Compilation track with no real artist credit: treat the album as
            # its own pseudo-artist so it never becomes a "favourite artist".
            akey = f"~va:{(r.album_name or '').lower().strip()}"
        tracks[r.jellyfin_item_id] = TrackTaste(
            item_id=r.jellyfin_item_id,
            track_name=r.track_name or "",
            artist=artist_disp,
            artist_key=akey,
            album=r.album_name or "",
            album_key=f"{norm_artist(album_owner) or akey}::{(r.album_name or '').lower().strip()}",
            album_id=r.jellyfin_album_id,
            duration_s=(r.duration_ticks / 10_000_000) if r.duration_ticks else None,
            date_added=r.date_added,
            year=r.year,
        )

    # ── Exclusions ───────────────────────────────────────────────────────────
    excluded = set()
    for fn in (get_excluded_item_ids, get_holiday_excluded_ids):
        try:
            excluded |= set(fn(db))
        except Exception:
            pass
    try:
        excluded |= set(get_artist_cooled_down_ids(db, user_id))
    except Exception:
        pass

    try:
        cds = db.query(TrackCooldown.jellyfin_item_id, TrackCooldown.status,
                       TrackCooldown.cooldown_until).filter(
            TrackCooldown.user_id == user_id,
            TrackCooldown.status.in_(["active", "permanent"]),
        ).all()
    except Exception:
        cds = []
    for c in cds:
        t = tracks.get(c.jellyfin_item_id)
        if not t:
            continue
        if c.status == "permanent":
            t.disliked = True
            t.neg += DISLIKE_EVIDENCE
        elif c.cooldown_until is None or c.cooldown_until > now:
            t.on_cooldown = True

    # ── Exposure log (what JellyDJ served, when) ─────────────────────────────
    exposures: dict[str, list[datetime]] = defaultdict(list)
    try:
        for e in db.query(MixExposure.jellyfin_item_id, MixExposure.exposed_at).filter(
            MixExposure.user_id == user_id,
            MixExposure.exposed_at >= now - timedelta(days=120),
        ).all():
            exposures[e.jellyfin_item_id].append(e.exposed_at)
    except Exception:
        pass

    def _was_served(item_id: str, at: datetime) -> bool:
        for ts in exposures.get(item_id, ()):
            if ts <= at and (at - ts).days <= EXPOSURE_WINDOW_DAYS:
                return True
        return False

    # ── Webhook events (rich evidence) ───────────────────────────────────────
    play_times: dict[str, list[datetime]] = defaultdict(list)
    completed_events: dict[str, int] = defaultdict(int)
    session_artists: dict[str, set[str]] = defaultdict(set)
    try:
        ev_rows = db.query(
            PlaybackEvent.jellyfin_item_id, PlaybackEvent.completion_pct,
            PlaybackEvent.was_skip, PlaybackEvent.received_at, PlaybackEvent.session_id,
            PlaybackEvent.source_context,
        ).filter(
            PlaybackEvent.user_id == user_id,
            PlaybackEvent.received_at >= now - timedelta(days=730),
        ).all()
    except Exception:
        ev_rows = []
    for e in ev_rows:
        t = tracks.get(e.jellyfin_item_id)
        if not t or e.received_at is None:
            continue
        try:
            c = float(e.completion_pct or 0)
        except (TypeError, ValueError):
            c = 0.0
        age = (now - e.received_at).total_seconds() / 86400.0
        w = _decay(age, EVIDENCE_HALF_LIFE_DAYS)
        if e.was_skip:
            t.neg += (1.0 if c < EARLY_SKIP_THRESHOLD else 0.5) * w
        else:
            if c >= COMPLETE_THRESHOLD:
                served = is_served_context(e.source_context) or _was_served(t.item_id, e.received_at)
                t.pos += (EXPOSURE_DISCOUNT if served else 1.0) * w
                completed_events[t.item_id] += 1
            else:
                t.pos += 0.3 * w
            play_times[t.item_id].append(e.received_at)
            if e.session_id and t.artist_key:
                session_artists[e.session_id].add(t.artist_key)

    # ── Jellyfin play history (legacy counts, favourites, timestamps) ───────
    for p in db.query(
        Play.jellyfin_item_id, Play.play_count, Play.last_played, Play.is_favorite,
        Play.prev_played_1, Play.prev_played_2, Play.prev_played_3,
    ).filter(Play.user_id == user_id).all():
        t = tracks.get(p.jellyfin_item_id)
        if not t:
            continue
        t.play_count = int(p.play_count or 0)
        t.favorite = bool(p.is_favorite)
        if t.favorite:
            t.pos += FAVORITE_EVIDENCE
        extra = max(0, t.play_count - completed_events.get(t.item_id, 0))
        if extra:
            age = (now - p.last_played).total_seconds() / 86400.0 if p.last_played else 365.0
            t.pos += 1.2 * math.log1p(extra) * _decay(age, LEGACY_HALF_LIFE_DAYS)
        for ts in (p.last_played, p.prev_played_1, p.prev_played_2, p.prev_played_3):
            if ts:
                play_times[t.item_id].append(ts)

    for iid, times in play_times.items():
        t = tracks[iid]
        # De-duplicate the same play reported by both sources (within 10 min).
        uniq: list[datetime] = []
        for ts in sorted(times):
            if not uniq or (ts - uniq[-1]).total_seconds() > 600:
                uniq.append(ts)
        t.last_played = uniq[-1] if uniq else None
        for ts in uniq:
            d = (now - ts).total_seconds() / 86400.0
            if d <= 3:
                t.plays_3d += 1
            if d <= 14:
                t.plays_14d += 1
            if d <= 60:
                t.plays_60d += 1

    # ── Popularity (catalogue + global) ──────────────────────────────────────
    try:
        for s in db.query(
            TrackScore.jellyfin_item_id, TrackScore.artist_catalog_popularity,
            TrackScore.global_popularity,
        ).filter(TrackScore.user_id == user_id).all():
            t = tracks.get(s.jellyfin_item_id)
            if t:
                t.popularity = s.artist_catalog_popularity if s.artist_catalog_popularity is not None \
                    else s.global_popularity
    except Exception:
        pass

    # Deezer top-track ranks fill gaps (keyless, Last.fm-independent).  A track
    # by an artist with Deezer data that isn't in their top 50 is a deep cut.
    try:
        from services.deezer import popularity_ranks, norm_title
        ranks = popularity_ranks(db)
        artists_with_ranks = {a for a, _ in ranks}
        for t in tracks.values():
            if t.popularity is not None:
                continue
            pop = ranks.get((t.artist_key, norm_title(t.track_name)))
            if pop is not None:
                t.popularity = pop
            elif t.artist_key in artists_with_ranks:
                t.popularity = 15.0
    except Exception:
        pass

    # ── Artist genres ────────────────────────────────────────────────────────
    artist_genres: dict[str, dict[str, float]] = {}
    try:
        for a in db.query(ArtistEnrichment.artist_name_lower, ArtistEnrichment.tags).all():
            g = _genre_weights_from_tags(_parse_tags(a.tags), NON_GENRE)
            if g:
                artist_genres[norm_artist(a.artist_name_lower)] = g
    except Exception:
        pass
    try:
        for a in db.query(ArtistProfile.artist_name, ArtistProfile.canonical_genres).filter(
            ArtistProfile.user_id == user_id
        ).all():
            if not a.canonical_genres:
                continue
            try:
                cg = json.loads(a.canonical_genres)
                g = {norm_genre(x["genre"]): float(x["weight"]) for x in cg if x.get("genre")}
                if g:
                    artist_genres[norm_artist(a.artist_name)] = g
            except Exception:
                continue
    except Exception:
        pass
    # Fallback: file-tag genres for artists with no enrichment at all.
    fallback: dict[str, dict[str, float]] = defaultdict(lambda: defaultdict(float))
    for r in lib_rows:
        akey = norm_artist(r.artist_name or r.album_artist or "")
        if akey in artist_genres or not r.genre:
            continue
        for gtag in str(r.genre).split(","):
            g = norm_genre(gtag)
            if g and g not in NON_GENRE:
                fallback[akey][g] += 1.0
    for akey, gd in fallback.items():
        total = sum(gd.values())
        artist_genres[akey] = {g: v / total for g, v in gd.items()}

    # ── Genre affinity (existing GenreProfile, 0..100 → 0..1) ────────────────
    genre_affinity: dict[str, float] = {}
    try:
        for gp in db.query(GenreProfile.genre, GenreProfile.affinity_score).filter(
            GenreProfile.user_id == user_id
        ).all():
            try:
                genre_affinity[norm_genre(gp.genre)] = max(0.0, min(1.0, float(gp.affinity_score) / 100.0))
            except (TypeError, ValueError):
                continue
    except Exception:
        pass

    # ── Similar-artist graph (symmetric) ─────────────────────────────────────
    related: dict[str, dict[str, float]] = defaultdict(dict)
    try:
        for rel in db.query(ArtistRelation.artist_a, ArtistRelation.artist_b,
                            ArtistRelation.match_score).all():
            a, b = norm_artist(rel.artist_a), norm_artist(rel.artist_b)
            if not a or not b or a == b:
                continue
            m = max(0.0, min(1.0, float(rel.match_score or 0)))
            if m <= 0:
                continue
            related[a][b] = max(related[a].get(b, 0.0), m)
            related[b][a] = max(related[b].get(a, 0.0), m)
    except Exception:
        pass

    exposure_fatigue, artist_rotation = _exposure_fatigue(tracks, exposures, now)

    model = TasteModel(
        user_id=user_id,
        tracks=tracks,
        artists={},
        related=dict(related),
        genre_affinity=genre_affinity,
        sessions=[s for s in session_artists.values() if len(s) >= 2],
        artist_rotation=artist_rotation,
    )
    _finalise(model, artist_genres, excluded)
    for iid, f in exposure_fatigue.items():
        t = tracks[iid]
        if t.favorite or t.mean >= LOVED_MEAN:
            f = max(f, EXPOSURE_FATIGUE_LOVED_FLOOR)
        t.exposure_fatigue = f
    return model


def _exposure_fatigue(tracks: dict[str, TrackTaste], exposures: dict[str, list[datetime]],
                      now: datetime) -> tuple[dict[str, float], dict[str, float]]:
    """
    Turn the MixExposure log into two "served lately" multipliers.

    Returns (track_id -> multiplier, artist_key -> multiplier), both in (0, 1].
    Only exposures from the last EXPOSURE_FATIGUE_LOOKBACK days count; each
    distinct calendar day a track was served counts once, decayed by age.
    A track served yesterday gets ~0.7, two days running ~0.5, a week ago ~0.95
    (build_model then floors loved tracks at EXPOSURE_FATIGUE_LOVED_FLOOR).
    The artist multiplier compares each artist's load with the mean load of
    all served artists, so only over-served artists are held back.
    """
    track_mult: dict[str, float] = {}
    artist_load: dict[str, float] = defaultdict(float)
    cutoff = now - timedelta(days=EXPOSURE_FATIGUE_LOOKBACK)
    for iid, times in exposures.items():
        t = tracks.get(iid)
        if t is None:
            continue
        days = {ts.date() for ts in times if cutoff <= ts <= now}
        if not days:
            continue
        load = 0.0
        for d in days:
            age = max(0.0, (now.date() - d).days)
            # Served earlier today counts as half a day old, so a rebuild later
            # today still steers away from this morning's picks.
            load += math.exp(-max(age, 0.5) / EXPOSURE_FATIGUE_TAU_DAYS)
        track_mult[iid] = max(0.05, math.exp(-EXPOSURE_FATIGUE_K * load))
        artist_load[t.artist_key] += load
    artist_mult: dict[str, float] = {}
    if artist_load:
        avg = sum(artist_load.values()) / len(artist_load)
        for k, v in artist_load.items():
            excess = max(0.0, v / avg - 1.0) if avg > 0 else 0.0
            artist_mult[k] = max(ARTIST_ROTATION_FLOOR, 1.0 / (1.0 + ARTIST_ROTATION_K * excess))
    return track_mult, artist_mult


def _finalise(model: TasteModel, artist_genres: dict[str, dict[str, float]], excluded: set) -> None:
    """Aggregate artist/album evidence, compute priors, posteriors and fatigue."""
    tracks = model.tracks

    # Artist + album aggregates
    artists: dict[str, ArtistTaste] = {}
    albums: dict[str, list[float]] = defaultdict(lambda: [0.0, 0.0])
    for t in tracks.values():
        a = artists.get(t.artist_key)
        if a is None:
            a = artists[t.artist_key] = ArtistTaste(key=t.artist_key, name=t.artist,
                                                     genres=artist_genres.get(t.artist_key, {}))
        # Dislike evidence is track-specific; don't let it poison the artist.
        neg = t.neg - (DISLIKE_EVIDENCE if t.disliked else 0.0)
        a.pos += t.pos
        a.neg += max(0.0, neg)
        if t.pos > 0 or neg > 0:
            a.tracks_heard += 1
        albums[t.album_key][0] += t.pos
        albums[t.album_key][1] += max(0.0, neg)

    # Global like-rate among heard material anchors the shrinkage.
    P = sum(a.pos for a in artists.values())
    N = sum(a.neg for a in artists.values())
    heard_rate = (P + 1.0) / (P + N + 2.0) if (P + N) > 0 else 0.6
    anchor = 0.5 * heard_rate + 0.5 * BASE_RATE_UNKNOWN

    for a in artists.values():
        n = a.pos + a.neg
        a.mean = (a.pos + ARTIST_SHRINK * anchor) / (n + ARTIST_SHRINK)
        a.confidence = n / (n + ARTIST_SHRINK)
    model.artists = artists

    album_mean: dict[str, tuple[float, float]] = {}
    for k, (p, n) in albums.items():
        tot = p + n
        if tot > 0:
            album_mean[k] = ((p + ALBUM_SHRINK * anchor) / (tot + ALBUM_SHRINK), tot / (tot + ALBUM_SHRINK))

    # Similar-artist mean per artist (only artists the user actually knows count)
    sim_mean: dict[str, tuple[float, float]] = {}
    for akey in artists:
        rels = model.related.get(akey)
        if not rels:
            continue
        num = den = 0.0
        for other, match in rels.items():
            o = artists.get(other)
            if o is None or o.confidence <= 0:
                continue
            w = match * o.confidence
            num += w * o.mean
            den += w
        if den > 0:
            sim_mean[akey] = (num / den, min(1.0, den))

    # Genre mean per artist
    genre_mean: dict[str, float] = {}
    if model.genre_affinity:
        for akey, a in artists.items():
            if not a.genres:
                continue
            g = sum(w * model.genre_affinity.get(genre, 0.0) for genre, w in a.genres.items())
            genre_mean[akey] = 0.15 + 0.65 * g

    for t in tracks.values():
        t.genres = artists[t.artist_key].genres if t.artist_key in artists else {}
        signals: list[tuple[float, float]] = [(BASE_RATE_UNKNOWN, 0.5)]
        a = artists.get(t.artist_key)
        if a is not None and a.confidence > 0:
            # Exclude the track's own evidence from its artist prior, so a
            # single loved track doesn't double count itself.
            own_neg = max(0.0, t.neg - (DISLIKE_EVIDENCE if t.disliked else 0.0))
            p, n = a.pos - t.pos, a.neg - own_neg
            if p + n > 0.05:
                am = (p + ARTIST_SHRINK * anchor) / (p + n + ARTIST_SHRINK)
                ac = (p + n) / (p + n + ARTIST_SHRINK)
                signals.append((am, 3.0 * ac))
        am = album_mean.get(t.album_key)
        if am is not None:
            signals.append((am[0], 2.0 * am[1]))
        sm = sim_mean.get(t.artist_key)
        if sm is not None:
            signals.append((sm[0], 1.5 * sm[1]))
        gm = genre_mean.get(t.artist_key)
        if gm is not None:
            signals.append((gm, 0.8))
        wsum = sum(w for _, w in signals)
        prior = sum(m * w for m, w in signals) / wsum
        if t.popularity is not None:
            prior *= 0.85 + 0.3 * max(0.0, min(100.0, t.popularity)) / 100.0
        prior = max(0.02, min(0.95, prior))
        t.prior_mean = prior
        t.alpha = PRIOR_STRENGTH * prior + t.pos
        t.beta = PRIOR_STRENGTH * (1.0 - prior) + t.neg

        # Fatigue: steep for the last 3 days, gentle for 2 weeks, slight for 2 months.
        f = math.exp(-0.55 * t.plays_3d)
        f *= math.exp(-0.08 * max(0, t.plays_14d - t.plays_3d))
        f *= math.exp(-0.015 * max(0, t.plays_60d - t.plays_14d))
        t.fatigue = max(0.02, f)

        t.excluded = (
            t.item_id in excluded or t.disliked or t.on_cooldown or not t.artist_key
        )


def is_discoverable(t: TrackTaste) -> bool:
    """Unheard track worth surfacing (not an intro/skit, not excluded)."""
    if t.excluded or t.is_heard:
        return False
    if t.duration_s is not None and t.duration_s < MIN_DISCOVERY_SECONDS:
        return False
    return True
