"""
Signals for the discovery engine.

  seeds()            who the user loves (positive seeds) and dislikes (negative
                     seeds), from Taste Engine v2 artist posteriors, explicit
                     rejections and failed past suggestions.
  evaluate_outcomes  closes the loop: for every album JellyDJ sent to Lidarr,
                     find it in the library and judge what happened.
  lane_posteriors    Beta(hits, misses) per lane, from those outcomes.
  seed_credit        per-favourite "guide quality": favourites whose
                     suggestions land get more say next time.

Outcome scale (outcome_score):
  loved   1.0   favourited, or several tracks played repeatedly
  liked   0.7   more than one track played, not skip-dominated
  meh     0.25  played a bit, mostly skipped
  ignored 0.15  in the library ≥ 21 days, never played
  waiting  —    arrived recently, too early to judge
  never_arrived — sent ≥ 45 days ago, never showed up (download failed;
                  not the recommendation's fault, so not learned from)
"""
from __future__ import annotations

import json
import logging
import math
from collections import defaultdict
from dataclasses import dataclass
from datetime import datetime, timedelta
from typing import Optional

from sqlalchemy import func, or_
from sqlalchemy.orm import Session

from services.taste.model import TasteModel, norm_artist

log = logging.getLogger(__name__)

LANES = ("kindred", "gap", "fresh")
LANE_PRIORS: dict[str, tuple[float, float]] = {
    "kindred": (2.0, 2.0),   # new artists: uncertain, but the point of discovery
    "gap":     (3.0, 1.5),   # albums by artists you love: usually land
    "fresh":   (3.0, 1.5),   # new releases by artists you love
}
REJECT_MISS = 0.5            # a pre-listen rejection counts as half a miss

POS_MEAN_FLOOR = 0.45        # artist like-rate above this → positive seed
NEG_MEAN_CEIL = 0.35         # below this (with confidence) → negative seed

IGNORED_AFTER_DAYS = 21
FREEZE_AFTER_DAYS = 75
NEVER_ARRIVED_DAYS = 45


@dataclass
class Seeds:
    pos: dict[str, float]     # key → raw weight (unnormalised)
    neg: dict[str, float]
    love: dict[str, float]    # key → 0..1 "how much you love them" (for display/lanes)


def seeds(model: TasteModel, credit: Optional[dict[str, float]] = None,
          extra_neg: Optional[dict[str, float]] = None) -> Seeds:
    credit = credit or {}
    pos: dict[str, float] = {}
    neg: dict[str, float] = {}
    for a in model.artists.values():
        if not a.key or a.key.startswith("~"):
            continue
        lift = (a.mean - POS_MEAN_FLOOR) / (1.0 - POS_MEAN_FLOOR)
        if lift > 0 and a.pos >= 0.5:
            pos[a.key] = math.log1p(a.pos) * lift * credit.get(a.key, 1.0)
        elif a.mean < NEG_MEAN_CEIL and a.confidence >= 0.4:
            neg[a.key] = math.log1p(a.neg) * (NEG_MEAN_CEIL - a.mean) / NEG_MEAN_CEIL
    for k, w in (extra_neg or {}).items():
        if k and k not in pos:
            neg[k] = neg.get(k, 0.0) + w
    top = max(pos.values()) if pos else 1.0
    love = {k: v / top for k, v in pos.items()}
    return Seeds(pos=pos, neg=neg, love=love)


def normalise(d: dict[str, float]) -> dict[str, float]:
    s = sum(v for v in d.values() if v > 0)
    return {k: v / s for k, v in d.items() if v > 0} if s > 0 else {}


# ── Outcomes ─────────────────────────────────────────────────────────────────

def _library_tracks_for(db: Session, artist: str, album: str):
    from models import LibraryTrack
    from services.lidarr import album_match_score
    a = (artist or "").lower().strip()
    rows = db.query(LibraryTrack.jellyfin_item_id, LibraryTrack.album_name,
                    LibraryTrack.date_added, LibraryTrack.first_seen).filter(
        LibraryTrack.missing_since.is_(None),
        or_(func.lower(LibraryTrack.artist_name) == a,
            func.lower(LibraryTrack.album_artist) == a),
    ).all()
    return [r for r in rows if album_match_score(album, r.album_name or "") > 0]


def judge(n_tracks: int, distinct_played: int, total_plays: int, skips: int,
          favorite: bool, days_since_arrival: float) -> tuple[str, Optional[float]]:
    """Pure outcome classifier (unit-tested)."""
    if favorite:
        return "loved", 1.0
    n = max(1, n_tracks)
    if (distinct_played >= max(2, math.ceil(0.3 * n)) and total_plays >= max(4, math.ceil(1.2 * n))
            and skips <= 0.5 * total_plays):
        return "loved", 1.0
    if distinct_played >= 2 and skips < total_plays:
        return "liked", 0.7
    if total_plays > 0:
        if days_since_arrival < IGNORED_AFTER_DAYS and skips == 0:
            return "waiting", None
        return "meh", 0.25
    if days_since_arrival >= IGNORED_AFTER_DAYS:
        return "ignored", 0.15
    return "waiting", None


def evaluate_outcomes(db: Session, now: Optional[datetime] = None) -> dict:
    """Update outcome fields on every sent discovery item that isn't frozen."""
    from models import DiscoveryQueueItem, Play
    now = now or datetime.utcnow()
    counts: dict[str, int] = defaultdict(int)
    items = db.query(DiscoveryQueueItem).filter(
        DiscoveryQueueItem.lidarr_sent.is_(True),
        DiscoveryQueueItem.user_id != "billboard",
    ).all()
    for it in items:
        if it.outcome in ("never_arrived",) or (
                it.outcome_at and it.arrived_at and it.outcome not in (None, "waiting")
                and (now - it.arrived_at).days >= FREEZE_AFTER_DAYS):
            continue
        tracks = _library_tracks_for(db, it.artist_name, it.album_name)
        sent_at = it.actioned_at or it.added_at or now
        if not tracks:
            if (now - sent_at).days >= NEVER_ARRIVED_DAYS:
                it.outcome, it.outcome_score, it.outcome_at = "never_arrived", None, now
                counts["never_arrived"] += 1
            continue
        arrived = min((r.date_added or r.first_seen or now) for r in tracks)
        # Library date_added can predate the request (album partially owned) —
        # never let arrival precede the moment we asked for it.
        it.arrived_at = max(arrived, sent_at) if sent_at else arrived
        ids = [r.jellyfin_item_id for r in tracks]
        plays = db.query(Play.play_count, Play.is_favorite, Play.total_skips).filter(
            Play.user_id == it.user_id, Play.jellyfin_item_id.in_(ids)).all()
        total = sum(int(p.play_count or 0) for p in plays)
        distinct = sum(1 for p in plays if (p.play_count or 0) > 0)
        skips = sum(int(p.total_skips or 0) for p in plays)
        fav = any(bool(p.is_favorite) for p in plays)
        days = (now - it.arrived_at).total_seconds() / 86400.0
        outcome, score = judge(len(ids), distinct, total, skips, fav, days)
        it.outcome, it.outcome_score, it.outcome_plays, it.outcome_at = outcome, score, total, now
        counts[outcome] += 1
    db.commit()
    return dict(counts)


# ── Learning from outcomes ───────────────────────────────────────────────────

def _evidence(item) -> dict:
    try:
        return json.loads(item.evidence) if item.evidence else {}
    except Exception:
        return {}


def lane_posteriors(db: Session, user_id: str) -> dict[str, dict]:
    from models import DiscoveryQueueItem
    post = {lane: {"a": a, "b": b, "outcomes": 0, "rejected": 0, "hits": 0.0}
            for lane, (a, b) in LANE_PRIORS.items()}
    for it in db.query(DiscoveryQueueItem).filter(
            DiscoveryQueueItem.user_id == user_id,
            DiscoveryQueueItem.lane.in_(LANES)).all():
        p = post[it.lane]
        if it.outcome_score is not None:
            p["a"] += it.outcome_score
            p["b"] += 1.0 - it.outcome_score
            p["outcomes"] += 1
            p["hits"] += it.outcome_score
        elif it.status == "rejected":
            p["b"] += REJECT_MISS
            p["rejected"] += 1
    for p in post.values():
        p["mean"] = p["a"] / (p["a"] + p["b"])
    return post


def seed_credit(db: Session, user_id: str) -> dict[str, float]:
    """key → multiplier in [0.5, 1.5]; 1.0 = no evidence either way."""
    from models import DiscoveryQueueItem
    hits: dict[str, float] = defaultdict(float)
    n: dict[str, float] = defaultdict(float)
    for it in db.query(DiscoveryQueueItem).filter(
            DiscoveryQueueItem.user_id == user_id,
            DiscoveryQueueItem.evidence.isnot(None)).all():
        if it.outcome_score is not None:
            s = it.outcome_score
        elif it.status == "rejected":
            s = 0.0
        else:
            continue
        for seed in _evidence(it).get("seeds", []):
            k, w = seed.get("key"), float(seed.get("share") or 0)
            if k and w > 0:
                hits[k] += w * s
                n[k] += w
    return {k: max(0.5, min(1.5, 2.0 * (hits[k] + 1.0) / (n[k] + 2.0))) for k in n}


def explicit_negatives(db: Session, user_id: str, library_keys: set[str]) -> dict[str, float]:
    """Artists the user rejected (and doesn't own) or whose delivered album flopped."""
    from models import DiscoveryQueueItem
    cutoff = datetime.utcnow() - timedelta(days=365)
    out: dict[str, float] = defaultdict(float)
    for it in db.query(DiscoveryQueueItem.artist_name, DiscoveryQueueItem.status,
                       DiscoveryQueueItem.outcome_score, DiscoveryQueueItem.added_at).filter(
            DiscoveryQueueItem.user_id == user_id).all():
        k = norm_artist(it.artist_name or "")
        if not k:
            continue
        if it.status == "rejected" and k not in library_keys and (it.added_at or cutoff) >= cutoff:
            out[k] += 1.5
        elif it.outcome_score is not None and it.outcome_score < 0.3:
            out[k] += 1.0 - it.outcome_score
    return dict(out)
