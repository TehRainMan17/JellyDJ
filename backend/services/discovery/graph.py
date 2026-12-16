"""
Unified artist-similarity graph.

Nodes are norm_artist() keys.  Edges come from every similarity source we
have cached, merged with max():

  ArtistRelation (source=lastfm)   Last.fm match score 0..1
  ArtistRelation (source=deezer)   Deezer related rank → 0.95..0.40
  PopularityCache "similar:<a>"    Last.fm getSimilar name lists without
                                   scores → rank-based 0.90..0.30

The graph is symmetrised (similarity is mutual enough for discovery) and
cached in-process for a few minutes so a multi-user refresh builds it once.
"""
from __future__ import annotations

import json
import time
from collections import defaultdict
from dataclasses import dataclass, field
from typing import Optional

from sqlalchemy.orm import Session

from services.taste.model import norm_artist, _VARIOUS

GRAPH_CACHE_SECS = 300
_cache: dict[str, tuple[float, "Graph"]] = {}


@dataclass
class Graph:
    adj: dict[str, dict[str, float]]
    names: dict[str, str]                       # key → display name
    out_sum: dict[str, float] = field(default_factory=dict)
    centrality: dict[str, float] = field(default_factory=dict)  # mean ≈ 1.0

    def name(self, key: str) -> str:
        return self.names.get(key, key)

    @property
    def n_nodes(self) -> int:
        return len(self.adj)

    @property
    def n_edges(self) -> int:
        return sum(len(v) for v in self.adj.values()) // 2


def _rank_weight(i: int, n: int, hi: float = 0.90, lo: float = 0.30) -> float:
    return round(hi - (hi - lo) * i / max(1, n - 1), 4) if n > 1 else hi


def build_graph(db: Session) -> Graph:
    from models import ArtistRelation, PopularityCache

    adj: dict[str, dict[str, float]] = defaultdict(dict)
    names: dict[str, str] = {}

    def _add(a_disp: str, b_disp: str, w: float) -> None:
        a, b = norm_artist(a_disp), norm_artist(b_disp)
        if not a or not b or a == b or a in _VARIOUS or b in _VARIOUS:
            return
        w = max(0.0, min(1.0, float(w or 0)))
        if w <= 0:
            return
        names.setdefault(a, a_disp.strip())
        names.setdefault(b, b_disp.strip())
        if w > adj[a].get(b, 0.0):
            adj[a][b] = w
            adj[b][a] = w

    for r in db.query(ArtistRelation.artist_a, ArtistRelation.artist_b,
                      ArtistRelation.match_score).all():
        _add(r.artist_a or "", r.artist_b or "", r.match_score)

    for row in db.query(PopularityCache.cache_key, PopularityCache.payload).filter(
            PopularityCache.cache_key.like("similar:%")).all():
        src = row.cache_key[len("similar:"):]
        try:
            sims = json.loads(row.payload).get("artists") or []
        except Exception:
            continue
        sims = [s for s in sims if isinstance(s, str) and s.strip()]
        for i, other in enumerate(sims):
            _add(src, other, _rank_weight(i, len(sims)))

    g = Graph(adj=dict(adj), names=names)
    _finalise(g)
    return g


def _finalise(g: Graph) -> None:
    g.out_sum = {u: sum(nb.values()) for u, nb in g.adj.items()}
    # Global centrality: mass each node receives in one random-walk step from a
    # uniform start.  Hubs that "everyone is similar to" score high; the engine
    # divides by this so they don't win by default.
    raw: dict[str, float] = defaultdict(float)
    for u, nb in g.adj.items():
        s = g.out_sum.get(u) or 1.0
        for v, w in nb.items():
            raw[v] += w / s
    n = len(raw) or 1
    mean = sum(raw.values()) / n if raw else 1.0
    g.centrality = {k: v / mean for k, v in raw.items()} if mean > 0 else dict(raw)


def get_graph(db: Session, max_age: float = GRAPH_CACHE_SECS) -> Graph:
    hit = _cache.get("g")
    if hit and time.time() - hit[0] < max_age:
        return hit[1]
    g = build_graph(db)
    _cache["g"] = (time.time(), g)
    return g


def invalidate() -> None:
    _cache.clear()


def propagate(g: Graph, init: dict[str, float], steps: int = 3, restart: float = 0.3,
              through: Optional[dict[str, float]] = None, through_default: float = 1.0,
              prune: float = 1e-7) -> dict[str, float]:
    """
    Truncated personalised random walk: Σ_{k=1..steps} ((1-restart)·Pᵀ)^k · init.

    `through` optionally scales the mass a node passes on (e.g. a library artist
    the user dislikes conducts less taste through it).  Tiny masses are pruned
    each step to bound work on large graphs.
    """
    total: dict[str, float] = defaultdict(float)
    frontier = {k: v for k, v in init.items() if v > 0 and k in g.adj}
    for _ in range(steps):
        nxt: dict[str, float] = defaultdict(float)
        for u, m in frontier.items():
            nb = g.adj.get(u)
            if not nb:
                continue
            if through is not None:
                m *= through.get(u, through_default)
            share = (1.0 - restart) * m / (g.out_sum.get(u) or 1.0)
            for v, w in nb.items():
                nxt[v] += share * w
        if not nxt:
            break
        cutoff = prune * sum(nxt.values())
        frontier = {k: v for k, v in nxt.items() if v >= cutoff}
        for k, v in frontier.items():
            total[k] += v
    return dict(total)
