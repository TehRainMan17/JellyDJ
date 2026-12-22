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
    """Set the local date seen by services.holiday: today(date(...))."""
    def _set(d):
        monkeypatch.setattr(holiday, "date", SimpleNamespace(today=lambda: d))
        # due_keys derives "today" from the clock; pin it to the same day.
        now = datetime(d.year, d.month, d.day, 12).astimezone(timezone.utc).replace(tzinfo=None)
        monkeypatch.setattr(mixes, "due_keys", lambda db, u, _n=None, _r=_real_due: _r(db, u, now))
    return _set


_real_due = mixes.due_keys


def _add(db, n=12, slug="christmas", prefix="x"):
    for i in range(n):
        db.add(LibraryTrack(jellyfin_item_id=f"{prefix}{i}", track_name=f"Song {i}",
                            artist_name=f"Artist {i % 6}", album_artist=f"Artist {i % 6}",
                            album_name=f"Album {prefix}{i % 6}", jellyfin_album_id=f"al{prefix}{i % 6}",
                            jellyfin_holiday=slug, holiday_tag=slug))
    db.commit()


def _row(db, key="holiday_christmas"):
    return db.query(SmartMix).filter_by(user_id=USER, mix_key=key).first()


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
    assert "holiday_christmas" in mixes.refresh_user(db, USER)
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
    mixes.refresh_user(db, USER)
    assert len(json.loads(_row(db).item_ids)) == 12


def test_excluded_albums_and_disliked_songs_stay_out(db, today):
    today(XMAS)
    _add(db)
    db.add(ExcludedAlbum(jellyfin_album_id="alx0", album_name="Album x0", artist_name="Artist 0"))
    db.add(TrackCooldown(user_id=USER, jellyfin_item_id="x1", status="permanent"))
    db.commit()
    mixes.refresh_user(db, USER)
    ids = set(json.loads(_row(db).item_ids))
    assert not ids & {"x0", "x6", "x1"}
    assert len(ids) == 9


def test_reshuffles_once_per_local_day(db):
    _add(db, 40)
    noon = datetime(2026, 12, 22, 12).astimezone(timezone.utc).replace(tzinfo=None)
    assert "holiday_christmas" in _real_due(db, USER, noon)
    db.add(SmartMix(user_id=USER, mix_key="holiday_christmas", kind="holiday", generated_at=noon))
    db.commit()
    assert "holiday_christmas" not in _real_due(db, USER, noon + timedelta(hours=11))
    assert "holiday_christmas" in _real_due(db, USER, noon + timedelta(hours=13))
    m = taste_model.build_model(db, USER)
    a, b = (mixes.build_holiday_mixes(db, USER, m, random.Random(s), today=XMAS)[0].item_ids
            for s in (1, 2))
    assert a != b and sorted(a) == sorted(b)


def test_retired_after_season(db, today):
    today(XMAS)
    _add(db)
    mixes.refresh_user(db, USER)
    today(date(2027, 1, 1))
    mixes.refresh_user(db, USER)
    assert _row(db) is None


def test_small_holiday_mix_is_visible():
    assert mixes.is_visible("holiday", 1)
    assert not mixes.is_visible("holiday", 0)


# ── Jellyfin push ────────────────────────────────────────────────────────────

@pytest.fixture
def jellyfin(monkeypatch):
    state = SimpleNamespace(created={}, deleted=[], delete_ok=True)
    async def admin(*a): return "admin"
    async def find(*a): return None
    async def create(b, k, name, uid, ids): state.created[name] = ids; return "pl-" + name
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
    mixes.refresh_user(db, USER)
    asyncio.run(push.push_user_mixes(db, USER))
    assert len(jellyfin.created["Christmas - Sam"]) == 12

    today(date(2027, 1, 1))
    mixes.refresh_user(db, USER)
    assert _row(db).item_ids == "[]"                # hidden in the apps right away
    jellyfin.delete_ok = False                      # Jellyfin down: keep the row and retry
    asyncio.run(push.push_user_mixes(db, USER))
    assert _row(db) is not None
    jellyfin.delete_ok = True
    asyncio.run(push.push_user_mixes(db, USER))
    assert _row(db) is None
    assert jellyfin.deleted == ["pl-Christmas - Sam"] * 2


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
    mixes.refresh_user(db, USER)
    title, ids = resolve_voice(db, USER, q)
    assert title == "Christmas" and len(ids) == 12
