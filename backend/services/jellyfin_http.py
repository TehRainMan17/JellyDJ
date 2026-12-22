"""
Shared async plumbing for request handlers that talk to Jellyfin.

JellyDJ runs one event loop, so anything that blocks it freezes every page for
everyone.  Two rules keep the handlers safe:

  * DB work goes through db_call(): it runs in a worker thread and hands the
    connection back before the handler waits on Jellyfin.  (Holding one across
    an `await` once let a page full of covers use up the pool; the next checkout
    then blocked the loop that had to run for the others to be released.)
  * Requests go through client(): building an httpx.AsyncClient loads the CA
    bundle, tens of milliseconds of blocking work per request.
"""
from __future__ import annotations

import asyncio
import weakref
from http.cookiejar import CookieJar, DefaultCookiePolicy
from typing import Callable, TypeVar

import httpx
from sqlalchemy.orm import Session
from starlette.concurrency import run_in_threadpool

T = TypeVar("T")

# One client per event loop (the app has one; each test may start its own).
_clients: "weakref.WeakKeyDictionary[asyncio.AbstractEventLoop, httpx.AsyncClient]" = \
    weakref.WeakKeyDictionary()


def client() -> httpx.AsyncClient:
    """The shared client.  Pass timeout= per request; never close it."""
    loop = asyncio.get_running_loop()
    c = _clients.get(loop)
    if c is None:
        c = httpx.AsyncClient(
            timeout=10.0,
            # Open streams count as connections, so leave plenty of room.
            limits=httpx.Limits(max_connections=200, max_keepalive_connections=20),
            # Shared between users: never keep cookies.
            cookies=CookieJar(policy=DefaultCookiePolicy(allowed_domains=[])),
        )
        _clients[loop] = c
    return c


async def db_call(db: Session, fn: Callable[..., T], *args) -> T:
    """Run fn(*args) in a worker thread, then release db's connection.

    Return plain values rather than ORM rows: rows are detached afterwards.
    """
    def work() -> T:
        try:
            return fn(*args)
        finally:
            db.close()     # returns the connection; the session stays usable
    return await run_in_threadpool(work)
