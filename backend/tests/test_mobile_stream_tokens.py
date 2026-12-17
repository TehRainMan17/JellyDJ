"""
Regression tests: which stored Jellyfin token the mobile stream proxy uses.

Bug history (v1.6.4):
  - JellyDJ logged in to Jellyfin with one fixed DeviceId, so every login
    revoked the Jellyfin token stored with the user's other JellyDJ sessions.
  - The mobile proxy picked the token of the session with the latest
    last_used_at: the phone, which refreshes constantly, holding a dead token.
    A fresh login (last_used_at NULL) sorted last and was never tried.
  - Result: browsing worked, every stream returned 401, and the app sat on
    "playing" forever.

Run with: docker exec jellydj-backend python -m pytest tests/test_mobile_stream_tokens.py -v
"""
import sys
import os
sys.path.insert(0, os.path.dirname(os.path.dirname(__file__)))

from datetime import datetime, timedelta

import pytest
from fastapi import HTTPException
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker

os.environ.setdefault("SECRET_KEY", "test-secret-" + "s" * 52)

from crypto import encrypt  # noqa: E402
from database import Base  # noqa: E402
import models  # noqa: F401,E402
from models import RefreshToken  # noqa: E402
from routers import mobile  # noqa: E402

USER = "user-1"


@pytest.fixture
def db():
    engine = create_engine("sqlite:///:memory:", connect_args={"check_same_thread": False})
    Base.metadata.create_all(engine)
    s = sessionmaker(bind=engine)()
    mobile._dead_jellyfin_tokens.clear()
    yield s
    s.close()
    mobile._dead_jellyfin_tokens.clear()


def _row(db, token, created_ago_h, used_ago_h=None, expired=False, user=USER):
    now = datetime.utcnow()
    db.add(RefreshToken(
        token_hash=f"h-{token}-{user}",
        user_id=user,
        jellyfin_token=encrypt(token),
        expires_at=now + (timedelta(days=-1) if expired else timedelta(days=30)),
        created_at=now - timedelta(hours=created_ago_h),
        last_used_at=None if used_ago_h is None else now - timedelta(hours=used_ago_h),
    ))
    db.commit()


def test_newest_login_wins_over_most_recently_used(db):
    # Phone logged in two days ago and refreshes constantly (dead token);
    # web re-logged in yesterday (live token) and hasn't refreshed yet.
    _row(db, "phone-dead", created_ago_h=48, used_ago_h=0)
    _row(db, "web-live", created_ago_h=20, used_ago_h=None)
    assert mobile._active_jellyfin_user_token(USER, db) == "web-live"
    assert mobile._jellyfin_user_tokens(USER, db) == ["web-live", "phone-dead"]


def test_dead_tokens_are_skipped(db):
    _row(db, "newest", created_ago_h=1)
    _row(db, "older", created_ago_h=5)
    mobile._mark_jellyfin_token_dead("newest")
    assert mobile._jellyfin_user_tokens(USER, db) == ["older"]
    assert mobile._active_jellyfin_user_token(USER, db) == "older"


def test_expired_rows_and_other_users_ignored(db):
    _row(db, "expired", created_ago_h=1, expired=True)
    _row(db, "someone-else", created_ago_h=0, user="user-2")
    _row(db, "mine", created_ago_h=3)
    assert mobile._jellyfin_user_tokens(USER, db) == ["mine"]


def test_no_usable_token_raises_401(db):
    _row(db, "only", created_ago_h=1)
    mobile._mark_jellyfin_token_dead("only")
    with pytest.raises(HTTPException) as exc:
        mobile._active_jellyfin_user_token(USER, db)
    assert exc.value.status_code == 401


def test_duplicate_tokens_listed_once(db):
    _row(db, "same", created_ago_h=1)
    db.add(RefreshToken(token_hash="h-dup", user_id=USER, jellyfin_token=encrypt("same"),
                        expires_at=datetime.utcnow() + timedelta(days=1),
                        created_at=datetime.utcnow() - timedelta(hours=2)))
    db.commit()
    assert mobile._jellyfin_user_tokens(USER, db) == ["same"]


def test_each_login_gets_its_own_device_id():
    from routers.auth import _emby_auth_header
    a, b = _emby_auth_header(), _emby_auth_header()
    assert a != b
    assert 'DeviceId="jellydj-' in a
