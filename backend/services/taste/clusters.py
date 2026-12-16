"""
Taste clusters — split a user's favourite artists into coherent groups so each
Daily Mix stays in one "side" of their taste (Motown vs. modern pop vs. rock…)
instead of blending everything into one incoherent list.

Artist similarity blends three signals, all free and local:
  genre    cosine similarity of weighted genre vectors (enrichment tags)
  session  how often the user plays both artists on the same day
  graph    similar-artist edges (Last.fm today; Deezer/ListenBrainz later)

Clustering is average-linkage agglomerative on ≤ 40 artists — tiny, exact,
deterministic, and no dependencies beyond the standard library.
"""
from __future__ import annotations

import math
from collections import Counter, defaultdict
from dataclasses import dataclass, field

from services.taste.model import ArtistTaste, TasteModel

W_GENRE, W_SESSION, W_GRAPH = 0.45, 0.35, 0.20
MERGE_FLOOR = 0.12          # stop merging below this average similarity
MAX_ARTISTS = 40
MIN_CLUSTER_ARTISTS = 3   # smaller groups fold into their nearest cluster


@dataclass
class Cluster:
    artists: list[ArtistTaste]
    genre: str = ""
    genre_share: float = 0.0
    weight: float = 0.0
    keys: set[str] = field(default_factory=set)


def _cos(a: dict[str, float], b: dict[str, float]) -> float:
    if not a or not b:
        return 0.0
    dot = sum(w * b.get(g, 0.0) for g, w in a.items())
    na = math.sqrt(sum(w * w for w in a.values()))
    nb = math.sqrt(sum(w * w for w in b.values()))
    return dot / (na * nb) if na and nb else 0.0


def artist_similarity(model: TasteModel, keys: list[str]) -> dict[tuple[str, str], float]:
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

    sim: dict[tuple[str, str], float] = {}
    for i, a in enumerate(keys):
        for b in keys[i + 1:]:
            x, y = sorted((a, b))
            g = _cos(model.artists[a].genres, model.artists[b].genres)
            c = pair.get((x, y), 0)
            s = c / math.sqrt(counts[a] * counts[b]) if c else 0.0
            r = model.related.get(a, {}).get(b, 0.0)
            sim[(x, y)] = W_GENRE * g + W_SESSION * min(1.0, s) + W_GRAPH * r
    return sim


def build_clusters(model: TasteModel, max_clusters: int = 4) -> list[Cluster]:
    top = model.top_artists(MAX_ARTISTS, min_pos=1.0)
    if len(top) < 3:
        return [Cluster(artists=top, keys={a.key for a in top})] if top else []
    keys = [a.key for a in top]
    sim = artist_similarity(model, keys)

    def s(a: str, b: str) -> float:
        if a == b:
            return 1.0
        return sim.get(tuple(sorted((a, b))), 0.0)

    groups: list[list[str]] = [[k] for k in keys]
    target = max(1, min(max_clusters, len(keys) // 5))

    def link(g1: list[str], g2: list[str]) -> float:
        return sum(s(a, b) for a in g1 for b in g2) / (len(g1) * len(g2))

    while len(groups) > target:
        best = None
        for i in range(len(groups)):
            for j in range(i + 1, len(groups)):
                v = link(groups[i], groups[j])
                if best is None or v > best[0]:
                    best = (v, i, j)
        if best is None or best[0] < MERGE_FLOOR:
            break
        _, i, j = best
        groups[i] = groups[i] + groups[j]
        del groups[j]

    # Fold singletons into their nearest cluster (or drop if unrelated).
    big = [g for g in groups if len(g) >= MIN_CLUSTER_ARTISTS]
    small = [g for g in groups if len(g) < MIN_CLUSTER_ARTISTS]
    if not big:
        big = [keys]
        small = []
    for g in small:
        best = max(range(len(big)), key=lambda i: link(g, big[i]))
        if link(g, big[best]) > 0.03:
            big[best].extend(g)

    clusters: list[Cluster] = []
    for g in big:
        arts = sorted((model.artists[k] for k in g), key=lambda a: a.pos * a.mean, reverse=True)
        gw: dict[str, float] = defaultdict(float)
        total_w = 0.0
        for a in arts:
            w = a.pos * a.mean
            total_w += w
            for genre, gwt in a.genres.items():
                gw[genre] += w * gwt
        genre, share = "", 0.0
        if gw and total_w:
            genre, v = max(gw.items(), key=lambda x: x[1])
            share = v / total_w
        clusters.append(Cluster(
            artists=arts, genre=genre, genre_share=share,
            weight=total_w, keys={a.key for a in arts},
        ))
    clusters.sort(key=lambda c: c.weight, reverse=True)
    return clusters[:max_clusters]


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
