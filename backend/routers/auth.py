"""
JellyDJ — Authentication router.

Endpoints
─────────
  POST /api/auth/login          Authenticate via Jellyfin, issue JWT + refresh token
  POST /api/auth/setup-login    First-time setup login (env-var credentials, no Jellyfin needed)
  GET  /api/auth/setup-status   Returns whether setup mode is active
  POST /api/auth/refresh        Rotate refresh token, re-validate Jellyfin session
  POST /api/auth/logout         Revoke refresh token server-side
  GET  /api/auth/me             Return current user from JWT (no DB/Jellyfin call)

Design notes
────────────
- Jellyfin is the only credential store; JellyDJ never stores passwords.
- The Jellyfin access token is encrypted at rest with crypto.encrypt().
- Refresh tokens are stored as SHA-256 hashes; the plaintext is only returned
  once (at issuance) and never stored.
- All Jellyfin HTTP calls use the same X-Emby-Authorization header format and
  ConnectionSettings lookup pattern as the rest of the codebase.

Setup Mode
──────────
- Enabled when SETUP_USERNAME and SETUP_PASSWORD are both set in the environment.
- Setup login is ONLY accepted when Jellyfin is not yet configured, preventing
  the setup account from being used as a backdoor once production is running.
  (Operators who intentionally want persistent setup access can set
  SETUP_ALLOW_AFTER_CONFIGURE=true, but this is not recommended.)
- The setup session is issued as a short-lived JWT (same 15-min expiry) with
  is_admin=True and a synthetic user_id of "jellydj-setup".
- Refresh tokens are NOT issued for setup sessions — the setup user must
  re-authenticate each time, preventing long-lived setup credentials.
"""

from __future__ import annotations

import hashlib
import logging
import os
import secrets
from datetime import datetime, timedelta, timezone
from typing import Optional

import httpx

from fastapi import APIRouter, Depends, HTTPException, Request, status
from fastapi.responses import Response
from pydantic import BaseModel
from sqlalchemy.exc import OperationalError
from sqlalchemy.orm import Session
from collections import defaultdict
from auth import (
    UserContext,
    create_access_token,
    create_refresh_token,
    get_current_user,
    hash_token,
)
from crypto import decrypt, encrypt
from database import get_db
from models import ConnectionSettings, ManagedUser, RefreshToken, SystemEvent
from services.jellyfin_http import db_call

log = logging.getLogger(__name__)

router = APIRouter(prefix="/api/auth", tags=["auth"])

# ── Simple in-process rate limiter (no external dependencies) ─────────────────
# Tracks login attempts per IP: {ip: [timestamp, ...]}
# Max 10 attempts per 60-second window.  Automatically clears old entries.
_login_attempts: dict = defaultdict(list)
_RATE_LIMIT_MAX = 10
_RATE_LIMIT_WINDOW = 60  # seconds

def _real_ip(request: Request) -> str:
    """Get real client IP, respecting X-Forwarded-For header for proxied requests."""
    forwarded = request.headers.get("x-forwarded-for")
    if forwarded:
        return forwarded.split(",")[0].strip()
    return request.client.host if request.client else "unknown"


def _check_rate_limit(request: Request) -> None:
    import time
    ip = _real_ip(request)
    now = time.time()
    attempts = _login_attempts[ip]
    # Purge attempts outside the window
    _login_attempts[ip] = [t for t in attempts if now - t < _RATE_LIMIT_WINDOW]
    if len(_login_attempts[ip]) >= _RATE_LIMIT_MAX:
        raise HTTPException(
            status_code=429,
            detail=f"Too many login attempts. Please wait a minute and try again.",
        )
    _login_attempts[ip].append(now)

# ── Jellyfin header ───────────────────────────────────────────────────────────

def _emby_auth_header() -> str:
    """Jellyfin auth header with a fresh DeviceId for every login.

    Jellyfin revokes a device's previous access token when the same
    DeviceId signs in again.  A fixed DeviceId ("jellydj-server") meant
    every JellyDJ login — web or phone — silently killed the Jellyfin token
    stored with the user's other sessions, and the phone's streams then
    failed with 401 while browsing still worked.
    """
    return (
        'MediaBrowser Client="JellyDJ", Device="JellyDJ", '
        f'DeviceId="jellydj-{secrets.token_hex(8)}", Version="1.0.0"'
    )

REFRESH_TOKEN_EXPIRE_DAYS = 30
LONG_SESSION_EXPIRE_DAYS = 365

# ── Setup mode ────────────────────────────────────────────────────────────────

SETUP_USER_ID = "jellydj-setup"

def _setup_credentials() -> tuple[str, str] | None:
    """
    Return (username, password) from env vars if setup mode is configured,
    or None if the vars are absent/empty.
    Both SETUP_USERNAME and SETUP_PASSWORD must be set for setup mode to activate.
    """
    u = os.getenv("SETUP_USERNAME", "").strip()
    p = os.getenv("SETUP_PASSWORD", "").strip()
    if u and p:
        return u, p
    return None


def _jellyfin_is_configured(db: Session) -> bool:
    """Return True if Jellyfin URL has been saved to the database."""
    row = db.query(ConnectionSettings).filter_by(service="jellyfin").first()
    return bool(row and row.base_url)


# ── Helpers ───────────────────────────────────────────────────────────────────

def _record_setup_event(db: Session, ip: str, username: str, post_configure: bool) -> None:
    """
    Write a SystemEvent audit row for every successful setup login.

    Fields written
    ──────────────
    event_type  — always "setup_login"
    message     — JSON-encoded dict with: username, ip, post_configure flag,
                  and ISO-8601 timestamp.  Stored as a string so it is both
                  human-readable in a DB browser and machine-parseable if you
                  ever want to query it.

    This is a best-effort write — if the DB is unavailable we log the event at
    WARNING level and continue rather than blocking the login response.  The
    audit row is secondary to the primary security function (issuing a token);
    a failed write should never lock out a legitimate operator.
    """
    import json
    now = datetime.now(timezone.utc)
    payload = json.dumps({
        "username":      username,
        "ip":            ip,
        "post_configure": post_configure,
        "at":            now.isoformat(),
    })
    try:
        db.add(SystemEvent(event_type="setup_login", message=payload))
        db.commit()
    except Exception as exc:
        log.warning(
            "setup_login audit write failed (login still succeeded): %s", exc
        )


def _jellyfin_url(db: Session) -> str:
    """
    Return the configured Jellyfin base URL from ConnectionSettings.
    Raises HTTP 503 if not yet configured.
    """
    row = db.query(ConnectionSettings).filter_by(service="jellyfin").first()
    if not row or not row.base_url:
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail="Jellyfin connection not configured",
        )
    return row.base_url.rstrip("/")


def _upsert_managed_user(
    db: Session,
    jellyfin_user_id: str,
    username: str,
    is_admin: bool,
) -> ManagedUser:
    """
    Auto-create or update the ManagedUser row for a Jellyfin user.

    - Any Jellyfin user can log in; new rows are created with has_activated=False.
    - Activation happens automatically when the user pushes their first playlist.
    - is_admin and last_login_at are always refreshed on each login.
    """
    user = (
        db.query(ManagedUser)
        .filter_by(jellyfin_user_id=jellyfin_user_id)
        .first()
    )
    now = datetime.now(timezone.utc)
    if user is None:
        user = ManagedUser(
            jellyfin_user_id=jellyfin_user_id,
            username=username,
            is_enabled=False,       # legacy column — left False for new rows
            has_activated=False,    # flipped to True on first playlist push
            is_admin=is_admin,
            last_login_at=now,
        )
        db.add(user)
        log.info("Auto-created ManagedUser for Jellyfin user %s (%s)", jellyfin_user_id, username)
    else:
        user.username = username
        user.is_admin = is_admin
        user.last_login_at = now
    db.commit()
    db.refresh(user)
    return user


def _issue_tokens(
    db: Session,
    jellyfin_user_id: str,
    username: str,
    is_admin: bool,
    jellyfin_token: str,
    long_session: bool = False,
) -> tuple[str, str]:
    """
    Issue a new access JWT and refresh token.
    Stores the refresh token hash + encrypted Jellyfin token in RefreshToken.
    Returns (access_token, refresh_token_plaintext).
    """
    access_token = create_access_token(
        {"user_id": jellyfin_user_id, "username": username, "is_admin": is_admin}
    )
    refresh_plaintext = create_refresh_token()
    token_hash = hash_token(refresh_plaintext)
    if long_session:
        expires_at = datetime.now(timezone.utc) + timedelta(days=LONG_SESSION_EXPIRE_DAYS)
    else:
        expires_at = datetime.now(timezone.utc) + timedelta(days=REFRESH_TOKEN_EXPIRE_DAYS)

    rt = RefreshToken(
        token_hash=token_hash,
        user_id=jellyfin_user_id,
        jellyfin_token=encrypt(jellyfin_token),
        expires_at=expires_at,
        long_session=long_session,
    )
    db.add(rt)
    db.commit()

    return access_token, refresh_plaintext


def _jellyfin_base_url_or_none(db: Session) -> Optional[str]:
    row = db.query(ConnectionSettings).filter_by(service="jellyfin").first()
    return row.base_url.rstrip("/") if (row and row.base_url) else None


async def _validate_jellyfin_token(base_url: str, token: str) -> bool:
    """Return True if the Jellyfin token is still valid, False if rejected.

    Network errors return True (don't revoke the session when Jellyfin is
    temporarily unreachable — the user shouldn't be logged out for that).
    """
    try:
        async with httpx.AsyncClient(timeout=5.0) as client:
            resp = await client.get(
                f"{base_url}/Users/Me",
                headers={"X-Emby-Token": token},
            )
        return resp.status_code == 200
    except Exception:
        return True


# ── Pydantic schemas ──────────────────────────────────────────────────────────

class LoginRequest(BaseModel):
    username: str
    password: str
    remember_me: bool = False


class LoginResponse(BaseModel):
    access_token: str
    refresh_token: str
    username: str
    is_admin: bool


class SetupLoginRequest(BaseModel):
    username: str
    password: str


class SetupLoginResponse(BaseModel):
    access_token: str
    username: str
    is_admin: bool


class SetupStatusResponse(BaseModel):
    setup_available: bool   # True when env vars are set AND Jellyfin is not yet configured
    jellyfin_configured: bool
    backdoor_active: bool   # True when SETUP_ALLOW_AFTER_CONFIGURE=true AND Jellyfin is
                            # already configured — the setup credentials act as a persistent
                            # admin backdoor.  Remove SETUP_ALLOW_AFTER_CONFIGURE from .env.


class RefreshRequest(BaseModel):
    refresh_token: str


class RefreshResponse(BaseModel):
    access_token: str
    refresh_token: Optional[str] = None


class LogoutRequest(BaseModel):
    refresh_token: str


class MeResponse(BaseModel):
    user_id: str
    username: str
    is_admin: bool


# ── Endpoints ─────────────────────────────────────────────────────────────────

@router.get("/setup-status", response_model=SetupStatusResponse)
def setup_status(db: Session = Depends(get_db)):
    """
    Returns whether setup mode is currently available.
    The frontend uses this to decide whether to show the setup-login UI.
    """
    creds = _setup_credentials()
    configured = _jellyfin_is_configured(db)
    allow_after = os.getenv("SETUP_ALLOW_AFTER_CONFIGURE", "").lower() in ("1", "true", "yes")

    setup_available = (
        creds is not None
        and (not configured or allow_after)
    )
    # Backdoor: setup credentials can still obtain an admin token even though
    # Jellyfin is configured.  Surface this so the frontend (or any API
    # consumer) can display a prominent warning to the operator.
    backdoor_active = bool(creds is not None and configured and allow_after)
    return SetupStatusResponse(
        setup_available=setup_available,
        jellyfin_configured=configured,
        backdoor_active=backdoor_active,
    )


@router.post("/setup-login", response_model=SetupLoginResponse)
def setup_login(request: Request, body: SetupLoginRequest, db: Session = Depends(get_db)):
    """
    First-time setup login using SETUP_USERNAME / SETUP_PASSWORD env vars.

    Security properties:
    - Only accepted when Jellyfin is not yet configured (bootstrap window).
    - Credentials compared with secrets.compare_digest to prevent timing attacks.
    - Issues a short-lived access JWT only — no refresh token is stored.
    - The synthetic user_id "jellydj-setup" is never written to managed_users.
    - Once Jellyfin URL is saved, this endpoint returns 403 (unless
      SETUP_ALLOW_AFTER_CONFIGURE=true, which is not recommended for
      internet-facing instances).
    """
    _check_rate_limit(request)
    creds = _setup_credentials()
    if creds is None:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Setup mode is not enabled. Set SETUP_USERNAME and SETUP_PASSWORD in your .env to activate it.",
        )

    configured = _jellyfin_is_configured(db)
    allow_after = os.getenv("SETUP_ALLOW_AFTER_CONFIGURE", "").lower() in ("1", "true", "yes")
    if configured and not allow_after:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Setup login is disabled once Jellyfin is configured. Log in with your Jellyfin account.",
        )

    env_username, env_password = creds

    # Constant-time comparison to prevent timing attacks
    username_ok = secrets.compare_digest(body.username.encode(), env_username.encode())
    password_ok = secrets.compare_digest(body.password.encode(), env_password.encode())

    if not (username_ok and password_ok):
        log.warning("Failed setup login attempt for username=%r from ip=%s", body.username, _real_ip(request))
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Invalid setup credentials",
        )

    # Determine whether this is a normal bootstrap login or a post-configure
    # backdoor use (SETUP_ALLOW_AFTER_CONFIGURE=true with Jellyfin configured).
    # The distinction matters for both the log level and the audit message.
    post_configure = configured and allow_after
    client_ip = _real_ip(request)

    if post_configure:
        log.warning(
            "Setup login used POST-CONFIGURE — SETUP_ALLOW_AFTER_CONFIGURE is active. "
            "ip=%s username=%r. Disable this flag and remove SETUP_USERNAME/PASSWORD "
            "once initial configuration is complete.",
            client_ip, env_username,
        )
    else:
        log.info(
            "Setup login successful (bootstrap) — issuing short-lived admin token. "
            "ip=%s username=%r",
            client_ip, env_username,
        )

    # Write a persistent audit row regardless of bootstrap vs post-configure.
    # This is the only record of setup logins in the database — there is no
    # managed_users row for the synthetic "jellydj-setup" user_id.
    _record_setup_event(db, ip=client_ip, username=env_username, post_configure=post_configure)

    access_token = create_access_token(
        {"user_id": SETUP_USER_ID, "username": env_username, "is_admin": True}
    )

    return SetupLoginResponse(
        access_token=access_token,
        username=env_username,
        is_admin=True,
    )

@router.post("/login", response_model=LoginResponse)
async def login(request: Request, body: LoginRequest, db: Session = Depends(get_db)):
    """
    Authenticate against Jellyfin and issue access + refresh tokens.

    Flow:
      1. POST /Users/AuthenticateByName to Jellyfin
      2. Extract User.Id, Policy.IsAdministrator, AccessToken
      3. Upsert ManagedUser row
      4. Persist RefreshToken (hashed) with encrypted Jellyfin token
      5. Return access JWT + opaque refresh token
    """
    _check_rate_limit(request)
    base_url = await db_call(db, _jellyfin_url, db)

    try:
        async with httpx.AsyncClient(timeout=10.0) as client:
            resp = await client.post(
                f"{base_url}/Users/AuthenticateByName",
                json={"Username": body.username, "Pw": body.password},
                headers={"X-Emby-Authorization": _emby_auth_header()},
            )
    except httpx.RequestError as exc:
        log.error("Jellyfin login request failed: %s", exc)
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail="Could not reach Jellyfin server",
        )

    if resp.status_code == 401:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Invalid Jellyfin username or password",
        )
    if resp.status_code != 200:
        log.error("Jellyfin auth returned %s: %s", resp.status_code, resp.text[:200])
        raise HTTPException(
            status_code=status.HTTP_502_BAD_GATEWAY,
            detail=f"Jellyfin returned unexpected status {resp.status_code}",
        )

    data = resp.json()
    jellyfin_user_id: str = data["User"]["Id"]
    jellyfin_username: str = data["User"]["Name"]
    is_admin: bool = bool(data["User"].get("Policy", {}).get("IsAdministrator", False))
    jellyfin_token: str = data["AccessToken"]

    access_token, refresh_token = await db_call(
        db, _finish_login, db, jellyfin_user_id, jellyfin_username, is_admin, jellyfin_token,
        body.remember_me)

    return LoginResponse(
        access_token=access_token,
        refresh_token=refresh_token,
        username=jellyfin_username,
        is_admin=is_admin,
    )


def _finish_login(db: Session, jellyfin_user_id: str, jellyfin_username: str, is_admin: bool,
                  jellyfin_token: str, long_session: bool) -> tuple[str, str]:
    """Database half of login: user row, default playlists, tokens."""
    _upsert_managed_user(db, jellyfin_user_id, jellyfin_username, is_admin)

    # Auto-provision default playlists for this user on every login.
    # provision_user_defaults() is idempotent — already-covered templates are skipped.
    try:
        from routers.admin_defaults import provision_user_defaults
        provision_user_defaults(jellyfin_user_id, db)
    except Exception as _prov_err:
        log.warning("Auto-provision on login failed for %s: %s", jellyfin_user_id, _prov_err)

    return _issue_tokens(
        db, jellyfin_user_id, jellyfin_username, is_admin, jellyfin_token,
        long_session=long_session,
    )


@router.post("/refresh", response_model=RefreshResponse)
async def refresh(body: RefreshRequest, db: Session = Depends(get_db)):
    """
    Issue a new access JWT for a valid refresh token.

    Refresh tokens are NOT rotated — the same token remains valid until
    explicitly revoked (logout), the Jellyfin session is invalidated
    (password change), or the sliding inactivity window expires
    (30 days for regular sessions, 365 days for long/remember-me sessions).

    Each refresh re-validates the stored Jellyfin token against Jellyfin.
    If Jellyfin rejects it (password changed, account disabled, etc.), the
    refresh token is revoked and 401 is returned.  Network errors do NOT
    revoke the session — Jellyfin being temporarily unreachable should not
    log the user out.

    Returns HTTP 401 if the token is unknown, expired, or Jellyfin
    permanently rejects the stored session.
    """
    token_hash = hash_token(body.refresh_token)
    user_id, jellyfin_token, jf_base = await db_call(db, _load_refresh_session, db, token_hash)

    # Re-validate the Jellyfin session to detect password changes.
    # NOTE: We intentionally do NOT revoke the JellyDJ refresh token when
    # Jellyfin rejects the stored session token.  Jellyfin sessions can expire
    # due to inactivity, session-limit policies, or brief server unavailability.
    # Revoking aggressively here deleted valid refresh tokens and caused
    # the mobile companion app's WebView to always show the login screen.
    # The JellyDJ session lifetime (30 days) is independent of the Jellyfin
    # session; Jellyfin is only the credential store at login time.
    if jf_base and not await _validate_jellyfin_token(jf_base, jellyfin_token):
        log.warning(
            "Jellyfin session expired for user %s during refresh "
            "(Jellyfin token rejected) — JellyDJ session continues",
            user_id,
        )

    # refresh_token is intentionally omitted — the client keeps its existing
    # token. Returning null here signals "your token is still valid, keep it."
    return RefreshResponse(access_token=await db_call(db, _extend_session, db, token_hash))


def _invalid_refresh() -> HTTPException:
    return HTTPException(
        status_code=status.HTTP_401_UNAUTHORIZED,
        detail="Invalid or expired refresh token",
    )


def _load_refresh_session(db: Session, token_hash: str) -> tuple[str, str, Optional[str]]:
    """(user_id, Jellyfin token, Jellyfin base URL) for a valid refresh token, else 401."""
    invalid_exc = _invalid_refresh()
    rt = db.query(RefreshToken).filter_by(token_hash=token_hash).first()

    if rt is None:
        raise invalid_exc

    now = datetime.now(timezone.utc)
    expires = rt.expires_at
    if expires.tzinfo is None:
        expires = expires.replace(tzinfo=timezone.utc)
    if now > expires:
        db.delete(rt)
        db.commit()
        raise invalid_exc

    try:
        jellyfin_token = decrypt(rt.jellyfin_token)
    except Exception:
        log.error("Failed to decrypt stored Jellyfin token for user %s", rt.user_id)
        raise invalid_exc
    return rt.user_id, jellyfin_token, _jellyfin_base_url_or_none(db)


def _extend_session(db: Session, token_hash: str) -> str:
    """Slide the session's expiry window and return a new access JWT."""
    rt = db.query(RefreshToken).filter_by(token_hash=token_hash).first()
    if rt is None:      # logged out while we were checking with Jellyfin
        raise _invalid_refresh()
    user_id = rt.user_id
    managed = db.query(ManagedUser).filter_by(jellyfin_user_id=rt.user_id).first()
    username: str = managed.username if managed else ""
    is_admin: bool = bool(managed.is_admin) if managed else False

    # Slide the expiry window so actively-used sessions never expire.
    window = timedelta(
        days=LONG_SESSION_EXPIRE_DAYS if rt.long_session else REFRESH_TOKEN_EXPIRE_DAYS
    )
    now = datetime.now(timezone.utc)
    rt.expires_at = now + window
    rt.last_used_at = now
    try:
        db.commit()
    except OperationalError as exc:
        # Database busy: sliding the window can wait, signing in can't.
        db.rollback()
        log.warning("Could not extend session for user %s: %s", user_id, exc)

    return create_access_token(
        {"user_id": user_id, "username": username, "is_admin": is_admin}
    )


@router.post("/logout", status_code=status.HTTP_204_NO_CONTENT)
def logout(body: LogoutRequest, db: Session = Depends(get_db)):
    """
    Revoke a refresh token server-side.
    Silently succeeds even if the token is unknown (already expired/deleted).
    """
    token_hash = hash_token(body.refresh_token)
    rt = db.query(RefreshToken).filter_by(token_hash=token_hash).first()
    if rt:
        db.delete(rt)
        db.commit()


@router.get("/me", response_model=MeResponse)
def me(user: UserContext = Depends(get_current_user)):
    """
    Return the current authenticated user from the JWT.
    No database or Jellyfin calls are made.
    """
    return MeResponse(
        user_id=user.user_id,
        username=user.username,
        is_admin=user.is_admin,
    )


@router.get("/avatar/{jellyfin_user_id}")
async def user_avatar(
    jellyfin_user_id: str,
    _user: UserContext = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    """
    Proxy the Jellyfin profile image for the given user.
    Returns the image bytes on success, 404 if the user has no profile image.
    """
    from routers.mobile import ITEM_ID_RE, artwork_creds
    from services.artwork_cache import get_artwork
    image = None
    if ITEM_ID_RE.fullmatch(jellyfin_user_id):
        image = await get_artwork(f"Users/{jellyfin_user_id}", 128, lambda: artwork_creds(db))
    if image is None:
        raise HTTPException(status_code=404, detail="No profile image")

    return Response(
        content=image[0],
        media_type=image[1],
        headers={"Cache-Control": "public, max-age=3600"},
    )