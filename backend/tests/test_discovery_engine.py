"""
Tests for Discovery Engine v3 (services/discovery/*) and the Lidarr request
safety contract (services/lidarr.py + routers/discovery._send_to_lidarr).

The synthetic world:
  Library artists  Alpha, Bravo, Charlie  — loved (many plays, favourites)
                   Dud                    — disliked (repeated early skips)
  Unknown artists  Convergent — similar to Alpha, Bravo AND Charlie (moderate)
                   Hubster    — very similar to Alpha only, but also "similar"
                                to 30 unrelated artists (a global hub)
                   Dudlike    — similar to Dud (strongly) and Alpha (weakly)

Run with: python -m pytest tests/test_discovery_engine.py -v
"""
import asyncio
import json
import os
import random
import sys
from datetime import date, datetime, timedelta

sys.path.insert(0, os.path.dirname(os.path.dirname(__file__)))
os.environ.setdefault("SECRET_KEY", "test-secret-key-for-discovery-tests-0123456789abc")

import httpx
import pytest
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool

import models  # noqa: F401
from database import Base
from models import (
    ArtistRelation, DiscoveryQueueItem, LibraryTrack, Play, PlaybackEvent, PopularityCache,
)
from services import lidarr as L
from services.discovery import albums as alb
from services.discovery import engine as E
from services.discovery import frontier as F
from services.discovery import graph as G
from services.discovery import signals as S
from services.taste import model as taste_model

USER = "user1"
NOW = datetime.utcnow()


# ── Fixtures ─────────────────────────────────────────────────────────────────

@pytest.fixture
def db():
    engine = create_engine("sqlite://", connect_args={"check_same_thread": False},
                           poolclass=StaticPool)
    Base.metadata.create_all(bind=engine)
    s = sessionmaker(bind=engine)()
    taste_model.invalidate()
    G.invalidate()
    yield s
    s.close()
    taste_model.invalidate()
    G.invalidate()


def _track(db, iid, artist, album, added_days=400):
    db.add(LibraryTrack(jellyfin_item_id=iid, track_name=iid, artist_name=artist,
                        album_artist=artist, album_name=album, duration_ticks=200 * 10_000_000,
                        date_added=NOW - timedelta(days=added_days),
                        first_seen=NOW - timedelta(days=added_days)))


def _cache(db, key, payload, days=30):
    db.add(PopularityCache(cache_key=key, payload=json.dumps(payload),
                           expires_at=NOW + timedelta(days=days)))


def _rel(db, a, b, m, source="lastfm"):
    db.add(ArtistRelation(artist_a=a, artist_b=b, match_score=m, source=source))


def _seed_world(db):
    for artist in ("Alpha", "Bravo", "Charlie"):
        for i in range(4):
            iid = f"{artist}-{i}"
            _track(db, iid, artist, f"{artist} Record")
            db.add(Play(user_id=USER, jellyfin_item_id=iid, play_count=25,
                        last_played=NOW - timedelta(days=3), is_favorite=(i == 0)))
    for i in range(4):
        iid = f"Dud-{i}"
        _track(db, iid, "Dud", "Dud Record")
        for j in range(3):
            db.add(PlaybackEvent(user_id=USER, jellyfin_item_id=iid, completion_pct="0.05",
                                 was_skip=True, received_at=NOW - timedelta(days=2 + j),
                                 session_id=f"s{j}"))
    # Graph
    for a in ("Alpha", "Bravo", "Charlie"):
        _rel(db, a, "Convergent", 0.55)
    _rel(db, "Alpha", "Hubster", 0.95)
    for i in range(30):
        _rel(db, f"Rando{i}", "Hubster", 0.9)
        _rel(db, f"Rando{i}", f"Rando{(i + 1) % 30}", 0.5)
    _rel(db, "Dud", "Dudlike", 0.95)
    _rel(db, "Alpha", "Dudlike", 0.40)
    # Albums + stats for the unknowns
    for name in ("Convergent", "Hubster", "Dudlike"):
        _cache(db, f"artist:{name.lower()}", {"name": name, "listener_count": 250_000,
                                              "tags": ["indie rock"]})
        _cache(db, f"discography:{name.lower()}", {"albums": [
            {"name": f"{name} Greatest Hits", "playcount": 9_000_000},
            {"name": f"{name} Debut", "playcount": 3_000_000, "image_url": "http://img"},
            {"name": f"{name} Second", "playcount": 1_000_000},
        ]})
    db.commit()


# ── Lidarr: matching + payloads ──────────────────────────────────────────────

def test_norm_album_strips_editions():
    assert L.norm_album("Currents (Deluxe Edition)") == "currents"
    assert L.norm_album("AM [Remastered 2023]") == "am"
    assert L.norm_album("Rumours - 2004 Remaster") == "rumours"


def test_album_match_is_strict():
    assert L.album_match_score("Currents", "Currents (Deluxe)") == 1.0
    assert L.album_match_score("Lonerism", "Lonerism B-Sides & Remixes") == 0.0  # too short a share
    assert L.album_match_score("Hits", "Greatest Hits Live") == 0.0
    assert L.album_match_score("The Slow Rush", "Slow Rush") == 0.9
    assert L.album_match_score("", "Anything") == 0.0


def test_pick_album_prefers_album_type_and_never_guesses():
    albums = [
        {"id": 1, "title": "Currents (Deluxe)", "albumType": "Album", "releaseDate": "2016-01-01"},
        {"id": 2, "title": "Currents", "albumType": "Album", "releaseDate": "2015-07-17"},
        {"id": 3, "title": "Currents", "albumType": "Single", "releaseDate": "2015-01-01"},
        {"id": 4, "title": "Innerspeaker", "albumType": "Album"},
    ]
    assert L.pick_album(albums, "Currents")["id"] == 2
    assert L.pick_album(albums, "Lonerism") is None
    assert L.pick_album(albums, "") is None


def test_safe_add_payload_monitors_nothing():
    p = L.safe_add_payload({"artistName": "X", "albums": [{"title": "A", "monitored": True}]}, 3, 4, "/m")
    assert p["monitorNewItems"] == "none"
    assert p["addOptions"]["monitor"] == "none"
    assert p["addOptions"]["monitorNewItems"] == "none"
    assert p["addOptions"]["searchForMissingAlbums"] is False
    assert all(a["monitored"] is False for a in p["albums"])
    assert (p["qualityProfileId"], p["metadataProfileId"], p["rootFolderPath"]) == (3, 4, "/m")


def test_new_release_risk_list():
    risky = L.artists_grabbing_new_releases([
        {"id": 1, "artistName": "B", "monitored": True, "monitorNewItems": "all"},
        {"id": 2, "artistName": "A", "monitored": True},                      # default = all
        {"id": 3, "artistName": "C", "monitored": True, "monitorNewItems": "none"},
        {"id": 4, "artistName": "D", "monitored": False, "monitorNewItems": "all"},
    ])
    assert [a["id"] for a in risky] == [2, 1]


# ── Lidarr: the send function against a fake Lidarr ─────────────────────────

class FakeLidarr:
    def __init__(self, existing=False, albums=None, search_status=201):
        self.calls = []
        self.existing = existing
        self.albums = albums if albums is not None else [
            {"id": 11, "title": "Debut", "albumType": "Album"},
            {"id": 12, "title": "Second", "albumType": "Album"},
        ]
        self.search_status = search_status

    def handler(self, request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content) if request.content else None
        self.calls.append((request.method, request.url.path, body))
        p, m = request.url.path, request.method
        artist = {"foreignArtistId": "mb-1", "artistName": "Newbie", "albums": []}
        if p == "/api/v1/artist/lookup":
            return httpx.Response(200, json=[artist])
        if p == "/api/v1/artist" and m == "GET":
            return httpx.Response(200, json=[{**artist, "id": 7}] if self.existing else [])
        if p == "/api/v1/artist" and m == "POST":
            return httpx.Response(201, json={"id": 7})
        if p == "/api/v1/rootfolder":
            return httpx.Response(200, json=[{"path": "/music"}])
        if p == "/api/v1/qualityprofile":
            return httpx.Response(200, json=[{"id": 1, "name": "Any"}, {"id": 5, "name": "JellyDJ"}])
        if p == "/api/v1/metadataprofile":
            return httpx.Response(200, json=[{"id": 2}])
        if p == "/api/v1/album" and m == "GET":
            return httpx.Response(200, json=self.albums)
        if p == "/api/v1/album/monitor":
            return httpx.Response(202, json=[])
        if p == "/api/v1/command":
            if body and body.get("name") == "AlbumSearch":
                return httpx.Response(self.search_status, json={})
            return httpx.Response(201, json={})
        return httpx.Response(404)

    def commands(self):
        return [b["name"] for (m, p, b) in self.calls if p == "/api/v1/command"]


async def _nosleep(_):
    return None


def _send(fake, album):
    from routers.discovery import _send_to_lidarr
    return asyncio.run(_send_to_lidarr("Newbie", album, "http://lidarr", "k",
                                       transport=httpx.MockTransport(fake.handler), sleep=_nosleep))


def test_send_without_album_makes_no_request():
    fake = FakeLidarr()
    r = _send(fake, "")
    assert r["ok"] is False and fake.calls == []


def test_send_new_artist_requests_exactly_one_album():
    fake = FakeLidarr()
    r = _send(fake, "Second")
    assert r["ok"] is True and r["album_name"] == "Second"
    post = next(b for (m, p, b) in fake.calls if m == "POST" and p == "/api/v1/artist")
    assert post["monitorNewItems"] == "none" and post["addOptions"]["monitor"] == "none"
    assert post["qualityProfileId"] == 5
    mon = next(b for (m, p, b) in fake.calls if p == "/api/v1/album/monitor")
    assert mon == {"albumIds": [12], "monitored": True}
    assert fake.commands() == ["RefreshArtist", "AlbumSearch"]


def test_send_no_match_requests_nothing():
    fake = FakeLidarr(existing=True)
    r = _send(fake, "Totally Different Title")
    assert r["ok"] is False
    assert not any(p == "/api/v1/album/monitor" for (_, p, _) in fake.calls)
    assert "AlbumSearch" not in fake.commands() and "ArtistSearch" not in fake.commands()
    assert not any(m == "POST" and p == "/api/v1/artist" for (m, p, _) in fake.calls)


def test_send_failed_search_never_falls_back_to_artist_search():
    fake = FakeLidarr(existing=True, search_status=500)
    r = _send(fake, "Debut")
    assert r["ok"] is True           # monitored → RSS will pick it up
    assert "ArtistSearch" not in fake.commands()


def test_resolve_track_album_prefers_full_album():
    from services.deezer import resolve_track_album

    def fetch(path, params):
        return {"data": [
            {"title": "Hit Song", "artist": {"name": "Star"}, "album": {"title": "Hit Song"}},
            {"title": "Hit Song", "artist": {"name": "Star"}, "album": {"title": "The Big Album"}},
            {"title": "Hit Song", "artist": {"name": "Cover Band"}, "album": {"title": "Covers"}},
        ]}
    assert resolve_track_album("Star", "Hit Song", fetch=fetch) == "The Big Album"
    assert resolve_track_album("Nobody", "Hit Song", fetch=fetch) == ""


# ── Graph ────────────────────────────────────────────────────────────────────

def test_graph_merges_sources_symmetrically(db):
    _rel(db, "A", "B", 0.4)
    _rel(db, "B", "A", 0.7, source="deezer")
    _cache(db, "similar:a", {"artists": ["C", "D"]})
    db.commit()
    g = G.build_graph(db)
    assert g.adj["a"]["b"] == g.adj["b"]["a"] == 0.7
    assert g.adj["c"]["a"] == pytest.approx(0.9)
    assert g.adj["a"]["d"] == pytest.approx(0.3)
    assert g.names["c"] == "C"


def test_propagate_reaches_two_hops_and_attenuates(db):
    _rel(db, "A", "B", 1.0)
    _rel(db, "B", "C", 1.0)
    db.commit()
    g = G.build_graph(db)
    full = G.propagate(g, {"a": 1.0}, steps=2, restart=0.0)
    damp = G.propagate(g, {"a": 1.0}, steps=2, restart=0.0, through={"b": 0.0}, through_default=1.0)
    assert full.get("c", 0) > 0
    assert damp.get("c", 0) == 0


# ── Kindred lane ─────────────────────────────────────────────────────────────

def test_convergence_beats_hub_and_dislike_sinks(db):
    _seed_world(db)
    ctx = E.build_context(db, USER)
    aff = dict(E.kindred_affinity(ctx))
    assert aff["convergent"] == pytest.approx(1.0)
    assert aff["convergent"] > aff["hubster"]
    assert "dud" in ctx.seeds.neg
    assert aff.get("dudlike", 0) < aff["convergent"] * 0.5
    for k in ("alpha", "bravo", "charlie", "dud"):
        assert k not in aff        # library artists are never candidates


def test_kindred_rec_explains_convergence_and_skips_compilations(db):
    _seed_world(db)
    ctx = E.build_context(db, USER)
    recs = {r.artist_name: r for r in E.kindred_candidates(ctx)}
    r = recs["Convergent"]
    assert r.album_name == "Convergent Debut"            # hits compilation skipped
    assert r.evidence["convergence"] == 3
    assert "3 of your favourites point here" in r.why
    assert {s["name"] for s in r.evidence["seeds"]} >= {"Alpha", "Bravo", "Charlie"}


def test_rejected_artist_is_excluded_and_becomes_negative(db):
    _seed_world(db)
    db.add(DiscoveryQueueItem(user_id=USER, artist_name="Convergent", album_name="Convergent Debut",
                              status="rejected", added_at=NOW - timedelta(days=5)))
    db.commit()
    ctx = E.build_context(db, USER)
    assert "convergent" in ctx.excluded_artists
    assert "convergent" in ctx.seeds.neg
    assert all(r.artist_name != "Convergent" for r in E.kindred_candidates(ctx))


def test_artist_without_known_albums_waits_for_frontier(db):
    _seed_world(db)
    _rel(db, "Alpha", "Mystery", 0.9)
    _rel(db, "Bravo", "Mystery", 0.9)
    db.commit()
    G.invalidate()
    ctx = E.build_context(db, USER)
    assert "mystery" in dict(E.kindred_affinity(ctx))
    assert all(r.artist_name != "Mystery" for r in E.kindred_candidates(ctx))


# ── Gap + Fresh lanes ────────────────────────────────────────────────────────

def test_gap_lane_picks_most_played_unowned_album(db):
    _seed_world(db)
    _cache(db, "discography:alpha", {"albums": [
        {"name": "Alpha Record", "playcount": 5_000_000},       # owned
        {"name": "Alpha Breakthrough", "playcount": 4_000_000},
        {"name": "Alpha Live at Wembley", "playcount": 3_000_000},
        {"name": "Alpha Obscure", "playcount": 10_000},
    ]})
    db.commit()
    ctx = E.build_context(db, USER)
    gaps = {r.artist_name: r for r in E.gap_candidates(ctx)}
    r = gaps["Alpha"]
    assert r.album_name == "Alpha Breakthrough" and r.lane == "gap"
    assert "#2 most-played album" in r.why


def test_gap_lane_respects_previous_requests(db):
    _seed_world(db)
    _cache(db, "discography:alpha", {"albums": [
        {"name": "Alpha Record", "playcount": 5_000_000},
        {"name": "Alpha Breakthrough", "playcount": 4_000_000},
    ]})
    db.add(DiscoveryQueueItem(user_id=USER, artist_name="Alpha", album_name="Alpha Breakthrough",
                              status="approved", lidarr_sent=True))
    db.commit()
    ctx = E.build_context(db, USER)
    assert all(r.artist_name != "Alpha" for r in E.gap_candidates(ctx))


def test_fresh_lane_only_recent_releases_from_loved_artists(db):
    _seed_world(db)
    today = date(2026, 12, 16)
    _cache(db, "deezer:albums:bravo", {"albums": [
        {"title": "Bravo New", "release_date": "2026-11-20", "record_type": "album"},
        {"title": "Bravo Old", "release_date": "2019-01-01", "record_type": "album"},
        {"title": "Bravo Single", "release_date": "2026-12-01", "record_type": "single"},
    ]})
    _cache(db, "deezer:albums:dud", {"albums": [
        {"title": "Dud New", "release_date": "2026-12-01", "record_type": "album"},
    ]})
    db.commit()
    ctx = E.build_context(db, USER)
    fresh = E.fresh_candidates(ctx, today=today)
    assert [(r.artist_name, r.album_name) for r in fresh] == [("Bravo", "Bravo New")]
    assert fresh[0].release_year == 2026 and "released 2026-11-20" in fresh[0].why


def test_bad_album_filter():
    assert alb.is_bad_album("Greatest Hits")
    assert alb.is_bad_album("Live at Leeds")
    assert alb.is_bad_album("Nevermind (Live)")
    assert not alb.is_bad_album("Live Through This")
    assert not alb.is_bad_album("Fool's Gold")


# ── Outcomes + learning ──────────────────────────────────────────────────────

@pytest.mark.parametrize("args,expected", [
    ((10, 0, 0, 0, True, 1), "loved"),
    ((10, 5, 15, 2, False, 30), "loved"),
    ((10, 3, 4, 1, False, 30), "liked"),
    ((10, 1, 3, 3, False, 30), "meh"),
    ((10, 0, 0, 0, False, 30), "ignored"),
    ((10, 0, 0, 0, False, 5), "waiting"),
    ((10, 1, 1, 0, False, 5), "waiting"),
])
def test_judge(args, expected):
    assert S.judge(*args)[0] == expected


def _sent(db, artist, album, lane="kindred", days_ago=40, seeds=None, user=USER):
    it = DiscoveryQueueItem(user_id=user, artist_name=artist, album_name=album, status="approved",
                            lidarr_sent=True, lane=lane, actioned_at=NOW - timedelta(days=days_ago),
                            added_at=NOW - timedelta(days=days_ago),
                            evidence=json.dumps({"seeds": seeds or []}))
    db.add(it)
    return it


def test_evaluate_outcomes_end_to_end(db):
    loved = _sent(db, "Newbie", "First Album", seeds=[{"key": "alpha", "share": 1.0}])
    ignored = _sent(db, "Snoozer", "Boring", lane="gap", seeds=[{"key": "bravo", "share": 1.0}])
    lost = _sent(db, "Ghost", "Never", days_ago=60)
    for i in range(6):
        _track(db, f"n{i}", "Newbie", "First Album (Deluxe)", added_days=30)
        db.add(Play(user_id=USER, jellyfin_item_id=f"n{i}", play_count=3))
        _track(db, f"z{i}", "Snoozer", "Boring", added_days=30)
    db.commit()
    S.evaluate_outcomes(db)
    assert (loved.outcome, loved.outcome_score, loved.outcome_plays) == ("loved", 1.0, 18)
    assert loved.arrived_at is not None
    assert (ignored.outcome, ignored.outcome_score) == ("ignored", 0.15)
    assert lost.outcome == "never_arrived" and lost.outcome_score is None

    post = S.lane_posteriors(db, USER)
    assert post["kindred"]["mean"] > S.LANE_PRIORS["kindred"][0] / sum(S.LANE_PRIORS["kindred"])
    assert post["gap"]["mean"] < S.LANE_PRIORS["gap"][0] / sum(S.LANE_PRIORS["gap"])
    credit = S.seed_credit(db, USER)
    assert credit["alpha"] > 1.0 > credit["bravo"]


def test_lane_quotas_floor_and_availability():
    rng = random.Random(1)
    post = {"kindred": {"a": 1, "b": 50}, "gap": {"a": 50, "b": 1}, "fresh": {"a": 50, "b": 1}}
    q = E.lane_quotas(20, post, {"kindred": 100, "gap": 100, "fresh": 3}, rng)
    assert sum(q.values()) == 20
    assert q["kindred"] >= 7          # 35 % floor
    assert q["fresh"] == 3            # can't exceed what exists
    assert E.lane_quotas(5, post, {"kindred": 0, "gap": 0, "fresh": 0}, rng) == {}


def test_recommend_end_to_end_and_household_dedup(db):
    _seed_world(db)
    _cache(db, "discography:alpha", {"albums": [
        {"name": "Alpha Record", "playcount": 5_000_000},
        {"name": "Alpha Breakthrough", "playcount": 4_000_000},
    ]})
    db.commit()
    seen: set = set()
    recs = E.recommend(db, USER, 10, rng=random.Random(3), global_seen=seen)
    lanes = {r.lane for r in recs}
    assert {"kindred", "gap"} <= lanes
    assert all(r.why and 1 <= r.popularity_score <= 99 for r in recs)
    assert all("match" in r.evidence for r in recs)
    # A second household member must not get the same albums in the same run
    again = E.recommend(db, USER, 10, rng=random.Random(4), global_seen=seen)
    assert not ({(r.artist_name, r.album_name) for r in recs} &
                {(r.artist_name, r.album_name) for r in again})


def test_report_shape(db):
    _seed_world(db)
    _sent(db, "Newbie", "First Album")
    db.commit()
    rep = E.report(db, USER)
    assert set(rep["lanes"]) == {"kindred", "gap", "fresh"}
    assert rep["map"]["artists_known"] > 0
    assert rep["recent"][0]["artist_name"] == "Newbie"


# ── Frontier ─────────────────────────────────────────────────────────────────

def test_frontier_expands_best_unexplored_and_caches_catalogues(db):
    _seed_world(db)
    _rel(db, "Alpha", "Mystery", 0.9)
    _rel(db, "Bravo", "Mystery", 0.9)
    _rel(db, "Charlie", "Mystery", 0.9)
    db.commit()
    G.invalidate()
    lastfm_calls, deezer_calls = [], []

    def lastfm(method, params):
        lastfm_calls.append((method, params["artist"]))
        if method == "artist.getInfo":
            return {"artist": {"name": params["artist"], "stats": {"listeners": "90000"},
                               "tags": {"tag": [{"name": "indie rock"}]}}}
        if method == "artist.getTopAlbums":
            return {"topalbums": {"album": [{"name": f"{params['artist']} LP", "playcount": "5000"}]}}
        if method == "artist.getSimilar":
            return {"similarartists": {"artist": [{"name": "Deep Cut", "match": "0.8"}]}}
        return None

    def deezer(path, params):
        deezer_calls.append(path)
        if path == "/search/artist":
            return {"data": [{"id": 99, "name": params["q"]}]}
        if path.endswith("/albums"):
            return {"data": [{"title": "Fresh One", "release_date": "2026-12-01",
                              "record_type": "album"}]}
        return {"data": []}

    res = F.explore(db, [USER], lastfm=lastfm, deezer=deezer, sleep=lambda s: None,
                    budget_expand=1, budget_fresh=2, use_default_fetchers=False)
    assert res["expanded"] == 1 and res["catalogues"] == 2
    expanded = {a for (_, a) in lastfm_calls}
    assert expanded == {"Mystery"}                    # the highest-affinity unexplored node
    assert db.query(ArtistRelation).filter_by(artist_a="Mystery", artist_b="Deep Cut").first()
    assert db.query(PopularityCache).filter_by(cache_key="discography:mystery").first()
    assert db.query(PopularityCache).filter_by(cache_key="frontier:mystery").first()
    assert db.query(PopularityCache).filter(
        PopularityCache.cache_key.like("deezer:albums:%")).count() == 2

    # Expanded nodes aren't re-crawled; the new node is now reachable.
    lastfm_calls.clear()
    F.explore(db, [USER], lastfm=lastfm, deezer=deezer, sleep=lambda s: None,
              budget_expand=1, budget_fresh=0, use_default_fetchers=False)
    assert "Mystery" not in {a for (_, a) in lastfm_calls}
    ctx = E.build_context(db, USER)
    assert any(r.artist_name == "Mystery" for r in E.kindred_candidates(ctx))


# ── Populate integration ─────────────────────────────────────────────────────

def test_populate_keeps_history_and_records_lanes(db, monkeypatch):
    from routers import discovery as D
    _seed_world(db)
    old = _sent(db, "Old Pick", "Old Album")
    db.add(DiscoveryQueueItem(user_id=USER, artist_name="Stale", album_name="Pending",
                              status="pending"))
    db.commit()
    added = asyncio.run(D._populate_queue_for_user(USER, db, limit=3))
    assert added >= 1
    assert db.query(DiscoveryQueueItem).filter_by(id=old.id).first() is not None
    assert db.query(DiscoveryQueueItem).filter_by(artist_name="Stale").first() is None
    new = db.query(DiscoveryQueueItem).filter_by(user_id=USER, status="pending").all()
    assert new and all(i.lane in ("kindred", "gap", "fresh", "legacy") for i in new)
    assert any(json.loads(i.evidence or "{}").get("seeds") for i in new)
