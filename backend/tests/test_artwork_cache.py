"""
Tests for the artwork cache and the "never block the event loop" plumbing.

Regression: opening the web player's Listen page requested 100+ covers at once.
Each async handler held a DB connection while awaiting Jellyfin; at 15 the pool
was empty, the next checkout blocked the event loop, and all of JellyDJ
(logins included) froze.

Run with: docker exec jellydj-backend python -m pytest tests/test_artwork_cache.py -v
"""
import asyncio
import os
import sys
import time

sys.path.insert(0, os.path.dirname(os.path.dirname(__file__)))
os.environ.setdefault("SECRET_KEY", "test-secret-key-for-artwork-tests-0123456789abcd")

import httpx
import pytest
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker

import models  # noqa: F401
from crypto import encrypt
from database import Base, get_db
from models import ConnectionSettings, RefreshToken
from services import artwork_cache as ac
from services import jellyfin_http
from services.ttl_cache import TTLCache

ITEM = "0123456789abcdef0123456789abcdef"


class FakeJellyfin:
    """Stands in for the shared httpx client."""
    def __init__(self, status=200, delay=0.0, content=b"JPEG\nwith newline", ctype="image/jpeg"):
        self.status, self.delay, self.content, self.ctype = status, delay, content, ctype
        self.calls, self.active, self.peak = [], 0, 0

    async def handler(self, req):
        self.calls.append(req.url.path)
        self.active += 1
        self.peak = max(self.peak, self.active)
        await asyncio.sleep(self.delay)
        self.active -= 1
        if self.status is None:
            raise httpx.ConnectError("down")
        return httpx.Response(self.status, content=self.content, headers={"content-type": self.ctype})


@pytest.fixture
def jf(monkeypatch, tmp_path):
    monkeypatch.setattr(ac, "cache_dir", tmp_path / "art")
    monkeypatch.setattr(ac, "max_bytes", 10_000_000)
    monkeypatch.setattr(ac, "_writes", 0)
    ac._missing.clear()
    ac._inflight.clear()
    fake = FakeJellyfin()
    monkeypatch.setattr(jellyfin_http, "client",
                        lambda: httpx.AsyncClient(transport=httpx.MockTransport(fake.handler)))
    yield fake
    ac._missing.clear()


async def _creds():
    return "http://jf", "key"


def _get(path=f"Items/{ITEM}", width=512):
    return ac.get_artwork(path, width, _creds)


def _age(tmp_path, secs):
    for f in (tmp_path / "art").glob("??/*"):
        os.utime(f, (time.time() - secs,) * 2)


def test_fetched_once_then_served_from_disk(jf):
    async def no_creds():
        raise AssertionError("a cache hit must not touch the database")
    first = asyncio.run(_get())
    assert first == (b"JPEG\nwith newline", "image/jpeg")
    assert asyncio.run(ac.get_artwork(f"Items/{ITEM}", 512, no_creds)) == first
    assert len(jf.calls) == 1
    asyncio.run(_get(width=64))                     # other sizes are separate images
    assert len(jf.calls) == 2


def test_simultaneous_requests_share_one_fetch(jf):
    jf.delay = 0.05
    async def go(): return await asyncio.gather(*(_get() for _ in range(20)))
    assert all(asyncio.run(go()))
    assert len(jf.calls) == 1


def test_one_visitor_leaving_does_not_cancel_the_fetch(jf):
    jf.delay = 0.05
    async def go():
        a, b = asyncio.create_task(_get()), asyncio.create_task(_get())
        await asyncio.sleep(0.03)
        a.cancel()
        return await b
    assert asyncio.run(go())[1] == "image/jpeg"


def test_parallel_fetches_are_limited(jf):
    jf.delay = 0.01
    async def go(): await asyncio.gather(*(_get(f"Items/{i}") for i in range(30)))
    asyncio.run(go())
    assert len(jf.calls) == 30 and jf.peak <= ac.MAX_PARALLEL


def test_missing_artwork_is_remembered(jf):
    jf.status = 404
    assert asyncio.run(_get()) is None
    assert asyncio.run(_get()) is None
    assert len(jf.calls) == 1


def test_expired_copy_is_refetched_and_survives_an_outage(jf, tmp_path):
    asyncio.run(_get())
    _age(tmp_path, ac.FRESH_SECS + 60)
    jf.status = None
    assert asyncio.run(_get())[0] == b"JPEG\nwith newline"
    jf.status, jf.content = 200, b"new"
    assert asyncio.run(_get())[0] == b"new"


@pytest.mark.parametrize("status", [None, 500, 401])
def test_errors_without_a_copy_give_none_and_back_off(jf, status):
    jf.status = status
    assert asyncio.run(_get()) is None
    assert asyncio.run(_get()) is None
    assert len(jf.calls) == 1
    assert max(ac._missing.values()) - time.monotonic() <= ac.ERROR_SECS


def test_non_images_are_not_served(jf):
    jf.ctype = "text/html"
    assert asyncio.run(_get()) is None


def test_works_without_a_usable_disk(jf, tmp_path, monkeypatch):
    blocker = tmp_path / "file"
    blocker.write_text("x")
    monkeypatch.setattr(ac, "cache_dir", blocker / "art")
    assert asyncio.run(_get()) is not None
    monkeypatch.setattr(ac, "max_bytes", 0)
    assert asyncio.run(_get()) is not None


def test_prune_drops_oldest_first(jf, tmp_path, monkeypatch):
    for i in range(10):
        ac._write(f"{i:02d}key", (b"x" * 1000, "image/png"))
        os.utime(ac._file(f"{i:02d}key"), (1000 + i,) * 2)
    monkeypatch.setattr(ac, "max_bytes", 5000)
    ac.prune()
    left = sorted(f.name for f in ac.cache_dir.glob("??/*"))
    assert left == [f"{i:02d}key" for i in range(6, 10)]


# ── Regression: many covers on a tiny DB pool ────────────────────────────────

@pytest.fixture
def app_db(tmp_path):
    """The real app on a file database with a pool of ONE connection."""
    import main
    engine = create_engine(f"sqlite:///{tmp_path / 't.db'}", pool_size=1, max_overflow=0,
                           pool_timeout=2, connect_args={"check_same_thread": False})
    Base.metadata.create_all(engine)
    Session = sessionmaker(bind=engine)
    with Session() as s:
        s.add(ConnectionSettings(service="jellyfin", base_url="http://jf",
                                 api_key_encrypted=encrypt("k"), is_connected=True))
        s.commit()

    def _db():
        s = Session()
        try:
            yield s
        finally:
            s.close()
    main.app.dependency_overrides[get_db] = _db
    yield main.app, Session
    main.app.dependency_overrides.clear()
    engine.dispose()


def test_page_of_covers_does_not_block_the_server(jf, app_db):
    from routers.mobile_home import sign_art
    app, _ = app_db
    jf.delay = 0.1

    async def go():
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://t") as c:
            covers = [asyncio.create_task(c.get(f"/api/mobile/art/a{i}", params={"s": sign_art(f"a{i}")}))
                      for i in range(40)]
            worst = 0.0
            while not all(t.done() for t in covers):
                t0 = time.monotonic()
                assert (await c.get("/api/health")).status_code == 200
                worst = max(worst, time.monotonic() - t0)
                await asyncio.sleep(0.01)
            return [t.result().status_code for t in covers], worst
    codes, worst = asyncio.run(go())
    assert codes == [200] * 40
    assert worst < 1.0


def test_refresh_keeps_session_and_rejects_unknown_tokens(jf, app_db):
    from datetime import datetime, timedelta
    from auth import decode_access_token, hash_token
    app, Session = app_db
    with Session() as s:
        s.add(RefreshToken(token_hash=hash_token("good"), user_id="u1", jellyfin_token=encrypt("t"),
                           expires_at=datetime.utcnow() + timedelta(days=1)))
        s.add(RefreshToken(token_hash=hash_token("old"), user_id="u1", jellyfin_token=encrypt("t"),
                           expires_at=datetime.utcnow() - timedelta(days=1)))
        s.commit()

    async def go(tok):
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://t") as c:
            return await c.post("/api/auth/refresh", json={"refresh_token": tok})

    import routers.auth as ra
    async def valid(*a): return True
    orig, ra._validate_jellyfin_token = ra._validate_jellyfin_token, valid
    try:
        r = asyncio.run(go("good"))
        assert r.status_code == 200
        assert decode_access_token(r.json()["access_token"])["user_id"] == "u1"
        assert asyncio.run(go("old")).status_code == 401
        assert asyncio.run(go("nope")).status_code == 401
    finally:
        ra._validate_jellyfin_token = orig
    with Session() as s:
        row = s.query(RefreshToken).one()           # expired one removed, window extended
        assert row.expires_at > datetime.utcnow() + timedelta(days=29)


def test_login_issues_tokens(jf, app_db, monkeypatch):
    import routers.auth as ra
    from models import ManagedUser
    app, Session = app_db

    def answer(req):
        return httpx.Response(200, json={"AccessToken": "jt", "User": {
            "Id": "u9", "Name": "Sam", "Policy": {"IsAdministrator": True}}})
    real = httpx.AsyncClient
    ra._login_attempts.clear()

    async def go():
        async with real(transport=httpx.ASGITransport(app=app), base_url="http://t") as c:
            monkeypatch.setattr(ra.httpx, "AsyncClient",
                                lambda **k: real(transport=httpx.MockTransport(answer)))
            return await c.post("/api/auth/login", json={"username": "Sam", "password": "x"})
    r = asyncio.run(go())
    assert r.status_code == 200 and r.json()["refresh_token"] and r.json()["is_admin"] is True
    with Session() as s:
        assert s.query(ManagedUser).one().username == "Sam"


def test_webhook_events_run_in_order_off_the_loop(monkeypatch):
    import threading
    import routers.webhooks as wh
    seen = []

    def handler(body, db):
        time.sleep(0.01 if body["n"] % 2 else 0)
        seen.append((body["n"], threading.current_thread() is threading.main_thread()))

    class Db:
        def close(self): pass

    async def go(): await asyncio.gather(*(wh._in_order(handler, {"n": n}, Db()) for n in range(8)))
    asyncio.run(go())
    assert seen == [(n, False) for n in range(8)]


def test_image_proxy_rejects_ids_that_could_change_the_url(jf, app_db):
    from routers.mobile import make_stream_ticket
    app, _ = app_db
    ticket, _exp = make_stream_ticket("u1")

    async def go(i):
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://t") as c:
            return (await c.get(f"/api/mobile/image/{i}", params={"t": ticket})).status_code
    assert asyncio.run(go("abc%3Fx=1")) == 404 and jf.calls == []
    assert asyncio.run(go(ITEM)) == 200


def test_ttl_cache_reuses_expires_and_skips_errors(monkeypatch):
    c, n = TTLCache(ttl=60), []

    async def load(): n.append(1); return len(n)
    async def boom(): raise RuntimeError

    async def go():
        with pytest.raises(RuntimeError):
            await c.get("k", boom)
        assert [await c.get("k", load), await c.get("k", load)] == [1, 1]
        now = time.monotonic()
        monkeypatch.setattr("services.ttl_cache.time.monotonic", lambda: now + 61)
        assert await c.get("k", load) == 2
    asyncio.run(go())


# ── Audio stream proxy (shares the same plumbing) ────────────────────────────

@pytest.fixture
def stream(app_db, monkeypatch):
    """GET the stream as user u1, whose newest Jellyfin token ("dead") is revoked."""
    from datetime import datetime, timedelta
    from routers import mobile
    app, Session = app_db
    now = datetime.utcnow()
    with Session() as s:
        for tok, age in (("dead", 1), ("live", 2)):
            s.add(RefreshToken(token_hash=tok, user_id="u1", jellyfin_token=encrypt(tok),
                               created_at=now - timedelta(hours=age), expires_at=now + timedelta(days=1)))
        s.commit()
    mobile._dead_jellyfin_tokens.clear()
    mobile._container_cache.clear()
    seen = []

    def answer(req):
        seen.append(req)
        if req.headers["X-Emby-Token"] == "dead":
            return httpx.Response(401)
        if "/Users/" in req.url.path:
            return httpx.Response(200, json={"Container": "flac"})
        return httpx.Response(206, content=b"audio" * 50_000, headers={
            "content-type": "audio/flac", "content-range": "bytes 0-249999/250000"})

    def get(handler=answer):
        monkeypatch.setattr(jellyfin_http, "client",
                            lambda: httpx.AsyncClient(transport=httpx.MockTransport(handler)))
        ticket, _ = mobile.make_stream_ticket("u1")

        async def go():
            async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://t") as c:
                return await c.get(f"/api/mobile/stream/{ITEM}", params={"t": ticket},
                                   headers={"Range": "bytes=0-"})
        return asyncio.run(go())
    yield get, seen
    mobile._dead_jellyfin_tokens.clear()
    mobile._container_cache.clear()


def test_stream_passes_range_through_and_skips_revoked_token(stream):
    get, seen = stream
    r = get()
    assert r.status_code == 206 and r.content == b"audio" * 50_000
    assert r.headers["content-range"] == "bytes 0-249999/250000"
    assert r.headers["accept-ranges"] == "bytes"
    assert seen[-1].headers["range"] == "bytes=0-" and seen[-1].headers["X-Emby-Token"] == "live"


def test_stream_answers_502_when_jellyfin_is_down(stream):
    def down(req):
        raise httpx.ConnectError("down")
    assert stream[0](down).status_code == 502
