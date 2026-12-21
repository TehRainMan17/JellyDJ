"""
Slot-based selection helpers.

A mix is assembled from *slots* (familiar, deep cuts, explore, rediscover,
fresh).  Each slot draws from its own candidate pool using Thompson sampling
(`TrackTaste.sample`) multiplied by fatigue, with per-artist and per-album
caps.  Sampling (instead of a sorted top-N) is what keeps consecutive
generations different while still favouring what the user likes.
"""
from __future__ import annotations

import random
from collections import Counter
from dataclasses import dataclass, field
from typing import Callable, Iterable, Optional

from services.taste.model import TrackTaste


@dataclass
class Picked:
    track: TrackTaste
    slot: str


@dataclass
class SelectionState:
    """Shared across the slots of one mix so caps apply to the whole mix."""
    used: set[str] = field(default_factory=set)
    artist_counts: Counter = field(default_factory=Counter)
    album_counts: Counter = field(default_factory=Counter)
    # Soft penalty for tracks already placed in *other* mixes in this batch.
    batch_used: set[str] = field(default_factory=set)
    batch_penalty: float = 0.35


def utility(t: TrackTaste, rng: random.Random, *, use_fatigue: bool = True,
            boost: Optional[Callable[[TrackTaste], float]] = None,
            artist_rotation: Optional[dict[str, float]] = None) -> float:
    """
    Thompson sample × fatigue × optional boost.

    With use_fatigue, both kinds of fatigue apply: recent *plays* (t.fatigue)
    and recently being *served* in a mix (t.exposure_fatigue), which is what
    keeps consecutive days' mixes from repeating.  artist_rotation (from
    TasteModel) gently holds back artists that filled many recent slots.
    """
    u = t.sample(rng)
    if use_fatigue:
        u *= t.fatigue * t.exposure_fatigue
        if artist_rotation:
            u *= artist_rotation.get(t.artist_key, 1.0)
    if boost is not None:
        u *= boost(t)
    return u


def pick(
    pool: Iterable[TrackTaste],
    n: int,
    rng: random.Random,
    state: SelectionState,
    slot: str,
    *,
    artist_cap: int = 2,
    album_cap: int = 3,
    use_fatigue: bool = True,
    boost: Optional[Callable[[TrackTaste], float]] = None,
    artist_rotation: Optional[dict[str, float]] = None,
) -> list[Picked]:
    """Choose up to n tracks from pool, honouring the shared caps.

    artist_cap / album_cap are totals for the whole mix (SelectionState is
    shared by every slot), not per call.
    """
    if n <= 0:
        return []
    scored = []
    for t in pool:
        if t.item_id in state.used:
            continue
        u = utility(t, rng, use_fatigue=use_fatigue, boost=boost,
                    artist_rotation=artist_rotation)
        if t.item_id in state.batch_used:
            u *= state.batch_penalty
        scored.append((u, t))
    scored.sort(key=lambda x: x[0], reverse=True)

    out: list[Picked] = []
    for _, t in scored:
        if len(out) >= n:
            break
        if state.artist_counts[t.artist_key] >= artist_cap:
            continue
        if state.album_counts[t.album_key] >= album_cap:
            continue
        out.append(Picked(t, slot))
        state.used.add(t.item_id)
        state.artist_counts[t.artist_key] += 1
        state.album_counts[t.album_key] += 1
    return out


def interleave(groups: list[list[Picked]]) -> list[Picked]:
    """
    Merge slot results proportionally so discoveries are spread through the
    mix rather than bunched at the end (largest group sets the rhythm).
    """
    groups = [g for g in groups if g]
    total = sum(len(g) for g in groups)
    if not total:
        return []
    idx = [0] * len(groups)
    out: list[Picked] = []
    for i in range(total):
        # Pick the group that is furthest behind its proportional share.
        best, best_gap = None, None
        for gi, g in enumerate(groups):
            if idx[gi] >= len(g):
                continue
            expected = (i + 1) * len(g) / total
            gap = expected - idx[gi]
            if best_gap is None or gap > best_gap:
                best, best_gap = gi, gap
        out.append(groups[best][idx[best]])
        idx[best] += 1
    return out


def space_artists(items: list[Picked], min_gap: int = 2) -> list[Picked]:
    """Reorder so the same artist doesn't play back-to-back (best effort)."""
    result: list[Picked] = []
    pending = list(items)
    while pending:
        recent = {p.track.artist_key for p in result[-min_gap:]}
        for i, p in enumerate(pending):
            if p.track.artist_key not in recent:
                result.append(pending.pop(i))
                break
        else:
            result.append(pending.pop(0))
    return result


def weighted_order(tracks: list[TrackTaste], rng: random.Random) -> list[TrackTaste]:
    """Order a candidate pool by Thompson-sampled utility × fatigue."""
    keyed = [(utility(t, rng), t) for t in tracks]
    keyed.sort(key=lambda x: x[0], reverse=True)
    return [t for _, t in keyed]
