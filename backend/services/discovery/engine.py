"""
Discovery Engine v3.

The question it answers: "which album, not in this library, will THIS person
love?"  Three lanes ask it three ways, and real outcomes decide how much each
lane gets to speak.

KINDRED — new artists where your taste converges
  1. Seeds: every library artist with a Taste Engine v2 like-rate above the
     floor, weighted log(1+evidence) × lift × guide-credit.  Guide-credit is
     learned: favourites whose past suggestions you loved get more say.
  2. Spread that mass over the unified similarity graph (Last.fm + Deezer)
     with a 3-step personalised random walk.  Library artists conduct in
     proportion to how much you like them; unknown artists conduct a little
     less.  An artist that several favourites point to accumulates mass from
     each — convergence is the strongest signal we have.
  3. Divide by global centrality^½.  Plain random walks reward hubs that
     every artist is "similar" to; this keeps the artists that are similar
     to *your* artists specifically.
  4. Negative seeds (artists you skip, rejected suggestions, flops) spread a
     penalty one hop: things like what you dislike sink.
  5. Mild popularity sanity (a 400-listener namesake is probably a mis-ID)
     and genre fit multipliers.  Popularity is a guard rail, not the score.

GAP — albums you're missing from artists you love
  Their most-played albums (Last.fm playcount) that aren't in the library,
  scored love × relative popularity within their catalogue.

FRESH — new releases from artists you love
  Albums/EPs released in the last 120 days by your loved artists, from the
  Deezer catalogue cache.  The taste-gated replacement for Lidarr's
  "monitor new releases", which grabbed everything from everyone.

ALLOCATION — Thompson sampling, twice
  * Each lane has a Beta posterior from outcomes (loved/liked/ignored after
    the album actually arrived).  Every refresh samples it to split slots,
    so lanes that keep landing get more of the queue, without ever starving
    one completely (kindred keeps a floor: discovery is the point).
  * Within a lane, each candidate's score is sampled from a Beta centred on
    its match with strength growing with evidence, so well-supported picks
    are stable and thin-evidence picks rotate through — exploration.
"""
from __future__ import annotations

import json
import logging
import math
import random
from collections import defaultdict
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from typing import Optional

from sqlalchemy.orm import Session

from services.discovery import albums as alb
from services.discovery import signals as sig
from services.discovery.graph import Graph, get_graph, propagate
from services.discovery.ownership import OwnedIndex, album_key, artist_key
from services.taste.model import TasteModel, get_model, norm_artist, norm_genre, _VARIOUS

log = logging.getLogger(__name__)

WALK_STEPS = 3
WALK_RESTART = 0.3
HUB_GAMMA = 0.5
NEG_PENALTY = 0.75
UNKNOWN_CONDUCTANCE = 0.8
KINDRED_FLOOR = 0.35
KINDRED_EVAL = 300            # top candidates to explain/score in detail
PER_SEED_CAP = 2
LOVED_FOR_GAP = 40
LOVED_FOR_FRESH = 60


@dataclass
class DiscoveryRec:
    artist_name: str
    album_name: str
    release_year: Optional[int]
    popularity_score: float           # display "match" 1..99
    image_url: Optional[str]
    why: str
    source_artist: str
    source_affinity: float
    lane: str
    evidence: dict = field(default_factory=dict)
    lastfm_listeners: float = 0.0
    rec_type: str = ""
    sample: float = 0.0
    match: float = 0.0


@dataclass
class Context:
    model: TasteModel
    graph: Graph
    seeds: sig.Seeds
    pos_init: dict[str, float]
    library: set[str]            # norm_artist keys (graph space) of library/played artists
    index: OwnedIndex            # spelling-proof "do we already have it?"
    excluded_albums: set[str]
    excluded_artists: set[str]
    catalog: alb.Catalog


# ── Context ──────────────────────────────────────────────────────────────────

def _akey(artist: str, album: str) -> str:
    return f"{artist_key(artist)}::{album_key(album)}"


def _library_keys(db: Session) -> set[str]:
    from models import LibraryTrack, Play
    library: set[str] = set()
    for r in db.query(LibraryTrack.artist_name, LibraryTrack.album_artist).filter(
            LibraryTrack.missing_since.is_(None)).distinct():
        for name in (r.artist_name, r.album_artist):
            k = norm_artist(name or "")
            if k and k not in _VARIOUS:
                library.add(k)
    for r in db.query(Play.artist_name).distinct():
        k = norm_artist(r.artist_name or "")
        if k:
            library.add(k)
    return library


def _exclusions(db: Session, user_id: str, library: set[str]) -> tuple[set[str], set[str]]:
    """(album keys never to suggest again, artist keys the kindred lane must skip)."""
    from models import DiscoveryQueueItem
    albums: set[str] = set()
    artists: set[str] = set()
    cutoff_reject = datetime.utcnow() - timedelta(days=365)
    cutoff_recent = datetime.utcnow() - timedelta(days=90)
    for it in db.query(DiscoveryQueueItem.artist_name, DiscoveryQueueItem.album_name,
                       DiscoveryQueueItem.status, DiscoveryQueueItem.added_at).filter(
            DiscoveryQueueItem.user_id == user_id).all():
        albums.add(_akey(it.artist_name or "", it.album_name or ""))
        if it.status == "owned":
            # The user told us they have it — the matcher missed a spelling.
            # Treat the artist as known so they're never pitched as "new".
            artists.add(artist_key(it.artist_name or ""))
            continue
        when = it.added_at or datetime.utcnow()
        if norm_artist(it.artist_name or "") not in library:
            k = artist_key(it.artist_name or "")
            if it.status == "rejected" and when >= cutoff_reject:
                artists.add(k)
            elif it.status in ("approved", "snoozed") and when >= cutoff_recent:
                artists.add(k)       # already getting / parked an album from them
    return albums, artists


def build_context(db: Session, user_id: str) -> Optional[Context]:
    model = get_model(db, user_id)
    library = _library_keys(db)
    index = OwnedIndex.from_library(db)
    credit = sig.seed_credit(db, user_id)
    negs = sig.explicit_negatives(db, user_id, library)
    seeds = sig.seeds(model, credit=credit, extra_neg=negs)
    if not seeds.pos:
        log.info("Discovery v3: no positive taste seeds for %s yet", user_id[:8])
        return None
    ex_albums, ex_artists = _exclusions(db, user_id, library)
    return Context(
        model=model, graph=get_graph(db), seeds=seeds, pos_init=sig.normalise(seeds.pos),
        library=library, index=index, excluded_albums=ex_albums, excluded_artists=ex_artists,
        catalog=alb.Catalog(db),
    )


# ── Kindred ──────────────────────────────────────────────────────────────────

def kindred_affinity(ctx: Context) -> list[tuple[str, float]]:
    """All reachable unknown artists, (key, affinity 0..1) best first."""
    g, model = ctx.graph, ctx.model
    through = {k: min(1.2, 0.5 + a.mean) for k, a in model.artists.items()}
    pos = propagate(g, ctx.pos_init, steps=WALK_STEPS, restart=WALK_RESTART,
                    through=through, through_default=UNKNOWN_CONDUCTANCE)
    neg_init = sig.normalise(ctx.seeds.neg)
    neg = propagate(g, neg_init, steps=1, restart=0.0) if neg_init else {}
    for k, v in neg_init.items():
        neg[k] = neg.get(k, 0.0) + v

    raw = {}
    for v, m in pos.items():
        if v in ctx.library or v in _VARIOUS or v.startswith("~"):
            continue
        name = g.name(v)
        if artist_key(name) in ctx.excluded_artists or ctx.index.has_artist(name):
            continue          # spelled differently, but it's an artist you have / rejected
        raw[v] = m / (g.centrality.get(v, 1.0) ** HUB_GAMMA)
    if not raw:
        return []
    top = max(raw.values())
    nref = max((neg.get(v, 0.0) for v in raw), default=0.0)
    out = []
    for v, r in raw.items():
        a = r / top
        if nref > 0 and neg.get(v):
            a *= 1.0 - NEG_PENALTY * min(1.0, neg[v] / nref)
        out.append((v, a))
    out.sort(key=lambda x: -x[1])
    return out


def explain(ctx: Context, v: str) -> dict:
    """Which favourites lead to v, and how (direct or via one intermediate)."""
    g, P = ctx.graph, ctx.pos_init
    contrib: dict[str, float] = defaultdict(float)
    via_best: dict[str, tuple[float, str]] = {}
    direct_total = via_total = 0.0
    for m, w_mv in g.adj.get(v, {}).items():
        if m in P:
            c = P[m] * w_mv / (g.out_sum.get(m) or 1.0)
            contrib[m] += c
            direct_total += c
            continue
        p_mv = w_mv / (g.out_sum.get(m) or 1.0)
        for u, w_um in g.adj.get(m, {}).items():
            if u in P:
                c = P[u] * w_um / (g.out_sum.get(u) or 1.0) * (1 - WALK_RESTART) * p_mv
                contrib[u] += c
                via_total += c
                if c > via_best.get(u, (0.0, ""))[0]:
                    via_best[u] = (c, m)
    total = sum(contrib.values()) or 1.0
    ranked = sorted(contrib.items(), key=lambda x: -x[1])
    seeds = [{"key": k, "name": ctx.model.artists[k].name if k in ctx.model.artists else g.name(k),
              "share": round(c / total, 3),
              "via": g.name(via_best[k][1]) if k in via_best and k not in g.adj.get(v, {}) else None}
             for k, c in ranked[:4]]
    return {
        "seeds": seeds,
        "convergence": sum(1 for _, c in ranked if c / total >= 0.08),
        "hops": 1 if direct_total >= via_total else 2,
    }


def _names(xs: list[str]) -> str:
    if len(xs) == 1:
        return xs[0]
    return ", ".join(xs[:-1]) + " and " + xs[-1]


def _kindred_why(ev: dict, album: alb.AlbumPick) -> str:
    seeds = [s for s in ev["seeds"] if s["share"] >= 0.08] or ev["seeds"][:1]
    names = [s["name"] for s in seeds[:3]]
    if ev["convergence"] >= 2:
        head = f"{ev['convergence']} of your favourites point here: {_names(names)}."
    elif ev["hops"] == 2 and seeds and seeds[0].get("via"):
        head = f"Two steps out from {names[0]}, by way of {seeds[0]['via']}."
    else:
        head = f"Close to {names[0]}, one of your favourites."
    tail = (" Start with their most-played album." if album.rank == 1
            else " Start here: their most-played album you don't own.")
    return head + tail


def _listeners_mult(info: dict) -> tuple[float, float]:
    L = float(info.get("listener_count") or 0)
    if L <= 0:
        return 0.85, 0.0
    x = (math.log10(L + 1) - 3.0) / 3.0          # 1k → 0, 1M → 1
    return 0.7 + 0.3 * max(0.0, min(1.0, x)), min(100.0, math.log1p(L) / math.log1p(1e7) * 100)


def _genre_mult(model: TasteModel, info: dict) -> tuple[float, Optional[str]]:
    tags = [norm_genre(t) for t in (info.get("tags") or [])[:5] if isinstance(t, str)]
    if not tags or not model.genre_affinity:
        return 1.0, (tags[0] if tags else None)
    g = max((model.genre_affinity.get(t, 0.0) for t in tags), default=0.0)
    return 0.85 + 0.3 * g, tags[0]


def kindred_candidates(ctx: Context, limit: int = KINDRED_EVAL) -> list[DiscoveryRec]:
    from services.recommender import _is_holiday_artist
    out = []
    for v, aff in kindred_affinity(ctx)[:limit]:
        if aff <= 0.01:
            break
        name = ctx.graph.name(v)
        info = ctx.catalog.artist_info(name)
        tags = [t for t in (info.get("tags") or []) if isinstance(t, str)]
        if _is_holiday_artist(name.lower(), tags):
            continue
        pick = alb.entry_album(ctx.catalog, name, lambda t, n=name: ctx.index.owns_album(n, t))
        if pick is None:
            continue             # frontier crawler will fetch their albums
        if _akey(name, pick.title) in ctx.excluded_albums:
            continue
        ev = explain(ctx, v)
        if not ev["seeds"]:
            continue
        m_pop, listeners = _listeners_mult(info)
        m_gen, genre = _genre_mult(ctx.model, info)
        match = max(0.0, min(1.0, aff * m_pop * m_gen))
        lead = ev["seeds"][0]
        ev.update({"lane": "kindred", "affinity": round(aff, 4), "genre": genre,
                   "album_rank": pick.rank})
        out.append(DiscoveryRec(
            artist_name=info.get("name") or name, album_name=pick.title, release_year=None,
            popularity_score=0.0, image_url=pick.image_url or info.get("image_url"),
            why=_kindred_why(ev, pick), source_artist=lead["name"],
            source_affinity=round(100 * ctx.seeds.love.get(lead["key"], 0.0), 1),
            lane="kindred", evidence=ev, lastfm_listeners=round(listeners, 1),
            rec_type="new_artist", match=match,
        ))
    return out


# ── Gap + Fresh ──────────────────────────────────────────────────────────────

def _loved(ctx: Context, n: int) -> list[tuple[str, float]]:
    return sorted(ctx.seeds.love.items(), key=lambda x: -x[1])[:n]


def gap_candidates(ctx: Context) -> list[DiscoveryRec]:
    out = []
    for k, love in _loved(ctx, LOVED_FOR_GAP):
        name = ctx.model.artists[k].name
        owned = ctx.index.owned_album_titles(name)
        for pick in alb.gap_albums(ctx.catalog, name, lambda t, n=name: ctx.index.owns_album(n, t),
                                   len(owned)):
            if _akey(name, pick.title) in ctx.excluded_albums:
                continue
            match = (love ** 0.7) * pick.rel
            nth = "most-played album" if pick.rank == 1 else f"#{pick.rank} most-played album"
            out.append(DiscoveryRec(
                artist_name=name, album_name=pick.title, release_year=None, popularity_score=0.0,
                image_url=pick.image_url,
                why=(f"You love {name} but don't have {pick.title} — their {nth}"
                     f" ({len(owned)} of their albums in your library)."),
                source_artist=name, source_affinity=round(100 * love, 1), lane="gap",
                evidence={"lane": "gap", "seeds": [{"key": k, "name": name, "share": 1.0}],
                          "love": round(love, 3), "album_rank": pick.rank, "album_rel": pick.rel},
                rec_type="missing_album", match=match,
            ))
            break                 # one gap per artist per refresh
    return out


def fresh_candidates(ctx: Context, today=None) -> list[DiscoveryRec]:
    out = []
    for k, love in _loved(ctx, LOVED_FOR_FRESH):
        name = ctx.model.artists[k].name
        for pick in alb.fresh_albums(ctx.catalog, name, lambda t, n=name: ctx.index.owns_album(n, t),
                                     today=today):
            if _akey(name, pick.title) in ctx.excluded_albums:
                continue
            kind = "EP" if pick.record_type == "ep" else "album"
            out.append(DiscoveryRec(
                artist_name=name, album_name=pick.title,
                release_year=int(pick.release_date[:4]) if pick.release_date else None,
                popularity_score=0.0, image_url=pick.image_url,
                why=f"New {kind} from {name}, released {pick.release_date}.",
                source_artist=name, source_affinity=round(100 * love, 1), lane="fresh",
                evidence={"lane": "fresh", "seeds": [{"key": k, "name": name, "share": 1.0}],
                          "love": round(love, 3), "released": pick.release_date},
                rec_type="missing_album", match=(love ** 0.5) * pick.rel,
            ))
            break
    return out


# ── Allocation ───────────────────────────────────────────────────────────────

def _thompson(rec: DiscoveryRec, rng: random.Random) -> float:
    if rec.lane == "kindred":
        k = 4.0 + 8.0 * min(1.0, rec.evidence.get("convergence", 1) / 4.0)
    else:
        k = 10.0
    m = max(0.001, min(0.999, rec.match))
    return rng.betavariate(1.0 + k * m, 1.0 + k * (1.0 - m))


def lane_quotas(n: int, posteriors: dict[str, dict], available: dict[str, int],
                rng: random.Random) -> dict[str, int]:
    lanes = [l for l in sig.LANES if available.get(l, 0) > 0]
    if not lanes or n <= 0:
        return {}
    theta = {l: rng.betavariate(posteriors[l]["a"], posteriors[l]["b"]) for l in lanes}
    tot = sum(theta.values()) or 1.0
    share = {l: theta[l] / tot for l in lanes}
    if "kindred" in share and len(lanes) > 1 and share["kindred"] < KINDRED_FLOOR:
        rest = 1.0 - share["kindred"]
        share = {l: (KINDRED_FLOOR if l == "kindred" else s * (1 - KINDRED_FLOOR) / rest)
                 for l, s in share.items()}
    quotas = {l: min(available[l], int(share[l] * n)) for l in lanes}
    # hand out the remainder by share, respecting availability
    while sum(quotas.values()) < n:
        open_ = [l for l in lanes if quotas[l] < available[l]]
        if not open_:
            break
        l = max(open_, key=lambda x: share[x] * n - quotas[x])
        quotas[l] += 1
    return quotas


def _interleave(chosen: dict[str, list[DiscoveryRec]], quotas: dict[str, int]) -> list[DiscoveryRec]:
    taken = {l: 0 for l in chosen}
    out = []
    while True:
        open_ = [l for l in chosen if taken[l] < len(chosen[l])]
        if not open_:
            return out
        l = min(open_, key=lambda x: (taken[x] / max(1, quotas.get(x, 1)), -chosen[x][taken[x]].sample))
        out.append(chosen[l][taken[l]])
        taken[l] += 1


def recommend(db: Session, user_id: str, limit: int, rng: Optional[random.Random] = None,
              global_seen: Optional[set] = None, today=None) -> list[DiscoveryRec]:
    rng = rng or random.Random()
    ctx = build_context(db, user_id)
    if ctx is None:
        return []
    pools = {
        "kindred": kindred_candidates(ctx),
        "gap": gap_candidates(ctx),
        "fresh": fresh_candidates(ctx, today=today),
    }
    for recs in pools.values():
        for r in recs:
            r.sample = _thompson(r, rng)
            r.popularity_score = round(max(1.0, min(99.0, 100.0 * r.match)), 1)
            r.evidence["match"] = round(r.match, 4)
        recs.sort(key=lambda r: -r.sample)

    seen = global_seen if global_seen is not None else set()
    picked: dict[str, list[DiscoveryRec]] = {l: [] for l in pools}
    seed_counts: dict[str, int] = defaultdict(int)
    genre_counts: dict[str, int] = defaultdict(int)
    genre_cap = max(2, limit // 4)
    for lane, recs in pools.items():
        for r in recs:
            key = _akey(r.artist_name, r.album_name)
            if key in seen:
                continue
            if lane == "kindred":
                lead = r.evidence["seeds"][0]["key"]
                g = r.evidence.get("genre")
                if seed_counts[lead] >= PER_SEED_CAP or (g and genre_counts[g] >= genre_cap):
                    continue
                seed_counts[lead] += 1
                if g:
                    genre_counts[g] += 1
            picked[lane].append(r)
            seen.add(key)

    posteriors = sig.lane_posteriors(db, user_id)
    quotas = lane_quotas(limit, posteriors, {l: len(v) for l, v in picked.items()}, rng)
    chosen = {l: picked[l][:q] for l, q in quotas.items() if q > 0}
    # release the album keys we didn't end up using so other users can get them
    for l, recs in picked.items():
        for r in recs[quotas.get(l, 0):]:
            seen.discard(_akey(r.artist_name, r.album_name))
    out = _interleave(chosen, quotas)
    log.info("Discovery v3 [%s]: pools kindred=%d gap=%d fresh=%d → quotas %s",
             user_id[:8], len(pools["kindred"]), len(pools["gap"]), len(pools["fresh"]), quotas)
    return out


def report(db: Session, user_id: str) -> dict:
    """Everything the UI needs to show how discovery is thinking and learning."""
    from models import DiscoveryQueueItem
    post = sig.lane_posteriors(db, user_id)
    credit = sig.seed_credit(db, user_id)
    model = get_model(db, user_id)
    g = get_graph(db)
    recent = (db.query(DiscoveryQueueItem)
              .filter(DiscoveryQueueItem.user_id == user_id,
                      DiscoveryQueueItem.lidarr_sent.is_(True))
              .order_by(DiscoveryQueueItem.actioned_at.desc()).limit(30).all())
    outcomes = defaultdict(int)
    for it in recent:
        outcomes[it.outcome or "waiting"] += 1
    library = _library_keys(db)
    guides = sorted(credit.items(), key=lambda x: -x[1])
    def _gname(k): return model.artists[k].name if k in model.artists else g.name(k)
    return {
        "lanes": {l: {"mean": round(p["mean"], 3), "outcomes": p["outcomes"],
                      "rejected": p["rejected"], "hits": round(p["hits"], 2)}
                  for l, p in post.items()},
        "outcomes": dict(outcomes),
        "recent": [{
            "id": it.id, "artist_name": it.artist_name, "album_name": it.album_name,
            "lane": it.lane or "legacy", "outcome": it.outcome or "waiting",
            "outcome_score": it.outcome_score, "plays": it.outcome_plays,
            "arrived_at": it.arrived_at, "sent_at": it.actioned_at,
        } for it in recent],
        "best_guides": [{"name": _gname(k), "credit": round(c, 2)} for k, c in guides[:5] if c > 1.0],
        "weak_guides": [{"name": _gname(k), "credit": round(c, 2)} for k, c in guides[::-1][:5] if c < 1.0],
        "map": {
            "artists_known": g.n_nodes,
            "connections": g.n_edges,
            "in_library": len(library),
            "beyond_library": max(0, g.n_nodes - len(library & set(g.adj))),
        },
    }


def prepare_run(user_ids: list[str]) -> dict:
    """
    Once per discovery refresh, before per-user recommendations:
      1. judge outcomes of everything already sent (the learning signal)
      2. spend the frontier budget un-fogging the most promising map areas
    Opens its own session; safe to run in a worker thread.
    """
    from database import SessionLocal
    from services.discovery.frontier import explore
    import time as _t
    db = SessionLocal()
    out: dict = {}
    t0 = _t.monotonic()
    try:
        try:
            out["outcomes"] = sig.evaluate_outcomes(db)
        except Exception as exc:
            db.rollback()
            log.warning("Discovery: outcome evaluation failed: %s", exc, exc_info=True)
        try:
            out["frontier"] = explore(db, user_ids)
        except Exception as exc:
            db.rollback()
            log.warning("Discovery: frontier crawl failed: %s", exc, exc_info=True)
        log.info("Discovery prepare (outcomes + frontier crawl): %.1fs", _t.monotonic() - t0)
        return out
    finally:
        db.close()
