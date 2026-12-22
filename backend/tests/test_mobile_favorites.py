"""
Tests: hearting a track from the mobile app / Android Auto (v1.8.0).

The heart is set in Jellyfin as the user, with the same stored-token fallback
the stream proxy uses, and mirrored into plays / track_scores so
recommendations see it before the next index run.

Run with: docker exec jellydj-backend python -m pytest tests/test_mobile_favorites.py -v
"""
import sys
import os
sys.path.insert(0, os.path.dirname(os.path.dirname(__file__)))

import asyncio
from datetime import datetime, timedelta

import httpx
import pytest
from fastapi import HTTPException
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool

os.environ.setdefault("SECRET_KEY", "test-secret-" + "s" * 52)

from crypto import encrypt  # noqa: E402
from database import Base  # noqa: E402
import models  # noqa: F401,E402
from models import ConnectionSettings, Play, RefreshToken, TrackScore  # noqa: E402
from routers import mobile, mobile_home  # noqa: E402

USER = "user-1"
ITEM = "0123456789abcdef0123456789abcdef"
JF = "http://jellyfin.test"


@pytest.fixture
def db():
    engine = create_engine("sqlite:///:memory:", connect_args={"check_same_thread": False},
                           poolclass=StaticPool)
    Base.metadata.create_all(engine)
    s = sessionmaker(bind=engine)()
    s.add(ConnectionSettings(service="jellyfin", base_url=JF))
    s.commit()
    mobile._dead_jellyfin_tokens.clear()
    yield s
    s.close()
    mobile._dead_jellyfin_tokens.clear()


def _token(db, token, created_ago_h):
    now = datetime.utcnow()
    db.add(RefreshToken(token_hash=f"h-{token}", user_id=USER, jellyfin_token=encrypt(token),
                        expires_at=now + timedelta(days=30), created_at=now - timedelta(hours=created_ago_h)))
    db.commit()


def _play_rows(db, favorite=False):
    db.add(Play(user_id=USER, jellyfin_item_id=ITEM, is_favorite=favorite))
    db.add(TrackScore(user_id=USER, jellyfin_item_id=ITEM, is_favorite=favorite))
    db.commit()


def _run(coro_fn, handler):
    async def go():
        async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
            return await coro_fn(client)
    return asyncio.run(go())


def test_heart_sets_jellyfin_and_local_rows(db):
    _token(db, "live", 1)
    _play_rows(db, favorite=False)
    seen = []

    def handler(req: httpx.Request):
        seen.append((req.method, req.url.path, req.headers["X-Emby-Token"]))
        return httpx.Response(200, json={"IsFavorite": True})

    result = _run(lambda c: mobile_home.set_favorite(db, USER, ITEM, True, c), handler)
    assert result is True
    assert seen == [("POST", f"/UserFavoriteItems/{ITEM}", "live")]
    assert db.query(Play).one().is_favorite is True
    assert db.query(TrackScore).one().is_favorite is True


def test_unheart_uses_delete(db):
    _token(db, "live", 1)
    _play_rows(db, favorite=True)

    def handler(req: httpx.Request):
        assert req.method == "DELETE"
        return httpx.Response(200, json={"IsFavorite": False})

    assert _run(lambda c: mobile_home.set_favorite(db, USER, ITEM, False, c), handler) is False
    assert db.query(Play).one().is_favorite is False


def test_older_jellyfin_route_used_when_new_one_missing(db):
    _token(db, "live", 1)
    paths = []

    def handler(req: httpx.Request):
        paths.append(req.url.path)
        if req.url.path.startswith("/UserFavoriteItems/"):
            return httpx.Response(404)
        return httpx.Response(200, json={"IsFavorite": True})

    assert _run(lambda c: mobile_home.set_favorite(db, USER, ITEM, True, c), handler) is True
    assert paths == [f"/UserFavoriteItems/{ITEM}", f"/Users/{USER}/FavoriteItems/{ITEM}"]


def test_rejected_token_falls_back_to_next(db):
    _token(db, "dead", 1)
    _token(db, "live", 5)
    tokens = []

    def handler(req: httpx.Request):
        tokens.append(req.headers["X-Emby-Token"])
        if req.headers["X-Emby-Token"] == "dead":
            return httpx.Response(401)
        return httpx.Response(200, json={"IsFavorite": True})

    assert _run(lambda c: mobile_home.set_favorite(db, USER, ITEM, True, c), handler) is True
    assert tokens == ["dead", "live"]
    assert mobile._jellyfin_user_tokens(USER, db) == ["live"]


def test_no_working_token_is_403_not_401(db):
    _token(db, "dead", 1)

    with pytest.raises(HTTPException) as exc:
        _run(lambda c: mobile_home.set_favorite(db, USER, ITEM, True, c), lambda req: httpx.Response(401))
    assert exc.value.status_code == 403


def test_state_read_from_jellyfin_user_data(db):
    _token(db, "live", 1)
    _play_rows(db, favorite=False)

    def handler(req: httpx.Request):
        assert req.url.path == f"/Users/{USER}/Items/{ITEM}"
        return httpx.Response(200, json={"Id": ITEM, "UserData": {"IsFavorite": True}})

    assert _run(lambda c: mobile_home.get_favorite(db, USER, ITEM, c), handler) is True


def test_state_falls_back_to_stored_value_when_jellyfin_down(db):
    _token(db, "live", 1)
    _play_rows(db, favorite=True)

    def handler(req: httpx.Request):
        raise httpx.ConnectError("down")

    assert _run(lambda c: mobile_home.get_favorite(db, USER, ITEM, c), handler) is True


@pytest.mark.parametrize("bad", ["abc", f"{ITEM}?x=1", "../../Users"])
def test_non_jellyfin_ids_rejected(db, bad):
    _token(db, "live", 1)
    with pytest.raises(HTTPException) as exc:
        _run(lambda c: mobile_home.set_favorite(db, USER, bad, True, c),
             lambda req: pytest.fail("must not call Jellyfin"))
    assert exc.value.status_code == 400
