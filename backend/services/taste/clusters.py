"""
Taste clusters — split a user's favourite artists into separate "taste
profiles" (the way Spotify's Daily Mixes do), so each Daily Mix stays in one
side of their taste — Pop, Classic Rock, Indie Folk, Classic Soul … — instead
of blending everything into one incoherent list.  A listener with five
distinct tastes gets five Daily Mixes; one with a single taste gets one.

Artist similarity (0..1) blends three signals, all free and local:
  genre    shared genres, weighted by how *specific* each genre is for this
           user (sharing "pop" says little when half their artists are pop;
           sharing "indie folk" says a lot)
  session  how often the user plays both artists in the same session
  graph    similar-artist edges (Last.fm / Deezer)
…then scaled by *era closeness* (each artist's earliest release year in the
library — the median is useless because remasters carry the reissue year),
so The Beatles and Taylor Swift don't land together just because both carry a
"pop" tag.

Clustering is average-linkage agglomerative on ≤ MAX_ARTISTS artists.  It
merges only while groups are genuinely similar (MERGE_FLOOR), so the number of
clusters follows the user's taste instead of a fixed count.  Tiny groups fold
into their nearest cluster; incoherent "grab-bag" clusters are dropped (those
artists still appear in Your Mix).  Deterministic, standard library only.

Each cluster gets a human label from real genres only (GENRE_ADJACENCY keys),
with "Classic" for older-sounding clusters: "Classic Rock", "Indie Folk".
"""
from __future__ import annotations

import math
import re
import statistics
from collections import Counter, defaultdict
from dataclasses import dataclass, field
from typing import Optional

from services.genre_adjacency import GENRE_ADJACENCY
from services.taste.model import ArtistTaste, TasteModel

W_GENRE, W_SESSION, W_GRAPH = 0.50, 0.30, 0.20
ERA_SPAN_YEARS = 25.0          # artists this far apart (median year) get the full era penalty
ERA_MIN_FACTOR = 0.55          # similarity × this at (or beyond) ERA_SPAN_YEARS apart
MERGE_FLOOR = 0.12             # stop merging below this average similarity
MAX_ARTISTS = 100              # top artists considered
MIN_CLUSTER_ARTISTS = 4        # smaller groups fold into their nearest cluster
FOLD_FLOOR = 0.10              # …if at least this similar, else they're left out
MIN_COHESION = 0.10            # an UNLABELLED cluster less coherent than this is a grab-bag → dropped
MIN_WEIGHT_SHARE = 0.04        # clusters under 4 % of listening don't get a mix
CLASSIC_BEFORE_YEAR = 1990     # median year before this → "Classic …" label

# Broad genres that read better with an era prefix ("Classic Rock", not "Rock").
_ERA_PREFIXABLE = {"rock", "pop", "soul", "r&b", "country", "funk", "hip hop", "rap",
                   "dance", "pop rock", "hard rock", "soft rock", "folk"}
# Tags that are real genres in the map but make poor mix names.
_BAD_LABELS = {"soundtrack", "seen live", "oldies"}
_PRETTY = {"r&b": "R&B", "hip hop": "Hip-Hop", "k pop": "K-Pop", "edm": "EDM", "uk": "UK",
           "singer songwriter": "Singer-Songwriter", "lo fi": "Lo-Fi"}


@dataclass
class Cluster:
    artists: list[ArtistTaste]
    genre: str = ""            # dominant known genre ("" if none)
    genre_share: float = 0.0   # its share of the cluster's genre weight
    weight: float = 0.0        # Σ artist pos × mean — how much the user listens
    keys: set[str] = field(default_factory=set)
    label: str = ""            # "Classic Rock" / "Indie Folk" / "" (no good name)
    era: Optional[int] = None  # median release year of the cluster's artists
    cohesion: float = 0.0      # average pairwise similarity inside the cluster


# ── Genre helpers ────────────────────────────────────────────────────────────

def split_genre_tag(tag: str) -> list[str]:
    """
    Normalise one stored genre tag into map-style genre names.
    "Funk / Soul / Rhythm & Blues" → ["funk", "soul", "rhythm and blues"];
    "Singer & Songwriter" → ["singer songwriter"]; "K-Pop" → ["k pop"].
    """
    out = []
    for part in re.split(r"\s*[/,;|]\s*", tag or ""):
        g = part.lower().strip()
        if g in ("r&b", "r & b", "rnb"):
            out.append("r&b")
            continue
        g = re.sub(r"\s*&\s*", " and " if "blues" in g else " ", g)
        g = re.sub(r"[-_]", " ", g)
        g = re.sub(r"\s+", " ", g).strip()
        if g == "rhythm and blues":
            g = "r&b"
        if g:
            out.append(g)
    return out


def _clean_genres(genres: dict[str, float]) -> dict[str, float]:
    """Split compound tags and re-normalise weights to sum to 1."""
    acc: dict[str, float] = defaultdict(float)
    for tag, w in genres.items():
        parts = split_genre_tag(tag)
        for p in parts:
            acc[p] += w / len(parts)
    total = sum(acc.values())
    return {g: w / total for g, w in acc.items()} if total else {}


def _cos(a: dict[str, float], b: dict[str, float]) -> float:
    if not a or not b:
        return 0.0
    dot = sum(w * b.get(g, 0.0) for g, w in a.items())
    na = math.sqrt(sum(w * w for w in a.values()))
    nb = math.sqrt(sum(w * w for w in b.values()))
    return dot / (na * nb) if na and nb else 0.0


def artist_eras(model: TasteModel, keys) -> dict[str, int]:
    """
    Earliest release year per artist in the library, when known.

    Earliest, not median: file years are often a remaster's or compilation's
    year (The Beatles "2009"), so the oldest year is the best hint of when an
    artist actually started.
    """
    first: dict[str, int] = {}
    keyset = set(keys)
    for t in model.tracks.values():
        if t.artist_key in keyset and t.year and 1900 < t.year < 2100:
            if t.year < first.get(t.artist_key, 9999):
                first[t.artist_key] = t.year
    return first


def genre_specificity(vectors) -> dict[str, float]:
    """
    0..1 per genre: how much sharing it says about two artists *for this user*.

    Inverse-document-frequency over the user's top artists, scaled so the
    rarest genre is 1.  If a third of someone's favourites are tagged "pop",
    two artists sharing "pop" are weak evidence of one taste; two sharing
    "indie folk" are strong evidence.  This is what lets a big Pop listener
    still get separate Pop and Indie Folk mixes.
    """
    vectors = list(vectors)
    n = len(vectors)
    df = Counter(g for v in vectors for g, w in v.items() if w >= 0.1)
    if not n or not df:
        return {}
    idf = {g: math.log((n + 1) / (c + 0.5)) for g, c in df.items()}
    top = max(idf.values()) or 1.0
    return {g: max(0.0, v) / top for g, v in idf.items()}


def _shared_genre(a: dict[str, float], b: dict[str, float], spec: dict[str, float]) -> float:
    """Specificity-weighted genre overlap, 0..1 (Σ min(a_g, b_g) × specificity_g)."""
    if not a or not b:
        return 0.0
    ta, tb = sum(a.values()) or 1.0, sum(b.values()) or 1.0
    return min(1.0, sum(min(w / ta, b[g] / tb) * spec.get(g, 0.0) for g, w in a.items() if g in b))


def era_factor(y1: Optional[int], y2: Optional[int]) -> float:
    """1.0 for same era, down to ERA_MIN_FACTOR at ERA_SPAN_YEARS+ apart; 1.0 if unknown."""
    if y1 is None or y2 is None:
        return 1.0
    gap = min(1.0, abs(y1 - y2) / ERA_SPAN_YEARS)
    return 1.0 - (1.0 - ERA_MIN_FACTOR) * gap


# ── Similarity ───────────────────────────────────────────────────────────────

def artist_similarity(model: TasteModel, keys: list[str],
                      eras: Optional[dict[str, int]] = None) -> dict[tuple[str, str], float]:
    counts = Counter()
    pair = Counter()
    keyset = set(keys)
    for sess in model.sessions:
        s = [k for k in sess if k in keyset]
        for k in s:
            counts[k] += 1
        for i in range(len(s)):
            for j in range(i + 1, len(s)):
                a, b = sorted((s[i], s[j]))
                pair[(a, b)] += 1

    eras = eras if eras is not None else artist_eras(model, keys)
    vec = {k: _clean_genres(model.artists[k].genres) for k in keys}
    spec = genre_specificity(vec.values())
    sim: dict[tuple[str, str], float] = {}
    for i, a in enumerate(keys):
        for b in keys[i + 1:]:
            x, y = sorted((a, b))
            g = _shared_genre(vec[a], vec[b], spec)
            c = pair.get((x, y), 0)
            s = c / math.sqrt(counts[a] * counts[b]) if c else 0.0
            r = max(model.related.get(a, {}).get(b, 0.0), model.related.get(b, {}).get(a, 0.0))
            base = W_GENRE * g + W_SESSION * min(1.0, s) + W_GRAPH * r
            sim[(x, y)] = base * era_factor(eras.get(a), eras.get(b))
    return sim


# ── Labels ───────────────────────────────────────────────────────────────────

def pretty_genre(g: str) -> str:
    if g in _PRETTY:
        return _PRETTY[g]
    return " ".join(_PRETTY.get(w, w.capitalize()) for w in g.split())


def cluster_label(genre_weights: dict[str, float], era: Optional[int]) -> tuple[str, str, float]:
    """
    (label, genre, share) for a cluster from its listening-weighted genre totals.
    Only genres in GENRE_ADJACENCY count, so junk tags ("seen live", a film's
    name) never become a mix title.  label is "" when no genre covers ≥ 25 %.
    """
    known = {g: w for g, w in genre_weights.items() if g in GENRE_ADJACENCY and g not in _BAD_LABELS}
    total = sum(genre_weights.values())
    if not known or not total:
        return "", "", 0.0
    genre, w = max(known.items(), key=lambda x: x[1])
    share = w / total
    if share < 0.25:
        return "", genre, share
    label = pretty_genre(genre)
    if era is not None and era < CLASSIC_BEFORE_YEAR and genre in _ERA_PREFIXABLE:
        label = f"Classic {label}"
    return label, genre, share


# ── Clustering ───────────────────────────────────────────────────────────────

def build_clusters(model: TasteModel, max_clusters: int = 8) -> list[Cluster]:
    """
    The user's taste profiles, biggest first (at most max_clusters).

    Returns one cluster holding everyone when the user has fewer than
    MIN_CLUSTER_ARTISTS favourite artists, and [] when they have none.
    """
    top = model.top_artists(MAX_ARTISTS, min_pos=1.0)
    if len(top) < MIN_CLUSTER_ARTISTS:
        return [_make_cluster(model, top, {}, 1.0)] if top else []
    keys = [a.key for a in top]
    eras = artist_eras(model, keys)
    sim = artist_similarity(model, keys, eras)

    def s(a: str, b: str) -> float:
        if a == b:
            return 1.0
        return sim.get((a, b) if a < b else (b, a), 0.0)

    def link(g1: list[str], g2: list[str]) -> float:
        return sum(s(a, b) for a in g1 for b in g2) / (len(g1) * len(g2))

    # Agglomerate while the closest pair of groups is genuinely similar.
    # Link values are cached and updated incrementally (average linkage).
    groups: dict[int, list[str]] = {i: [k] for i, k in enumerate(keys)}
    L: dict[tuple[int, int], float] = {}
    ids = list(groups)
    for i in range(len(ids)):
        for j in range(i + 1, len(ids)):
            L[(ids[i], ids[j])] = s(keys[ids[i]], keys[ids[j]])
    while len(groups) > 1:
        (i, j), best = max(L.items(), key=lambda kv: kv[1])
        if best < MERGE_FLOOR:
            break
        ni, nj = len(groups[i]), len(groups[j])
        groups[i] = groups[i] + groups[j]
        del groups[j]
        newL: dict[tuple[int, int], float] = {}
        for (a, b), v in L.items():
            if j in (a, b):
                continue
            if i in (a, b):
                continue
            newL[(a, b)] = v
        for k in groups:
            if k == i:
                continue
            vi = L.get((min(i, k), max(i, k)), 0.0)
            vj = L.get((min(j, k), max(j, k)), 0.0)
            newL[(min(i, k), max(i, k))] = (vi * ni + vj * nj) / (ni + nj)
        L = newL

    # Listeners with few favourites get smaller minimum groups (6 artists → 2),
    # so three rock + three pop artists still make two mixes.
    min_size = min(MIN_CLUSTER_ARTISTS, max(2, len(keys) // 3))
    big = [g for g in groups.values() if len(g) >= min_size]
    small = [g for g in groups.values() if len(g) < min_size]
    if not big:
        big, small = [keys], []
    # Fold small groups into their nearest cluster (by each artist, so one
    # stray artist doesn't drag its partner along); unrelated artists drop out.
    for g in small:
        for k in g:
            best_i = max(range(len(big)), key=lambda i: link([k], big[i]))
            if link([k], big[best_i]) >= FOLD_FLOOR:
                big[best_i].append(k)

    clusters = []
    for g in big:
        coh = (sum(s(a, b) for ai, a in enumerate(g) for b in g[ai + 1:])
               / (len(g) * (len(g) - 1) / 2)) if len(g) > 1 else 1.0
        clusters.append(_make_cluster(model, [model.artists[k] for k in g], eras, coh))

    total_w = sum(c.weight for c in clusters) or 1.0
    kept = [c for c in clusters
            if c.weight / total_w >= MIN_WEIGHT_SHARE and (c.label or c.cohesion >= MIN_COHESION)]
    if not kept and clusters:               # never leave a listener with no Daily Mix
        kept = [max(clusters, key=lambda c: c.weight)]
    if len(kept) == 1:
        # A single taste profile is the listener's only Daily Mix: give it
        # every favourite artist, including strays that fit no group.
        only = kept[0]
        missing = [model.artists[k] for k in keys if k not in only.keys]
        if missing:
            kept = [_make_cluster(model, only.artists + missing, eras, only.cohesion)]
    kept.sort(key=lambda c: c.weight, reverse=True)
    return kept[:max_clusters]


def _make_cluster(model: TasteModel, arts: list[ArtistTaste], eras: dict[str, int],
                  cohesion: float) -> Cluster:
    arts = sorted(arts, key=lambda a: a.pos * a.mean, reverse=True)
    gw: dict[str, float] = defaultdict(float)
    total_w = 0.0
    for a in arts:
        w = a.pos * a.mean
        total_w += w
        for genre, gwt in _clean_genres(a.genres).items():
            gw[genre] += w * gwt
    yrs = [eras[a.key] for a in arts if a.key in eras]
    era = int(statistics.median(yrs)) if yrs else None
    label, genre, share = cluster_label(gw, era)
    return Cluster(artists=arts, genre=genre, genre_share=share, weight=total_w,
                   keys={a.key for a in arts}, label=label, era=era, cohesion=cohesion)


def neighbours(model: TasteModel, keys: set[str], limit: int = 25) -> list[str]:
    """Library artists close to a cluster (graph edges + genre), excluding it."""
    library_artists = {t.artist_key for t in model.tracks.values() if not t.excluded}
    centroid: dict[str, float] = defaultdict(float)
    for k in keys:
        for g, w in model.artists.get(k, ArtistTaste(k, k)).genres.items():
            centroid[g] += w
    scores: dict[str, float] = defaultdict(float)
    for k in keys:
        for other, m in model.related.get(k, {}).items():
            if other not in keys and other in library_artists:
                scores[other] = max(scores[other], m)
    for other in library_artists:
        if other in keys:
            continue
        a = model.artists.get(other)
        if a and a.genres:
            g = _cos(centroid, a.genres)
            if g >= 0.45:
                scores[other] = max(scores[other], 0.6 * g)
    ranked = sorted(scores.items(), key=lambda x: x[1], reverse=True)
    return [k for k, _ in ranked[:limit]]
