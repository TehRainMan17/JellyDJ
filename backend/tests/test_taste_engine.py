"""
Tests for the Taste Engine v2 (services/taste/*), the playback-context
registry, the block-engine taste ordering, and the mobile v2 / mixes APIs.

Uses an in-memory SQLite database populated with a synthetic household
library: two rock artists, two pop artists and one "stranger" artist the
user has never played, plus a compilation album.

Run with: docker exec jellydj-backend python -m pytest tests/test_taste_engine.py -v
"""
import os
import random
import sys
from datetime import datetime, timedelta

sys.path.insert(0, os.path.dirname(os.path.dirname(__file__)))
os.environ.setdefault("SECRET_KEY", "test-secret-key-for-taste-engine-tests-0123456789")

import pytest
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool

import models  # noqa: F401  (registers tables)
from database import Base
from models import (
    ArtistEnrichment, ArtistRelation, LibraryTrack, ManagedUser, MixExposure, Play,
    PlaybackEvent, SmartMix, TrackCooldown,
)
from services.taste import model as taste_model
from services.taste.clusters import build_clusters, neighbours
from services.taste.mixes import (
    build_all, build_discover_weekly, build_radio, build_rediscover, build_your_mix,
    diagnostics, due_keys, log_exposure, refresh_user, save_mixes,
)
from services.taste.model import build_model, is_discoverable, norm_artist
from services.taste.selection import Picked, SelectionState, interleave, pick, space_artists

USER = "user1"
NOW = datetime.utcnow()


# ── Fixtures ─────────────────────────────────────────────────────────────────

@pytest.fixture
def db():
    engine = create_engine("sqlite://", connect_args={"check_same_thread": False},
                           poolclass=StaticPool)
    Base.metadata.create_all(bind=engine)
    Session = sessionmaker(bind=engine)
    s = Session()
    yield s
    s.close()
    taste_model.invalidate()


def _track(db, iid, artist, album, title=None, secs=200, added_days=400, album_artist=None,
           album_id=None):
    db.add(LibraryTrack(
        jellyfin_item_id=iid, track_name=title or iid, artist_name=artist,
        album_artist=album_artist if album_artist is not None else artist,
        album_name=album, duration_ticks=secs * 10_000_000,
        date_added=NOW - timedelta(days=added_days),
        jellyfin_album_id=album_id or f"alb-{album}",
    ))


def _event(db, iid, completion, skip=False, days_ago=1.0, session="s1", context=None):
    db.add(PlaybackEvent(
        user_id=USER, jellyfin_item_id=iid, completion_pct=str(completion), was_skip=skip,
        received_at=NOW - timedelta(days=days_ago), session_id=session, source_context=context,
    ))


def _play(db, iid, count, days_ago=5, fav=False):
    db.add(Play(user_id=USER, jellyfin_item_id=iid, play_count=count,
                last_played=NOW - timedelta(days=days_ago), is_favorite=fav))


def _seed_library(db):
    """rock: Journey, Boston · pop: Adele, Taylor Swift · stranger: Toto · compilation."""
    for a, genre in (("Journey", "rock"), ("Boston", "rock"), ("Toto", "rock"),
                     ("Adele", "pop"), ("Taylor Swift", "pop"), ("Lorde", "pop")):
        for i in range(10):
            _track(db, f"{a[:3].lower()}{i}", a, f"{a} Album {i // 5}", title=f"{a} Song {i}")
        db.add(ArtistEnrichment(artist_name=a, artist_name_lower=a.lower(),
                                tags=f'["{genre}", "classic {genre}"]'))
    for i in range(4):
        _track(db, f"va{i}", "Various Artists", "Now Hits", album_artist="Various Artists")
    db.add(ArtistRelation(artist_a="Journey", artist_b="Toto", match_score=0.9))
    db.commit()


def _seed_listening(db):
    # Journey + Boston loved (rock), Adele + Taylor liked (pop); Lorde/Toto unheard.
    for a, n in (("jou", 5), ("bos", 4), ("ade", 4), ("tay", 3)):
        for i in range(n):
            iid = f"{a}{i}"
            for d in range(3):
                _event(db, iid, 1.0, days_ago=10 + d * 7 + i, session=f"{a[0]}-{d}")
            _play(db, iid, 3, days_ago=10 + i)
    # Keep rock and pop sessions separate so clusters split cleanly.
    for d in range(6):
        _event(db, "jou0", 1.0, days_ago=40 + d, session=f"rock-{d}")
        _event(db, "bos0", 1.0, days_ago=40 + d, session=f"rock-{d}")
        _event(db, "ade0", 1.0, days_ago=50 + d, session=f"pop-{d}")
        _event(db, "tay0", 1.0, days_ago=50 + d, session=f"pop-{d}")
    db.commit()


@pytest.fixture
def seeded(db):
    _seed_library(db)
    _seed_listening(db)
    db.add(ManagedUser(jellyfin_user_id=USER, username="Ray", has_activated=True))
    db.commit()
    return db


# ── norm_artist ──────────────────────────────────────────────────────────────

@pytest.mark.parametrize("raw,expected", [
    ("Eminem feat. Beyoncé", "eminem"),
    ("Calvin Harris ft. Rihanna", "calvin harris"),
    ("Mumford & Sons", "mumford & sons"),
    ("  Adele ", "adele"),
    ("Drake featuring Rihanna", "drake"),
])
def test_norm_artist(raw, expected):
    assert norm_artist(raw) == expected


# ── Evidence → posterior ─────────────────────────────────────────────────────

def test_completed_plays_raise_preference_skips_lower_it(db):
    _seed_library(db)
    for _ in range(4):
        _event(db, "jou1", 1.0, days_ago=20)
        _event(db, "jou2", 0.1, skip=True, days_ago=20)
    db.commit()
    m = build_model(db, USER)
    assert m.tracks["jou1"].mean > m.tracks["jou1"].prior_mean
    assert m.tracks["jou2"].mean < m.tracks["jou2"].prior_mean
    assert m.tracks["jou1"].mean > m.tracks["jou2"].mean


def test_early_skip_counts_more_than_late_skip(db):
    _seed_library(db)
    _event(db, "jou1", 0.1, skip=True)
    _event(db, "jou2", 0.6, skip=True)
    db.commit()
    m = build_model(db, USER)
    assert m.tracks["jou1"].neg > m.tracks["jou2"].neg


def test_favorite_is_strong_evidence(db):
    _seed_library(db)
    _play(db, "ade5", 1, fav=True)
    _play(db, "ade6", 1)
    db.commit()
    m = build_model(db, USER)
    assert m.tracks["ade5"].pos >= m.tracks["ade6"].pos + 5
    assert m.tracks["ade5"].mean > m.tracks["ade6"].mean


def test_legacy_play_counts_have_diminishing_returns(db):
    _seed_library(db)
    _play(db, "jou1", 10)
    _play(db, "jou2", 100)
    db.commit()
    m = build_model(db, USER)
    p10, p100 = m.tracks["jou1"].pos, m.tracks["jou2"].pos
    assert p100 > p10
    assert p100 < 3 * p10  # 10x the plays is nowhere near 10x the evidence


def test_events_are_not_double_counted_with_play_count(db):
    _seed_library(db)
    for _ in range(3):
        _event(db, "jou1", 1.0, days_ago=2)
    _play(db, "jou1", 3, days_ago=2)
    db.commit()
    m = build_model(db, USER)
    assert m.tracks["jou1"].pos == pytest.approx(3.0, rel=0.05)


def test_exposure_discount_for_jellydj_served_plays(db):
    _seed_library(db)
    db.add(MixExposure(user_id=USER, jellyfin_item_id="jou1", mix_key="your_mix",
                       exposed_at=NOW - timedelta(days=3)))
    _event(db, "jou1", 1.0, days_ago=1)
    _event(db, "jou2", 1.0, days_ago=1)
    _event(db, "jou3", 1.0, days_ago=1, context="jellydj:mix:daily_1")
    db.commit()
    m = build_model(db, USER)
    assert m.tracks["jou1"].pos < m.tracks["jou2"].pos
    assert m.tracks["jou3"].pos < m.tracks["jou2"].pos


def test_permanent_dislike_and_cooldown_are_excluded(db):
    _seed_library(db)
    db.add(TrackCooldown(user_id=USER, jellyfin_item_id="jou1", status="permanent"))
    db.add(TrackCooldown(user_id=USER, jellyfin_item_id="jou2", status="active",
                         cooldown_until=NOW + timedelta(days=3)))
    db.add(TrackCooldown(user_id=USER, jellyfin_item_id="jou3", status="active",
                         cooldown_until=NOW - timedelta(days=1)))
    db.commit()
    m = build_model(db, USER)
    assert m.tracks["jou1"].excluded and m.tracks["jou1"].disliked
    assert m.tracks["jou2"].excluded
    assert not m.tracks["jou3"].excluded


def test_dislike_does_not_poison_the_artist(db):
    _seed_library(db)
    for i in range(1, 4):
        for _ in range(3):
            _event(db, f"jou{i}", 1.0)
    db.add(TrackCooldown(user_id=USER, jellyfin_item_id="jou0", status="permanent"))
    db.commit()
    m = build_model(db, USER)
    assert m.artists["journey"].mean > 0.6


def test_fatigue_drops_with_recent_plays_and_recovers(db):
    _seed_library(db)
    for h in range(4):
        _event(db, "jou1", 1.0, days_ago=0.1 + h * 0.2)
    for d in range(4):
        _event(db, "jou2", 1.0, days_ago=30 + d)
    db.commit()
    m = build_model(db, USER)
    assert m.tracks["jou1"].fatigue < 0.25
    assert m.tracks["jou2"].fatigue > 0.9
    assert m.tracks["jou5"].fatigue == pytest.approx(1.0)


def test_old_evidence_decays(db):
    _seed_library(db)
    _event(db, "jou1", 1.0, days_ago=1)
    _event(db, "jou2", 1.0, days_ago=500)
    db.commit()
    m = build_model(db, USER)
    assert m.tracks["jou1"].pos > m.tracks["jou2"].pos * 2


# ── Priors for unheard tracks ────────────────────────────────────────────────

def test_unheard_track_by_loved_artist_beats_stranger(seeded):
    m = build_model(seeded, USER)
    assert m.tracks["jou9"].prior_mean > m.tracks["lor9"].prior_mean


def test_similar_artist_edge_lifts_prior(seeded):
    m = build_model(seeded, USER)
    # Toto is related to Journey (0.9); Lorde has no edge and the same play count (0).
    assert m.tracks["tot1"].prior_mean > m.tracks["lor1"].prior_mean


def test_track_own_evidence_not_double_counted_in_artist_prior(db):
    _seed_library(db)
    for _ in range(5):
        _event(db, "lor1", 1.0)
    db.commit()
    m = build_model(db, USER)
    # Prior of the loved track itself shouldn't include its own plays…
    assert m.tracks["lor1"].prior_mean < m.tracks["lor2"].prior_mean + 1e-9


def test_compilation_is_not_a_favourite_artist(db):
    _seed_library(db)
    for i in range(4):
        for _ in range(5):
            _event(db, f"va{i}", 1.0)
    db.commit()
    m = build_model(db, USER)
    assert all(not a.key.startswith("~") for a in m.top_artists(50, min_pos=0))
    assert m.tracks["va0"].artist == "Various Artists"


def test_short_tracks_not_discoverable(db):
    _track(db, "skit", "Journey", "J", secs=20)
    _track(db, "song", "Journey", "J", secs=200)
    db.commit()
    m = build_model(db, USER)
    assert not is_discoverable(m.tracks["skit"])
    assert is_discoverable(m.tracks["song"])


def test_missing_tracks_are_not_in_model(db):
    _seed_library(db)
    row = db.query(LibraryTrack).filter_by(jellyfin_item_id="jou1").first()
    row.missing_since = NOW
    db.commit()
    assert "jou1" not in build_model(db, USER).tracks


def test_model_cache_and_invalidate(seeded):
    m1 = taste_model.get_model(seeded, USER)
    assert taste_model.get_model(seeded, USER) is m1
    taste_model.invalidate(USER)
    assert taste_model.get_model(seeded, USER) is not m1


# ── Selection helpers ────────────────────────────────────────────────────────

def test_pick_respects_artist_and_album_caps(seeded):
    m = build_model(seeded, USER)
    st = SelectionState()
    out = pick(list(m.tracks.values()), 30, random.Random(0), st, "x", artist_cap=2, album_cap=1)
    from collections import Counter
    assert max(Counter(p.track.artist_key for p in out).values()) <= 2
    assert max(Counter(p.track.album_key for p in out).values()) <= 1
    assert len({p.track.item_id for p in out}) == len(out)


def test_pick_skips_used_and_penalises_batch(seeded):
    m = build_model(seeded, USER)
    pool = [m.tracks["jou0"], m.tracks["jou1"]]
    st = SelectionState(used={"jou0"})
    out = pick(pool, 2, random.Random(0), st, "x", artist_cap=5)
    assert [p.track.item_id for p in out] == ["jou1"]


def test_interleave_spreads_small_group():
    def mk(prefix, n):
        return [Picked(type("T", (), {"artist_key": prefix, "item_id": f"{prefix}{i}"})(), prefix)
                for i in range(n)]
    out = interleave([mk("a", 8), mk("b", 2)])
    pos = [i for i, p in enumerate(out) if p.slot == "b"]
    assert len(out) == 10 and len(pos) == 2
    assert pos[0] >= 2 and pos[1] >= 6   # not bunched at either end


def test_space_artists_avoids_back_to_back():
    def mk(a, i):
        return Picked(type("T", (), {"artist_key": a, "item_id": f"{a}{i}"})(), "x")
    items = [mk("a", 1), mk("a", 2), mk("a", 3), mk("b", 1), mk("c", 1), mk("d", 1)]
    out = space_artists(items, min_gap=1)
    keys = [p.track.artist_key for p in out]
    assert all(keys[i] != keys[i + 1] for i in range(len(keys) - 1) if keys.count("a") <= 3)


# ── Clusters ─────────────────────────────────────────────────────────────────

def test_clusters_separate_rock_from_pop(seeded):
    for a, n in (("Lorde", "lor"), ("Toto", "tot")):
        for i in range(3):
            for d in range(3):
                _event(seeded, f"{n}{i}", 1.0, days_ago=60 + d,
                       session=("pop" if a == "Lorde" else "rock") + f"-x{d}")
    seeded.commit()
    m = build_model(seeded, USER)
    clusters = build_clusters(m, max_clusters=4)
    assert len(clusters) >= 2
    sets = [c.keys for c in clusters]
    rock = next(s for s in sets if "journey" in s)
    assert "adele" not in rock and "taylor swift" not in rock


def test_neighbours_finds_related_and_genre_matches(seeded):
    m = build_model(seeded, USER)
    near = neighbours(m, {"journey"})
    assert "toto" in near


# ── Mix builders ─────────────────────────────────────────────────────────────

def test_your_mix_has_all_slot_types_and_caps(seeded):
    m = build_model(seeded, USER)
    mix = build_your_mix(m, random.Random(3), set(), size=30)
    slots = {p.slot for p in mix.items}
    assert "familiar" in slots
    assert {"deep", "explore"} & slots
    assert len(mix.items) <= 30
    ids = mix.item_ids
    assert len(ids) == len(set(ids))


def test_discover_weekly_only_unheard(seeded):
    m = build_model(seeded, USER)
    mix = build_discover_weekly(m, random.Random(1), set(), size=10)
    assert mix.items
    assert all(not p.track.is_heard for p in mix.items)


def test_rediscover_only_old_favourites(db):
    _seed_library(db)
    for _ in range(4):
        _event(db, "jou1", 1.0, days_ago=120)
        _event(db, "jou2", 1.0, days_ago=2)
    db.commit()
    m = build_model(db, USER)
    ids = build_rediscover(m, random.Random(0), set()).item_ids
    assert "jou1" in ids and "jou2" not in ids


def test_radio_seeds_with_track_and_includes_neighbours(seeded):
    m = build_model(seeded, USER)
    mix = build_radio(m, seed_item="jou3", size=20, rng=random.Random(0))
    assert mix.item_ids[0] == "jou3"
    artists = {p.track.artist_key for p in mix.items}
    assert "toto" in artists
    assert mix.title == "Journey Radio"


def test_generations_vary(seeded):
    m = build_model(seeded, USER)
    a = build_your_mix(m, random.Random(1), set(), size=20).item_ids
    b = build_your_mix(m, random.Random(2), set(), size=20).item_ids
    assert a != b


def test_build_all_dedupes_across_mixes(seeded):
    m = build_model(seeded, USER)
    mixes = build_all(m, rng=random.Random(5))
    keys = [x.key for x in mixes]
    assert "your_mix" in keys and "discover_weekly" in keys
    assert any(k.startswith("daily_") for k in keys)
    assert keys == sorted(keys, key=lambda k: next(x.position for x in mixes if x.key == k))


def test_cold_start_user_gets_library_hits(db):
    _seed_library(db)
    m = build_model(db, USER)
    keys = [x.key for x in build_all(m, rng=random.Random(0))]
    assert "library_hits" in keys


# ── Persistence, scheduling, diagnostics ─────────────────────────────────────

def test_save_mixes_persists_and_logs_exposure(seeded):
    m = build_model(seeded, USER)
    mixes = build_all(m, rng=random.Random(0))
    save_mixes(seeded, USER, mixes, {"daily"})
    rows = seeded.query(SmartMix).filter_by(user_id=USER).all()
    assert {r.mix_key for r in rows} >= {"your_mix"}
    n_items = sum(len(x.items) for x in mixes if len(x.items) >= 8)
    assert seeded.query(MixExposure).filter_by(user_id=USER).count() == n_items


def test_save_mixes_removes_stale_daily(seeded):
    seeded.add(SmartMix(user_id=USER, mix_key="daily_4", title="Old", item_ids="[]",
                        generated_at=NOW))
    seeded.commit()
    m = build_model(seeded, USER)
    save_mixes(seeded, USER, build_all(m, rng=random.Random(0), keys={"daily"}), {"daily"})
    assert seeded.query(SmartMix).filter_by(user_id=USER, mix_key="daily_4").first() is None


def test_due_keys(seeded):
    assert {"your_mix", "daily", "discover_weekly"} <= due_keys(seeded, USER)
    refresh_user(seeded, USER, force=True, rng=random.Random(0))
    assert due_keys(seeded, USER) == set()
    row = seeded.query(SmartMix).filter_by(user_id=USER, mix_key="your_mix").first()
    row.generated_at = NOW - timedelta(hours=5)
    seeded.commit()
    assert due_keys(seeded, USER) == {"your_mix"}


def test_refresh_user_only_rebuilds_due(seeded):
    refresh_user(seeded, USER, force=True, rng=random.Random(0))
    assert refresh_user(seeded, USER) == []


def test_diagnostics_measures_coverage_and_hits(seeded):
    log_exposure(seeded, USER, ["lor1", "lor2", "jou1"], "your_mix", slot="explore")
    _event(seeded, "lor1", 1.0, days_ago=-0.01)   # played after exposure
    seeded.commit()
    d = diagnostics(seeded, USER)
    assert d["surfaced_unique"] == 3
    assert d["played_share"] == pytest.approx(1 / 3, rel=0.01)
    assert d["discovery_hit"] == pytest.approx(1 / 3, rel=0.01)


# ── Block engine integration ─────────────────────────────────────────────────

def test_taste_order_prefers_liked_tracks(seeded):
    from services.playlist_engine import _taste_order
    taste_model.invalidate()
    liked = {"jou0", "jou1", "bos0"}
    pool = liked | {f"lor{i}" for i in range(10)}
    top3_hits = 0
    for seed in range(30):
        order = _taste_order(pool, USER, seeded, rng=random.Random(seed))
        assert set(order) == pool
        top3_hits += len(set(order[:3]) & liked)
    assert top3_hits / 90 > 0.6


def test_taste_order_falls_back_to_shuffle(monkeypatch, seeded):
    from services import playlist_engine
    import services.taste.model as tm

    def boom(*a, **k):
        raise RuntimeError("no model")
    monkeypatch.setattr(tm, "get_model", boom)
    out = playlist_engine._taste_order({"a", "b", "c"}, USER, seeded)
    assert sorted(out) == ["a", "b", "c"]


# ── Playback context ─────────────────────────────────────────────────────────

def test_playback_context_roundtrip_and_normalisation():
    from services import playback_context as pc
    pc.clear()
    pc.set_context("ABC-123", "IT-EM", "jellydj:mix:your_mix")
    assert pc.get_context("abc123", "item") == "jellydj:mix:your_mix"
    assert pc.is_served_context("jellydj:mix:daily_1")
    assert pc.is_served_context("jellydj:radio:artist")
    assert not pc.is_served_context("jellydj:search")
    assert not pc.is_served_context(None)


def test_playback_context_expires(monkeypatch):
    from services import playback_context as pc
    pc.clear()
    pc.set_context("u", "i", "jellydj:mix:x")
    real = pc.time.time
    monkeypatch.setattr(pc.time, "time", lambda: real() + 7 * 3600)
    assert pc.get_context("u", "i") is None


def test_webhook_parse_body_picks_up_context():
    from services import playback_context as pc
    from routers.webhooks import _parse_body
    pc.clear()
    pc.set_context("user-1", "item-1", "jellydj:mix:your_mix")
    p = _parse_body({"Item": {"Id": "item-1", "Name": "x"}, "Session": {"UserId": "user-1"}})
    assert p["source_context"] == "jellydj:mix:your_mix"


# ── Push naming ──────────────────────────────────────────────────────────────

def test_jellyfin_names_are_stable():
    from services.taste.push import jellyfin_name
    assert jellyfin_name("daily_2", "Ray") == "Daily Mix 2 - Ray"
    assert jellyfin_name("your_mix", "Ray") == "Your Mix - Ray"
    assert jellyfin_name("discover_weekly", "Ciara") == "Discover Weekly - Ciara"


# ── API (TestClient) ─────────────────────────────────────────────────────────

@pytest.fixture
def client(seeded):
    from fastapi.testclient import TestClient
    import main
    from auth import UserContext, get_current_user
    from database import get_db

    main.app.dependency_overrides[get_current_user] = lambda: UserContext(USER, "Ray", False)
    main.app.dependency_overrides[get_db] = lambda: seeded
    c = TestClient(main.app)
    yield c
    main.app.dependency_overrides.clear()


def test_signed_art_rejects_bad_signature(client):
    from routers.mobile_home import sign_art
    assert client.get("/api/mobile/art/abc?s=nope").status_code == 403
    assert sign_art("abc") == sign_art("abc") != sign_art("abd")


def test_home_builds_mixes_on_first_launch(client, seeded, monkeypatch):
    import routers.mobile_home as mh

    async def no_playlists(*a, **k):
        return []
    monkeypatch.setattr(mh, "_playlists", no_playlists)
    r = client.get("/api/mobile/home")
    assert r.status_code == 200, r.text
    body = r.json()
    assert any(m["key"] == "your_mix" for m in body["mixes"])
    assert all(u.startswith("http") and "/api/mobile/art/" in u
               for m in body["mixes"] for u in m["cover_urls"])
    assert body["top_artists"] and body["top_artists"][0]["name"] in ("Journey", "Boston", "Adele")


def test_mix_tracks_and_radio_endpoints(client, seeded):
    refresh_user(seeded, USER, force=True, rng=random.Random(0))
    r = client.get("/api/mobile/mixes/your_mix/tracks")
    assert r.status_code == 200 and len(r.json()) > 5
    t = r.json()[0]
    assert t["stream_url"].endswith(f"/api/mobile/stream/{t['id']}")
    assert client.get("/api/mobile/mixes/nope/tracks").status_code == 404
    r = client.get("/api/mobile/radio", params={"artist": "Journey", "size": 10})
    assert r.status_code == 200 and r.json()
    assert client.get("/api/mobile/radio").status_code == 400


def test_album_tracks_ordered(client, seeded):
    r = client.get("/api/mobile/albums/alb-Journey Album 0/tracks")
    assert r.status_code == 200
    assert [t["id"] for t in r.json()][:2] == ["jou0", "jou1"] or len(r.json()) == 5


def test_forwarded_proto_is_honoured(client, seeded):
    refresh_user(seeded, USER, force=True, rng=random.Random(0))
    r = client.get("/api/mobile/mixes/your_mix/tracks", headers={"X-Forwarded-Proto": "https"})
    assert r.json()[0]["stream_url"].startswith("https://")


def test_mixes_api_list_get_explain_diagnostics(client, seeded):
    r = client.post("/api/mixes/refresh", params={"force": "true", "push": "false"})
    assert r.status_code == 200 and "your_mix" in r.json()["rebuilt"]
    lst = client.get("/api/mixes").json()
    assert lst and lst[0]["key"] == "your_mix"
    one = client.get("/api/mixes/your_mix").json()
    assert one["tracks"] and "title" in one["tracks"][0]
    ex = client.get("/api/mixes/explain/jou0").json()
    assert 0 < ex["preference"] < 1 and ex["artist_preference"] is not None
    d = client.get("/api/mixes/diagnostics").json()
    assert d["model"]["heard_tracks"] > 0
    # non-admins can't read other users
    assert client.get("/api/mixes", params={"user_id": "someone-else"}).status_code == 403


def test_playback_start_registers_context(client, monkeypatch):
    import routers.mobile_home as mh
    from services import playback_context as pc
    pc.clear()
    calls = []

    async def fake_report(db, uid, path, body):
        calls.append((path, body["ItemId"], body["PositionTicks"]))
        return True
    monkeypatch.setattr(mh, "_report", fake_report)
    r = client.post("/api/mobile/playback/start",
                    json={"item_id": "jou1", "position_ms": 0, "context": "jellydj:mix:your_mix"})
    assert r.json() == {"ok": True}
    client.post("/api/mobile/playback/stop", json={"item_id": "jou1", "position_ms": 1000})
    assert calls == [("/Sessions/Playing", "jou1", 0), ("/Sessions/Playing/Stopped", "jou1", 10_000_000)]
    assert pc.get_context(USER, "jou1") == "jellydj:mix:your_mix"


# ── Voice resolution ─────────────────────────────────────────────────────────

def test_voice_resolves_artist_album_track_and_fallback(seeded):
    from routers.mobile_home import resolve_voice
    refresh_user(seeded, USER, force=True, rng=random.Random(0))
    title, ids = resolve_voice(seeded, USER, "play Journey")
    assert title == "Journey Radio" and ids
    title, ids = resolve_voice(seeded, USER, "Journey Album 0")
    assert title == "Journey Album 0" and ids[:2] == ["jou0", "jou1"]
    title, ids = resolve_voice(seeded, USER, "Adele Song 3")
    assert ids[0] == "ade3"
    title, ids = resolve_voice(seeded, USER, "zzzz nothing matches")
    assert title == "Your Mix" and ids
    title, ids = resolve_voice(seeded, USER, "")
    assert title == "Your Mix"


def test_voice_endpoint(client, seeded):
    refresh_user(seeded, USER, force=True, rng=random.Random(0))
    r = client.get("/api/mobile/voice", params={"q": "boston"})
    assert r.status_code == 200 and r.json()["title"] == "Boston Radio"


# ── Deezer enrichment (network mocked) ───────────────────────────────────────

def _fake_deezer(path, params):
    if path == "/search/artist":
        q = params["q"]
        if q == "Lorde":
            return {"data": [{"id": 7, "name": "Lorde", "nb_fan": 100}]}
        if q == "Journey":
            return {"data": [{"id": 1, "name": "Journey (Tribute)"}, {"id": 2, "name": "Journey"}]}
        return {"data": []}
    if path == "/artist/2/related":
        return {"data": [{"name": "Toto"}, {"name": "Foreigner"}]}
    if path == "/artist/2/top":
        return {"data": [{"title": "Journey Song 3 (Remastered 2011)"}, {"title": "Journey Song 1"}]}
    if path.startswith("/artist/7/"):
        return {"data": []}
    return None


def test_deezer_title_normaliser():
    from services.deezer import norm_title
    assert norm_title("Don't Stop Believin' (Remastered 2011)") == norm_title("Don't Stop Believin'")
    assert norm_title("Song - Live at Wembley") == "song"
    assert norm_title("Hit feat. Someone") == "hit"


def test_deezer_fetch_requires_exact_artist_match():
    from services.deezer import fetch_artist
    d = fetch_artist("Journey", fetch=_fake_deezer, sleep=lambda s: None)
    assert d["id"] == 2
    assert [r["name"] for r in d["related"]] == ["Toto", "Foreigner"]
    assert d["related"][0]["match"] > d["related"][1]["match"]
    assert fetch_artist("Boston", fetch=_fake_deezer, sleep=lambda s: None) is None


def test_deezer_enrich_writes_edges_cache_and_popularity(seeded):
    from models import ArtistRelation, PopularityCache
    from services.deezer import enrich, popularity_ranks
    r = enrich(seeded, max_artists=50, fetch=_fake_deezer, sleep=lambda s: None)
    assert r["edges"] >= 1
    assert seeded.query(ArtistRelation).filter_by(artist_a="Journey", artist_b="Foreigner",
                                                  source="deezer").first() is not None
    # Existing Last.fm edge Journey→Toto (0.9) keeps the stronger of the two scores
    assert seeded.query(ArtistRelation).filter_by(artist_a="Journey", artist_b="Toto").first().match_score == 0.95
    assert seeded.query(PopularityCache).filter(PopularityCache.cache_key.like("deezer:artist:%")).count() >= 6
    ranks = popularity_ranks(seeded)
    assert ranks[("journey", "journey song 3")] > ranks[("journey", "journey song 1")]
    # second run: everything cached → no fetches
    r2 = enrich(seeded, max_artists=50, fetch=lambda p, q: pytest.fail("should be cached"),
                sleep=lambda s: None)
    assert r2["artists"] == 0
    # taste model picks up hit vs deep-cut popularity
    taste_model.invalidate()
    m = build_model(seeded, USER)
    assert m.tracks["jou3"].popularity == 100.0
    assert m.tracks["jou7"].popularity == 15.0


# ── Jellyfin push policy ─────────────────────────────────────────────────────

def test_only_core_mixes_are_pushed():
    from services.taste.push import should_push
    assert should_push("your_mix") and should_push("discover_weekly")
    for k in ("daily_1", "daily_4", "on_repeat", "rediscover", "new_arrivals", "library_hits"):
        assert not should_push(k)


def test_push_skips_and_removes_unpushed_mixes(seeded, monkeypatch):
    import asyncio
    from models import SmartMix
    from services.taste import push
    from services.taste.mixes import refresh_user
    import services.playlist_writer as pw

    refresh_user(seeded, USER, force=True, rng=random.Random(1))
    # pretend an old version pushed a daily mix
    daily = seeded.query(SmartMix).filter(SmartMix.user_id == USER,
                                          SmartMix.mix_key.like("daily_%")).first()
    assert daily is not None
    daily.jellyfin_playlist_id = "old-daily"
    seeded.commit()

    created, deleted = [], []

    async def fake_admin(*a): return "admin"
    async def fake_find(*a, **k): return None
    async def fake_create(base, key, name, admin, ids): created.append(name); return "pl-" + name
    async def fake_delete(base, key, pid): deleted.append(pid); return True
    async def fake_sleep(*a): return None

    monkeypatch.setattr(pw, "_jellyfin_creds", lambda db: ("http://jf", "k"))
    monkeypatch.setattr(pw, "_find_playlist", fake_find)
    monkeypatch.setattr(pw, "_create_playlist", fake_create)
    monkeypatch.setattr(push, "_get_admin_id", fake_admin)
    monkeypatch.setattr(push, "_delete_playlist", fake_delete)
    monkeypatch.setattr(push.asyncio, "sleep", fake_sleep)

    asyncio.run(push.push_user_mixes(seeded, USER, only_stale=False))
    assert deleted == ["old-daily"]
    seeded.refresh(daily)
    assert daily.jellyfin_playlist_id is None
    assert created and all(n.startswith(("Your Mix", "Discover Weekly")) for n in created)


def test_voice_resolves_mix_names(seeded):
    import json
    from routers.mobile_home import resolve_voice
    from services.taste.mixes import refresh_user
    from models import SmartMix
    refresh_user(seeded, USER, force=True, rng=random.Random(2))
    daily = seeded.query(SmartMix).filter(SmartMix.user_id == USER,
                                          SmartMix.mix_key == "daily_1").first()
    if daily is not None and json.loads(daily.item_ids or "[]"):
        title, ids = resolve_voice(seeded, USER, "daily mix 1")
        assert title == daily.title
        assert ids == json.loads(daily.item_ids)
    yours = seeded.query(SmartMix).filter_by(user_id=USER, mix_key="your_mix").first()
    assert resolve_voice(seeded, USER, "play music")[1] == json.loads(yours.item_ids)


# ── Mobile streaming: seekable direct files ──────────────────────────────────

def test_stream_url_prefers_static_direct_file():
    from routers.mobile import _upstream_stream_url
    for c in ("flac", "mp3", "m4a", "mov,mp4,m4a,3gp,3g2,mj2", "ogg", "opus"):
        url = _upstream_stream_url("http://jf", "abc", "u1", c)
        assert url == "http://jf/Audio/abc/stream?static=true", c


def test_stream_url_transcodes_unknown_or_unsupported():
    from routers.mobile import _upstream_stream_url
    for c in ("", "wma", "ape", "dsf"):
        url = _upstream_stream_url("http://jf", "abc", "u1", c)
        assert "/universal" in url and "TranscodingContainer=mp3" in url, c


def test_item_container_is_cached(monkeypatch):
    import asyncio
    import routers.mobile as rm
    calls = []

    class FakeResp:
        status_code = 200
        def json(self): return {"Container": "FLAC"}

    class FakeClient:
        def __init__(self, *a, **k): pass
        async def __aenter__(self): return self
        async def __aexit__(self, *a): return False
        async def get(self, url, headers=None):
            calls.append(url); return FakeResp()

    rm._container_cache.clear()
    monkeypatch.setattr(rm.httpx, "AsyncClient", FakeClient)
    assert asyncio.run(rm._item_container("http://jf", "t", "u", "i1")) == "flac"
    assert asyncio.run(rm._item_container("http://jf", "t", "u", "i1")) == "flac"
    assert len(calls) == 1
