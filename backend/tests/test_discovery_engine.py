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
    """
    Minimal Lidarr that behaves like the real one where it matters: a newly
    added artist's albums appear after a scan, and the post-scan step applies
    addOptions — albumsToMonitor overrides `monitor`, everything else is
    unmonitored (this is what clobbered the old "PUT monitored" approach).
    """

    def __init__(self, existing=False, artist_monitored=True, search_status=201, scan_polls=1,
                 catalogue=None):
        self.calls = []
        self.existing = existing
        self.artist_monitored = artist_monitored
        self.search_status = search_status
        self.scan_polls = scan_polls            # album GETs before the scan "completes"
        self.catalogue = catalogue if catalogue is not None else [
            {"title": "Debut", "albumType": "Album", "foreignAlbumId": "fa-11"},
            {"title": "Second", "albumType": "Album", "foreignAlbumId": "fa-12"},
        ]
        self.albums = ([{**a, "id": 11 + i, "monitored": False} for i, a in enumerate(self.catalogue)]
                       if existing else [])
        self.add_options = None
        self.polls = 0

    def handler(self, request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content) if request.content else None
        self.calls.append((request.method, request.url.path, body))
        p, m, q = request.url.path, request.method, dict(request.url.params)
        artist = {"foreignArtistId": "mb-1", "artistName": "Newbie"}
        if p == "/api/v1/artist/lookup":
            return httpx.Response(200, json=[{"foreignArtistId": "mb-x", "artistName": "Newbie Tribute"},
                                             artist])
        if p == "/api/v1/artist" and m == "GET":
            mine = [{**artist, "id": 7, "monitored": self.artist_monitored,
                     "qualityProfileId": 9, "metadataProfileId": 2}] if self.existing else []
            others = [{"foreignArtistId": f"o{i}", "artistName": f"O{i}", "id": 100 + i,
                       "qualityProfileId": 9, "metadataProfileId": 2} for i in range(3)]
            return httpx.Response(200, json=mine + others)
        if p == "/api/v1/album/lookup":
            return httpx.Response(200, json=[{**a, "artist": artist} for a in self.catalogue] +
                                  [{"title": "Debut", "foreignAlbumId": "fake", "artist":
                                    {"foreignArtistId": "mb-x"}}])
        if p == "/api/v1/artist" and m == "POST":
            self.add_options = body["addOptions"]
            self.added = body
            return httpx.Response(201, json={"id": 7})
        if p.startswith("/api/v1/artist/") and m == "PUT":
            self.artist_put = body
            return httpx.Response(202, json=body)
        if p == "/api/v1/rootfolder":
            return httpx.Response(200, json=[{"path": "/music", "defaultQualityProfileId": 3,
                                              "defaultMetadataProfileId": 2}])
        if p == "/api/v1/qualityprofile":
            return httpx.Response(200, json=[{"id": 1, "name": "Lossless only"}, {"id": 3, "name": "Any"},
                                             {"id": 9, "name": "Standard"}])
        if p == "/api/v1/metadataprofile":
            return httpx.Response(200, json=[{"id": 1}, {"id": 2}])
        if p == "/api/v1/album" and m == "GET":
            if self.add_options is not None:
                self.polls += 1
                if self.polls == 1:          # scan in progress: albums listed, unmonitored
                    self.albums = [{**a, "id": 11 + i, "monitored": False}
                                   for i, a in enumerate(self.catalogue)]
                if self.polls > self.scan_polls:   # post-scan addOptions step
                    want = self.add_options.get("albumsToMonitor") or []
                    for a in self.albums:
                        a["monitored"] = a["foreignAlbumId"] in want
            return httpx.Response(200, json=self.albums)
        if p == "/api/v1/album/monitor":
            for a in self.albums:
                if a["id"] in body["albumIds"]:
                    a["monitored"] = body["monitored"]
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


def test_send_new_artist_wants_exactly_one_album_atomically():
    fake = FakeLidarr(scan_polls=2)
    r = _send(fake, "Second")
    assert r["ok"] is True and r["album_name"] == "Second"
    opts = fake.added["addOptions"]
    assert opts["albumsToMonitor"] == ["fa-12"]           # this artist's album, not the tribute's
    assert opts["monitor"] == "none" and opts["searchForMissingAlbums"] is True
    assert fake.added["monitorNewItems"] == "none"
    assert fake.added["foreignArtistId"] == "mb-1"        # exact-name artist, not lookup[0]
    # After Lidarr's post-scan step, exactly the requested album is wanted...
    assert [a["title"] for a in fake.albums if a["monitored"]] == ["Second"]
    # ...and we explicitly searched it.
    assert fake.commands() == ["AlbumSearch"]


def test_send_new_artist_uses_root_folder_default_profile():
    fake = FakeLidarr()
    _send(fake, "Debut")
    assert fake.added["qualityProfileId"] == 3            # root default, not profiles[0]
    assert fake.added["metadataProfileId"] == 2


def test_send_new_artist_unknown_album_adds_nothing():
    fake = FakeLidarr()
    r = _send(fake, "Not A Real Album")
    assert r["ok"] is False and "nothing was added" in r["message"]
    assert not any(m == "POST" and p == "/api/v1/artist" for (m, p, _) in fake.calls)
    assert fake.commands() == []


def test_send_existing_artist_monitors_and_searches():
    fake = FakeLidarr(existing=True)
    r = _send(fake, "Debut")
    assert r["ok"] is True
    assert [a["title"] for a in fake.albums if a["monitored"]] == ["Debut"]
    assert fake.commands() == ["AlbumSearch"]


def test_send_existing_unmonitored_artist_gets_monitored_without_new_releases():
    fake = FakeLidarr(existing=True, artist_monitored=False)
    _send(fake, "Debut")
    assert fake.artist_put["monitored"] is True and fake.artist_put["monitorNewItems"] == "none"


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


def test_choose_profiles_order():
    qps = [{"id": 1, "name": "A"}, {"id": 2, "name": "B"}]
    mps = [{"id": 5}, {"id": 6}]
    arts = [{"qualityProfileId": 2, "metadataProfileId": 6}] * 3
    assert L.choose_profiles({}, qps, mps, arts) == (2, 6)                       # most used
    assert L.choose_profiles({"defaultQualityProfileId": 1, "defaultMetadataProfileId": 5},
                             qps, mps, arts) == (1, 5)                             # root default
    assert L.choose_profiles({}, qps + [{"id": 9, "name": "JellyDJ"}], mps, arts)[0] == 9
    assert L.choose_profiles({"defaultQualityProfileId": 77}, qps, mps, []) == (1, 5)  # stale default


@pytest.mark.parametrize("queue,history,album,state", [
    ([], [], {"monitored": True, "statistics": {"trackFileCount": 10, "totalTrackCount": 10}}, "downloaded"),
    ([{"title": "X", "trackedDownloadState": "importPending", "trackedDownloadStatus": "warning",
       "statusMessages": [{"messages": ["Unable to determine quality"]}]}], [],
     {"monitored": True, "statistics": {}}, "import_blocked"),
    ([{"title": "X", "trackedDownloadState": "downloading", "size": 100, "sizeleft": 25}], [],
     {"monitored": True}, "downloading"),
    ([], [], {"monitored": False}, "not_monitored"),
    ([], [{"eventType": "downloadFailed"}], {"monitored": True}, "failed"),
    ([], [], {"monitored": True}, "wanted"),
])
def test_lidarr_status_verdicts(queue, history, album, state):
    st = L.summarise_status({"id": 1}, {"id": 2, **album}, queue, history)
    assert st["state"] == state
    if state == "import_blocked":
        assert "Unable to determine quality" in st["verdict"]
    if state == "downloading":
        assert st["queue"][0]["progress"] == 75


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


# ── Ownership: "do we already have it?" ──────────────────────────────────────

from services.discovery.ownership import OwnedIndex, album_key, albums_match, artist_key


@pytest.mark.parametrize("a,b", [
    ("Beyoncé", "Beyonce"),
    ("Florence + the Machine", "Florence and the Machine"),
    ("The Black Keys", "Black Keys"),
    ("Ke$ha", "Kesha"),
    ("Simon & Garfunkel", "Simon and Garfunkel"),
    ("Drake feat. Rihanna", "Drake"),
])
def test_artist_key_spellings(a, b):
    assert artist_key(a) == artist_key(b)


@pytest.mark.parametrize("a,b,same", [
    ("Midwest Princess", "The Rise and Fall of a Midwest Princess", True),
    ("Currents", "Currents (Deluxe Edition)", True),
    ("÷", "÷ (Deluxe)", True),
    ("Hozier - EP", "Hozier", True),
    ("Rumours", "Rumours - 2004 Remaster", True),
    ("Vol. 1", "Vol. 2", False),
    ("1989", "1984", False),
    ("Hits", "Greatest Hits Live", False),
    ("Lonerism", "Innerspeaker", False),
])
def test_album_matching(a, b, same):
    assert albums_match(album_key(a), album_key(b)) is same


def test_owned_index_artist_variants_and_tracks():
    idx = OwnedIndex()
    idx.add("Chappell Roan", "The Rise and Fall of a Midwest Princess", "Good Luck, Babe!")
    idx.add("Artist A; Artist B", "Joint Album")
    assert idx.has_artist("chappell roan")
    assert idx.owns_album("Chappell Roan", "Midwest Princess")
    assert not idx.owns_album("Chappell Roan", "Some Other Record")
    assert idx.owns_album("Artist B", "Joint Album")
    assert idx.track_share("Chappell Roan", ["Good Luck Babe", "Femininomenon"]) == (1, 2)


def test_kindred_never_pitches_an_artist_you_own_under_another_spelling(db):
    _seed_world(db)
    _track(db, "bey-1", "Beyonce", "Lemonade")        # library spelling
    _rel(db, "Alpha", "Beyoncé", 0.9)                   # Last.fm spelling
    _rel(db, "Bravo", "Beyoncé", 0.9)
    _cache(db, "discography:beyoncé", {"albums": [{"name": "Renaissance", "playcount": 9_000_000}]})
    db.commit()
    G.invalidate()
    ctx = E.build_context(db, USER)
    assert all(artist_key(r.artist_name) != "beyonce" for r in E.kindred_candidates(ctx))


def test_gap_lane_respects_partial_title_ownership(db):
    _seed_world(db)
    _track(db, "alpha-mp", "Alpha", "The Rise and Fall of a Midwest Princess")
    _cache(db, "discography:alpha", {"albums": [
        {"name": "Alpha Record", "playcount": 9_000_000},
        {"name": "Midwest Princess", "playcount": 8_000_000},
        {"name": "Alpha Newer", "playcount": 4_000_000},
    ]})
    db.commit()
    ctx = E.build_context(db, USER)
    gaps = {r.artist_name: r for r in E.gap_candidates(ctx)}
    assert gaps["Alpha"].album_name == "Alpha Newer"


def test_owned_status_teaches_artist_is_known(db):
    _seed_world(db)
    db.add(DiscoveryQueueItem(user_id=USER, artist_name="Convergent", album_name="Convergent Debut",
                              status="owned"))
    db.commit()
    ctx = E.build_context(db, USER)
    assert all(r.artist_name != "Convergent" for r in E.kindred_candidates(ctx))
    assert "convergent" not in ctx.seeds.neg            # "I have this" is not a dislike
    assert S.lane_posteriors(db, USER)["kindred"]["rejected"] == 0


def test_populate_skips_albums_already_in_library(db, monkeypatch):
    from routers import discovery as D
    _seed_world(db)
    _track(db, "own-1", "Newbie", "Big Album (Deluxe Edition)")
    fake = E.DiscoveryRec(artist_name="Newbie", album_name="Big Album", release_year=None,
                          popularity_score=90, image_url=None, why="x", source_artist="Alpha",
                          source_affinity=90, lane="gap", evidence={})
    fresh = E.DiscoveryRec(artist_name="Newbie", album_name="Other Album", release_year=None,
                           popularity_score=80, image_url=None, why="y", source_artist="Alpha",
                           source_affinity=90, lane="gap", evidence={})
    db.commit()
    monkeypatch.setattr(E, "recommend", lambda *a, **k: [fake, fresh])
    asyncio.run(D._populate_queue_for_user(USER, db, limit=2))
    names = {i.album_name for i in db.query(DiscoveryQueueItem).filter_by(status="pending")}
    assert "Big Album" not in names and "Other Album" in names


def test_lidarr_errors_carry_lidarrs_own_message():
    def handler(request):
        if request.url.path == "/api/v1/artist/lookup":
            return httpx.Response(200, json=[{"foreignArtistId": "mb-1", "artistName": "Newbie"}])
        if request.url.path == "/api/v1/artist" and request.method == "GET":
            return httpx.Response(200, json=[])
        if request.url.path == "/api/v1/album/lookup":
            return httpx.Response(200, json=[{"title": "Debut", "foreignAlbumId": "fa",
                                              "artist": {"foreignArtistId": "mb-1"}}])
        if request.url.path == "/api/v1/rootfolder":
            return httpx.Response(200, json=[{"path": "/music"}])
        if request.url.path in ("/api/v1/qualityprofile", "/api/v1/metadataprofile"):
            return httpx.Response(200, json=[{"id": 1, "name": "Any"}])
        if request.url.path == "/api/v1/artist" and request.method == "POST":
            return httpx.Response(400, json=[{"propertyName": "Path",
                                              "errorMessage": "Path is already configured for another artist"}])
        return httpx.Response(404)
    from routers.discovery import _send_to_lidarr
    with pytest.raises(L.LidarrError, match="already configured for another artist"):
        asyncio.run(_send_to_lidarr("Newbie", "Debut", "http://l", "k",
                                    transport=httpx.MockTransport(handler), sleep=_nosleep))


def test_existing_artist_missing_album_names_closest_titles():
    fake = FakeLidarr(existing=True)
    r = _send(fake, "Debut Live")
    assert r["ok"] is False and "Closest it has: Debut" in r["message"]


@pytest.mark.parametrize("title,bad", [
    ("All the Best", True), ("The Best", True), ("Number Ones", True), ("Fool's Gold", False),
    ("The Platinum Collection", True), ("Private Dancer", False), ("Gold Dust Woman", False),
    ("Best Day of My Life", False), ("Rumours", False),
])
def test_compilation_titles(title, bad):
    from services.discovery.albums import is_bad_album
    assert is_bad_album(title) is bad


def test_non_album_keys_keeps_titles_deezer_also_lists_as_album():
    from services.discovery.albums import non_album_keys, _in_keys
    dz = [{"title": "The Subway", "record_type": "single"},
          {"title": "Simply the Best", "record_type": "compile"},
          {"title": "Private Dancer", "record_type": "album"},
          {"title": "Private Dancer", "record_type": "single"},          # title-track single
          {"title": "Private Dancer (30th Anniversary Edition)", "record_type": "compile"}]
    keys = non_album_keys(dz)
    assert _in_keys("The Subway", keys) == "single"
    assert _in_keys("Simply The Best", keys) == "compile"
    assert _in_keys("Private Dancer", keys) is None
    assert _in_keys("Never Heard Of It", keys) is None


def test_ranked_albums_drops_deezer_singles(db):
    from services.discovery.albums import Catalog
    db.add(PopularityCache(cache_key="discography:chappell roan", payload=json.dumps({"albums": [
        {"name": "The Subway", "playcount": 900}, {"name": "The Rise and Fall of a Midwest Princess",
                                                     "playcount": 800}]}),
        expires_at=datetime.utcnow() + timedelta(days=3)))
    db.add(PopularityCache(cache_key="deezer:albums:chappell roan", payload=json.dumps({"albums": [
        {"title": "The Subway", "record_type": "single"},
        {"title": "The Rise and Fall of a Midwest Princess", "record_type": "album"}]}),
        expires_at=datetime.utcnow() + timedelta(days=3)))
    db.commit()
    titles = [p.title for p in Catalog(db).ranked_albums("Chappell Roan")]
    assert titles == ["The Rise and Fall of a Midwest Princess"]


def test_non_album_kind_fetches_missing_catalogue(db):
    from services.discovery.frontier import non_album_kind
    calls = []
    def deezer(path, params):
        calls.append(path)
        if path == "/search/artist":
            return {"data": [{"id": 5, "name": "Chappell Roan"}]}
        return {"data": [{"title": "The Subway", "record_type": "single"}]}
    assert non_album_kind(db, "Chappell Roan", "The Subway", deezer, sleep=lambda s: None) == "single"
    assert non_album_kind(db, "Chappell Roan", "The Subway", deezer, sleep=lambda s: None) == "single"
    assert calls == ["/search/artist", "/artist/5/albums"]           # cached after the first


def test_populate_skips_singles(db, monkeypatch):
    from routers import discovery as D
    _seed_world(db)
    single = E.DiscoveryRec(artist_name="Newbie", album_name="Hit Single", release_year=None,
                            popularity_score=95, image_url=None, why="x", source_artist="Alpha",
                            source_affinity=90, lane="gap", evidence={})
    album = E.DiscoveryRec(artist_name="Newbie", album_name="Real Album", release_year=None,
                           popularity_score=80, image_url=None, why="y", source_artist="Alpha",
                           source_affinity=90, lane="gap", evidence={})
    monkeypatch.setattr(E, "recommend", lambda *a, **k: [single, album])
    monkeypatch.setattr(D, "_release_kind", lambda a, t: "single" if t == "Hit Single" else None)
    asyncio.run(D._populate_queue_for_user(USER, db, limit=2))
    names = {i.album_name for i in db.query(DiscoveryQueueItem).filter_by(status="pending")}
    assert "Hit Single" not in names and "Real Album" in names


def test_timeout_error_is_never_blank():
    from routers.discovery import _describe_error
    assert str(httpx.ReadTimeout("")) == ""
    assert "didn't answer in time" in _describe_error(httpx.ReadTimeout(""))
    assert _describe_error(ValueError()) == "ValueError"


@pytest.fixture(autouse=True)
def _no_deezer_in_populate(monkeypatch):
    """Populate's release-type check would call Deezer; keep tests offline."""
    from routers import discovery as D
    monkeypatch.setattr(D, "_release_kind", lambda a, t: None)


def test_existing_artist_hidden_release_type_is_explained():
    fake = FakeLidarr(existing=True)
    fake.catalogue.append({"title": "All the Best", "albumType": "Album",
                           "secondaryTypes": [{"id": 1, "name": "Compilation"}],
                           "foreignAlbumId": "fa-99"})
    r = _send(fake, "All the Best")
    assert r["ok"] is False and "Compilation" in r["message"] and "metadata profile" in r["message"]
    assert "AlbumSearch" not in fake.commands()


def test_populate_holds_no_write_lock_during_network_calls(db, monkeypatch):
    """
    Regression: the pending-queue wipe used to open a SQLite write transaction
    that stayed open through every Lidarr/Deezer call (minutes), so login and
    token refresh — both writes — timed out and users were logged out.
    """
    from routers import discovery as D
    _seed_world(db)
    db.add(DiscoveryQueueItem(user_id=USER, artist_name="Stale", album_name="Pending", status="pending"))
    db.commit()
    seen = []

    def _probe(artist, title):
        # Mid-run (this is where network calls happen): nothing written yet.
        seen.append((db.query(DiscoveryQueueItem).filter_by(artist_name="Stale").count(),
                     bool(db.new or db.dirty or db.deleted)))
        return None

    monkeypatch.setattr(D, "_release_kind", _probe)
    added = asyncio.run(D._populate_queue_for_user(USER, db, limit=3))
    assert seen and all(stale == 1 and not staged for stale, staged in seen)
    assert added >= 1
    assert db.query(DiscoveryQueueItem).filter_by(artist_name="Stale").count() == 0
    assert db.query(DiscoveryQueueItem).filter_by(user_id=USER, status="pending").count() == added


# ── Lidarr validation: release types, caching, parallel prefetch ─────────────

def _lookup_lidarr(albums, calls):
    def handler(request):
        calls.append(request.url.path)
        if request.url.path == "/api/v1/artist/lookup":
            return httpx.Response(200, json=[{"artistName": "Tina Turner", "foreignArtistId": "mb-tt"}])
        if request.url.path == "/api/v1/album/lookup":
            return httpx.Response(200, json=albums)
        return httpx.Response(404)
    return httpx.MockTransport(handler)


@pytest.fixture
def _fresh_lookup_cache():
    from services.library_dedup import clear_lookup_cache
    clear_lookup_cache()
    yield
    clear_lookup_cache()


@pytest.mark.parametrize("album,kind,bad", [
    ({"title": "Simply the Best", "albumType": "Album", "secondaryTypes": [{"id": 1, "name": "Compilation"}]},
     "Compilation", True),
    ({"title": "The Subway", "albumType": "Single", "secondaryTypes": []}, "Single", True),
    ({"title": "Tina Live", "albumType": "Album", "secondaryTypes": ["Live"]}, "Live", True),
    ({"title": "Private Dancer", "albumType": "Album", "secondaryTypes": []}, "Album", False),
    ({"title": "Chappell EP", "albumType": "EP", "secondaryTypes": []}, "EP", False),
])
def test_release_kind_reads_secondary_types(album, kind, bad):
    from services.library_dedup import release_kind
    assert release_kind(album) == (kind, bad)


def test_validation_flags_secondary_compilation_and_caches(_fresh_lookup_cache):
    from services.library_dedup import validate_album_in_lidarr
    calls = []
    albums = [{"title": "Simply the Best", "albumType": "Album", "releaseDate": "1991-10-21",
               "secondaryTypes": [{"name": "Compilation"}], "media": []},
              {"title": "Private Dancer", "albumType": "Album", "releaseDate": "1984-05-29",
               "secondaryTypes": [], "media": [{"tracks": [{"title": "What's Love Got to Do with It"}]}]}]
    t = _lookup_lidarr(albums, calls)
    v = asyncio.run(validate_album_in_lidarr("Tina Turner", "Simply the Best", "http://l", "k", transport=t))
    assert v["found"] and v["is_compilation"] and v["album_type"] == "Compilation"
    v = asyncio.run(validate_album_in_lidarr("Tina Turner", "Private Dancer", "http://l", "k", transport=t))
    assert v["found"] and not v["is_compilation"] and v["release_year"] == 1984
    assert v["track_names"] == ["What's Love Got to Do with It"]
    assert calls == ["/api/v1/artist/lookup", "/api/v1/album/lookup"]      # 2nd call fully cached


def test_validation_prefers_album_over_same_named_single(_fresh_lookup_cache):
    from services.library_dedup import validate_album_in_lidarr
    albums = [{"title": "Thriller", "albumType": "Single", "secondaryTypes": [], "media": []},
              {"title": "Thriller", "albumType": "Album", "releaseDate": "1982-11-30",
               "secondaryTypes": [], "media": []}]
    v = asyncio.run(validate_album_in_lidarr("Tina Turner", "Thriller", "http://l", "k",
                                             transport=_lookup_lidarr(albums, [])))
    assert v["found"] and not v["is_compilation"] and v["album_type"] == "Album"


def test_populate_uses_lidarr_types_and_records_them(db, monkeypatch):
    from routers import discovery as D
    import services.library_dedup as LD
    _seed_world(db)
    comp = E.DiscoveryRec(artist_name="Newbie", album_name="Hits Box", release_year=None,
                          popularity_score=95, image_url=None, why="x", source_artist="Alpha",
                          source_affinity=90, lane="gap", evidence={})
    real = E.DiscoveryRec(artist_name="Newbie", album_name="Real Album", release_year=None,
                          popularity_score=80, image_url=None, why="y", source_artist="Alpha",
                          source_affinity=90, lane="gap", evidence={})
    monkeypatch.setattr(E, "recommend", lambda *a, **k: [comp, real])
    from crypto import encrypt
    from models import ConnectionSettings
    db.add(ConnectionSettings(service="lidarr", base_url="http://l", api_key_encrypted=encrypt("k")))
    db.commit()

    async def fake_validate(artist, album, base, key, transport=None):
        bad = album == "Hits Box"
        return {"found": True, "lidarr_artist_name": artist, "lidarr_album_name": album,
                "album_type": "Compilation" if bad else "Album", "is_compilation": bad,
                "release_year": 2001, "foreign_artist_id": "x", "track_count": 0, "track_names": []}
    monkeypatch.setattr(LD, "validate_album_in_lidarr", fake_validate)
    deezer_calls = []
    monkeypatch.setattr(D, "_release_kind", lambda a, t: deezer_calls.append(t))

    class _NoLidarr:
        def __init__(self, *a, **k): pass
        async def __aenter__(self): return self
        async def __aexit__(self, *a): return False
        async def get(self, *a, **k): return httpx.Response(200, json=[])
    monkeypatch.setattr(D.httpx, "AsyncClient", _NoLidarr)

    asyncio.run(D._populate_queue_for_user(USER, db, limit=2))
    items = db.query(DiscoveryQueueItem).filter_by(status="pending").all()
    assert [i.album_name for i in items] == ["Real Album"]
    assert json.loads(items[0].evidence)["release_type"] == "Album" and items[0].release_year == 2001
    assert deezer_calls == []          # Lidarr knew both → no Deezer fallback
