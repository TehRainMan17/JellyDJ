"""
Tests for web-player stream tickets (routers/mobile.py).

A browser <audio>/<img> element can't send an Authorization header, so the web
player streams with a short-lived signed ticket in ?t=.  These tests pin down:
  - tickets round-trip, expire, and reject any tampering
  - the stream/image proxies accept a Bearer JWT (Android app) OR a ticket
  - a ticket is NOT accepted anywhere else (it is not a login token)

Run with: docker exec jellydj-backend python -m pytest tests/test_stream_tickets.py -v
"""
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(__file__)))
os.environ.setdefault("SECRET_KEY", "test-secret-key-for-stream-ticket-tests-0123456789abc")

import pytest
from fastapi import HTTPException
from fastapi.security import HTTPAuthorizationCredentials

from auth import create_access_token
from routers import mobile
from routers.mobile import (
    STREAM_TICKET_TTL_SECS, get_stream_user, make_stream_ticket, verify_stream_ticket,
)

USER = "0123456789abcdef0123456789abcdef"
T0 = 1_800_000_000.0


# ── make / verify ────────────────────────────────────────────────────────────

def test_ticket_roundtrip():
    ticket, exp = make_stream_ticket(USER, now=T0)
    assert exp == int(T0 + STREAM_TICKET_TTL_SECS)
    assert verify_stream_ticket(ticket, now=T0 + 60) == USER


def test_ticket_expires():
    ticket, exp = make_stream_ticket(USER, now=T0)
    assert verify_stream_ticket(ticket, now=exp - 1) == USER
    assert verify_stream_ticket(ticket, now=exp + 1) is None


@pytest.mark.parametrize("mutate", [
    lambda u, e, s: f"someoneelse.{e}.{s}",          # other user, same signature
    lambda u, e, s: f"{u}.{e + 999999}.{s}",          # extended expiry
    lambda u, e, s: f"{u}.{e}.{s[:-1]}0" if s[-1] != "0" else f"{u}.{e}.{s[:-1]}1",
    lambda u, e, s: f"{u}.{e}",                       # missing signature
    lambda u, e, s: f"{u}.notanumber.{s}",
    lambda u, e, s: "",
    lambda u, e, s: "...",
])
def test_ticket_rejects_tampering(mutate):
    ticket, _ = make_stream_ticket(USER, now=T0)
    u, e, s = ticket.rsplit(".", 2)
    assert verify_stream_ticket(mutate(u, int(e), s), now=T0) is None


def test_ticket_signed_with_server_secret(monkeypatch):
    ticket, _ = make_stream_ticket(USER, now=T0)
    monkeypatch.setattr(mobile, "_ticket_secret", lambda: b"a-different-secret")
    assert verify_stream_ticket(ticket, now=T0) is None


# ── get_stream_user dependency ───────────────────────────────────────────────

def _bearer(token):
    return HTTPAuthorizationCredentials(scheme="Bearer", credentials=token)


def test_stream_user_accepts_bearer_jwt():
    jwt = create_access_token({"user_id": USER, "username": "u", "is_admin": False})
    assert get_stream_user(t=None, credentials=_bearer(jwt)).user_id == USER


def test_stream_user_accepts_ticket():
    ticket, _ = make_stream_ticket(USER)
    assert get_stream_user(t=ticket, credentials=None).user_id == USER


def test_stream_user_falls_back_to_ticket_when_bearer_is_bad():
    ticket, _ = make_stream_ticket(USER)
    assert get_stream_user(t=ticket, credentials=_bearer("garbage")).user_id == USER


@pytest.mark.parametrize("t,cred", [(None, None), ("bad.ticket.sig", None), (None, "garbage")])
def test_stream_user_rejects_with_401(t, cred):
    with pytest.raises(HTTPException) as e:
        get_stream_user(t=t, credentials=_bearer(cred) if cred else None)
    assert e.value.status_code == 401


# ── HTTP ─────────────────────────────────────────────────────────────────────

@pytest.fixture
def client():
    from fastapi.testclient import TestClient
    import main
    return TestClient(main.app)


def test_ticket_endpoint_requires_login(client):
    assert client.post("/api/mobile/stream-ticket").status_code in (401, 403)


def test_ticket_endpoint_issues_valid_ticket(client):
    jwt = create_access_token({"user_id": USER, "username": "u", "is_admin": False})
    r = client.post("/api/mobile/stream-ticket", headers={"Authorization": f"Bearer {jwt}"})
    assert r.status_code == 200
    body = r.json()
    assert verify_stream_ticket(body["ticket"]) == USER
    assert body["expires_at"] > 0


def test_stream_without_auth_is_401(client):
    assert client.get("/api/mobile/stream/abc").status_code == 401
    assert client.get("/api/mobile/stream/abc?t=forged.1.x").status_code == 401


def test_ticket_is_not_a_login_token(client):
    """A ticket only opens the stream/image proxies, never other endpoints."""
    ticket, _ = make_stream_ticket(USER)
    assert client.get(f"/api/mobile/home?t={ticket}").status_code in (401, 403)
    r = client.get("/api/mobile/home", headers={"Authorization": f"Bearer {ticket}"})
    assert r.status_code == 401
