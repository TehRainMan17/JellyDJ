"""
Tests for seasonal holiday mixes: tag detection, season windows, the daily
reshuffle, retiring a mix after the season, the Jellyfin push and voice.

Run with: docker exec jellydj-backend python -m pytest tests/test_holiday_mixes.py -v
"""
import asyncio
import json
import os
import random
import sys
from datetime import date, datetime, timedelta, timezone
from types import SimpleNamespace

sys.path.insert(0, os.path.dirname(os.path.dirname(__file__)))
os.environ.setdefault("SECRET_KEY", "test-secret-key-for-holiday-tests-0123456789abc")

import pytest
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool

import services.holiday as holiday
import services.playlist_writer as pw
from database import Base
from models import ExcludedAlbum, LibraryTrack, ManagedUser, MixExposure, SmartMix, TrackCooldown
from services.library_scanner import scan_library
from services.taste import mixes, push
from services.taste import model as taste_model

USER = "user1"
XMAS = date(2026, 12, 22)


@pytest.fixture
def db():
    engine = create_engine("sqlite://", connect_args={"check_same_thread": False},
                           poolclass=StaticPool)
    Base.metadata.create_all(bind=engine)
    s = sessionmaker(bind=engine)()
    s.add(ManagedUser(jellyfin_user_id=USER, username="Sam", has_activated=True))
    s.commit()
    yield s
    s.close()
    taste_model.invalidate()


@pytest.fixture
def today(monkeypatch):
    """Set the local date everywhere the code asks for it: today(date(...))."""
    def _set(d):
        monkeypatch.setattr(holiday, "date", SimpleNamespace(today=lambda: d))
        monkeypatch.setattr(mixes, "_local_date", lambda _utc: d)
    return _set


def _add(db, n=12, slug="christmas", prefix="x"):
    for i in range(n):
        db.add(LibraryTrack(jellyfin_item_id=f"{prefix}{i}", track_name=f"Song {i}",
                            artist_name=f"Artist {i % 6}", album_artist=f"Artist {i % 6}",
                            album_name=f"Album {prefix}{i % 6}", jellyfin_album_id=f"al{prefix}{i % 6}",
                            jellyfin_holiday=slug, holiday_tag=slug))
    db.commit()


def _row(db, key="holiday_christmas", user=mixes.SHARED_USER):
    return db.query(SmartMix).filter_by(user_id=user, mix_key=key).first()


# ── Detection ────────────────────────────────────────────────────────────────

@pytest.mark.parametrize("labels,expected", [
    (["Christmas"], "christmas"),
    (["Pop", "Christmas Music"], "christmas"),
    (["X-Mas"], "christmas"),
    (["Valentine's Day"], "valentines"),
    (["New Year's Eve"], "new_year"),
    (["HALLOWEEN"], "halloween"),
    (["Halloween", "Christmas"], "christmas"),
    (["Witch House"], None),
    (["Horror", "Northeastern"], None),
    ([], None),
    ([None, ""], None),
])
def test_holiday_from_labels(labels, expected):
    assert holiday.holiday_from_labels(labels) == expected


def test_every_holiday_is_fully_configured():
    slugs = {r[0] for r in holiday.HOLIDAY_RULES}
    assert slugs == set(holiday.LABEL_KEYWORDS) == set(holiday.HOLIDAY_TITLES) \
        == set(holiday.PLAYLIST_WINDOWS)


def test_playlist_window_is_inside_season_window():
    for i in range(366):
        d = date(2028, 1, 1) + timedelta(days=i)
        for slug, w in holiday.PLAYLIST_WINDOWS.items():
            if holiday._in_window(d, *w):
                assert holiday.is_in_season(slug, d), (slug, d)


@pytest.mark.parametrize("d,active", [
    (date(2026, 11, 30), False), (date(2026, 12, 1), True),
    (date(2026, 12, 31), True), (date(2027, 1, 1), False), (date(2026, 7, 4), False),
])
def test_christmas_only_in_december(db, d, active):
    _add(db)
    assert ("christmas" in holiday.active_playlist_holidays(db, d)) is active


def test_no_tagged_songs_means_not_active(db):
    assert holiday.active_playlist_holidays(db, XMAS) == []


def test_scan_reads_all_genres_and_tags(db):
    def item(i, **kw): return {"Id": i, "Name": kw.pop("name", i), "Album": "A", "AlbumArtist": "B", **kw}
    items = [item("genre2", Genres=["Pop", "Christmas"]), item("tag", Genres=["Pop"], Tags=["christmas"]),
             item("title", name="Ghost"), item("nulls", Genres=None, Tags=None)]
    scan_library(db, items)
    got = {t.jellyfin_item_id: (t.jellyfin_holiday, t.holiday_tag) for t in db.query(LibraryTrack)}
    assert got["genre2"] == got["tag"] == ("christmas", "christmas")
    assert got["title"] == (None, "halloween")      # guessed: hidden off-season, not playlisted
    assert got["nulls"] == (None, None)
    items[1]["Tags"] = []                           # untagged in Jellyfin → follows
    scan_library(db, items)
    assert db.query(LibraryTrack).filter_by(jellyfin_item_id="tag").one().jellyfin_holiday is None


# ── Building and refreshing ──────────────────────────────────────────────────

def test_mix_has_every_tagged_song_and_only_those(db, today):
    today(XMAS)
    _add(db, 130)
    _add(db, 5, slug="halloween", prefix="h")
    _add(db, 5, slug=None, prefix="p")
    assert "holiday_christmas" in mixes.refresh_holidays(db)
    row = _row(db)
    assert sorted(json.loads(row.item_ids)) == sorted(f"x{i}" for i in range(130))
    assert (row.title, row.kind) == ("Christmas", "holiday")
    assert row.position < 0
    assert _row(db, "holiday_halloween") is None
    assert db.query(MixExposure).filter_by(mix_key="holiday_christmas").count() == 0


def test_stale_holiday_exclude_flag_does_not_empty_the_mix(db, today):
    today(XMAS)
    _add(db)
    db.query(LibraryTrack).update({"holiday_exclude": True})
    db.commit()
    mixes.refresh_holidays(db)
    assert len(json.loads(_row(db).item_ids)) == 12


def test_only_excluded_albums_stay_out_not_one_persons_dislikes(db, today):
    today(XMAS)
    _add(db)
    db.add(ExcludedAlbum(jellyfin_album_id="alx0", album_name="Album x0", artist_name="Artist 0"))
    db.add(TrackCooldown(user_id=USER, jellyfin_item_id="x1", status="permanent"))
    db.commit()
    mixes.refresh_holidays(db)
    ids = set(json.loads(_row(db).item_ids))
    assert not ids & {"x0", "x6"} and "x1" in ids and len(ids) == 10


def test_reshuffles_once_per_local_day(db):
    _add(db, 40)
    noon = datetime(2026, 12, 22, 12).astimezone(timezone.utc).replace(tzinfo=None)
    assert mixes.refresh_holidays(db, noon) == ["holiday_christmas"]
    first = json.loads(_row(db).item_ids)
    _row(db).generated_at = noon
    db.commit()
    assert mixes.refresh_holidays(db, noon + timedelta(hours=11)) == []
    assert mixes.refresh_holidays(db, noon + timedelta(hours=13)) == ["holiday_christmas"]
    second = json.loads(_row(db).item_ids)
    assert first != second and sorted(first) == sorted(second)


def test_one_mix_seen_by_everyone(db, today):
    from routers.mixes import get_mix, list_mixes
    from auth import UserContext
    today(XMAS)
    _add(db)
    assert mixes.refresh_holidays(db) == ["holiday_christmas"]
    mixes.refresh_user(db, USER, force=True)
    assert db.query(SmartMix).filter_by(kind="holiday").count() == 1
    orders = []
    for uid in (USER, "user2"):
        u = UserContext(uid, uid, False)
        assert [m["key"] for m in list_mixes(None, u, db)].count("holiday_christmas") == 1
        orders.append([t["id"] for t in get_mix("holiday_christmas", None, u, db)["tracks"]])
    assert orders[0] == orders[1] and len(orders[0]) == 12


def test_retired_after_season(db, today):
    today(XMAS)
    _add(db)
    mixes.refresh_holidays(db)
    today(date(2027, 1, 1))
    mixes.refresh_holidays(db)
    assert _row(db) is None


def test_small_holiday_mix_is_visible():
    assert mixes.is_visible("holiday", 1)
    assert not mixes.is_visible("holiday", 0)


# ── Jellyfin push ────────────────────────────────────────────────────────────

@pytest.fixture
def jellyfin(monkeypatch):
    state = SimpleNamespace(created={}, deleted=[], delete_ok=True)
    async def admin(*a): return "admin"
    async def find(b, k, name, uid): return "somebodys-own-playlist" if "Christmas" in name else None
    async def create(b, k, name, uid, ids, public=False):
        state.created[name] = ids; state.public = public; return "pl-" + name
    async def delete(b, k, pid): state.deleted.append(pid); return state.delete_ok
    async def no_sleep(*a): return None
    monkeypatch.setattr(pw, "_jellyfin_creds", lambda db: ("http://jf", "k"))
    monkeypatch.setattr(pw, "_find_playlist", find)
    monkeypatch.setattr(pw, "_create_playlist", create)
    monkeypatch.setattr(push, "_get_admin_id", admin)
    monkeypatch.setattr(push, "_delete_playlist", delete)
    monkeypatch.setattr(asyncio, "sleep", no_sleep)
    return state


def test_push_creates_then_removes_playlist(db, today, jellyfin):
    today(XMAS)
    _add(db)
    mixes.refresh_holidays(db)
    asyncio.run(push.push_user_mixes(db, mixes.SHARED_USER))
    assert len(jellyfin.created["Christmas Mix"]) == 12

    today(date(2027, 1, 1))
    mixes.refresh_holidays(db)
    assert _row(db).item_ids == "[]"                # hidden in the apps right away
    jellyfin.delete_ok = False                      # Jellyfin down: keep the row and retry
    asyncio.run(push.push_user_mixes(db, mixes.SHARED_USER))
    assert _row(db) is not None
    jellyfin.delete_ok = True
    asyncio.run(push.push_user_mixes(db, mixes.SHARED_USER))
    assert _row(db) is None
    assert jellyfin.deleted == ["pl-Christmas Mix"] * 2


def test_push_makes_a_public_playlist_and_never_adopts_one_by_name(db, today, jellyfin):
    today(XMAS)                       # fake find() reports a hand-made "Christmas Mix"
    _add(db)
    mixes.refresh_holidays(db)
    asyncio.run(push.push_user_mixes(db, mixes.SHARED_USER))
    assert jellyfin.public is True
    assert _row(db).jellyfin_playlist_id == "pl-Christmas Mix"


def test_per_user_copies_from_1_10_0_are_cleaned_up(db, today, jellyfin):
    today(XMAS)
    _add(db)
    for uid, pid in ((USER, "old-playlist"), ("user2", None)):
        db.add(SmartMix(user_id=uid, mix_key="holiday_christmas", kind="holiday", title="Christmas",
                        item_ids='["x1"]', generated_at=datetime.utcnow(), jellyfin_playlist_id=pid))
    db.commit()
    mixes.refresh_holidays(db)
    assert _row(db, user="user2") is None
    assert _row(db, user=USER).item_ids == "[]"      # hidden until its playlist is gone
    asyncio.run(push.push_user_mixes(db, mixes.SHARED_USER))
    asyncio.run(push.push_user_mixes(db, USER))
    assert jellyfin.deleted == ["old-playlist"]
    assert [r.user_id for r in db.query(SmartMix).filter_by(kind="holiday")] == [mixes.SHARED_USER]


def test_clear_playlist_deletes_in_batches(monkeypatch):
    sizes = []

    class Resp:
        status_code, text = 200, ""
        def json(self): return {"Items": [{"PlaylistItemId": f"e{i}"} for i in range(250)]}

    class Client:
        def __init__(self, **k): pass
        async def __aenter__(self): return self
        async def __aexit__(self, *a): return False
        async def get(self, *a, **k): return Resp()
        async def delete(self, *a, params, **k):
            sizes.append(len(params["EntryIds"].split(",")))
            return Resp()

    async def no_sleep(*a): return None
    monkeypatch.setattr(pw.httpx, "AsyncClient", Client)
    monkeypatch.setattr(pw.asyncio, "sleep", no_sleep)
    assert asyncio.run(pw._clear_playlist("http://jf", "k", "p", "admin")) is True
    assert sizes == [100, 100, 50]


# ── Voice ────────────────────────────────────────────────────────────────────

@pytest.mark.parametrize("q", ["play christmas music", "christmas", "play some Christmas songs"])
def test_voice_plays_holiday_mix(db, today, q):
    from routers.mobile_home import resolve_voice
    today(XMAS)
    _add(db)
    mixes.refresh_holidays(db)
    title, ids = resolve_voice(db, USER, q)
    assert title == "Christmas" and len(ids) == 12


def test_scheduler_job_builds_and_pushes_one_shared_playlist(db, today, jellyfin, monkeypatch):
    import database
    import scheduler
    today(XMAS)
    _add(db)
    db.add(ManagedUser(jellyfin_user_id="user2", username="Alex", has_activated=True))
    db.commit()
    monkeypatch.setattr(database, "SessionLocal", lambda: db)
    asyncio.run(scheduler._run_smart_mixes())
    assert [n for n in jellyfin.created if "Christmas" in n] == ["Christmas Mix"]
