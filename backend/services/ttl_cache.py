"""Tiny in-memory cache for Jellyfin answers that are asked for again and again."""
from __future__ import annotations

import time
from typing import Any, Awaitable, Callable, Hashable


class TTLCache:
    def __init__(self, ttl: float, max_items: int = 500):
        self.ttl = ttl
        self.max_items = max_items
        self._data: dict[Hashable, tuple[float, Any]] = {}

    async def get(self, key: Hashable, load: Callable[[], Awaitable[Any]]) -> Any:
        """Cached value, or await load().  Exceptions propagate and are not cached."""
        hit = self._data.get(key)
        if hit and hit[0] > time.monotonic():
            return hit[1]
        value = await load()
        if len(self._data) >= self.max_items:
            self._data.clear()
        self._data[key] = (time.monotonic() + self.ttl, value)
        return value

    def clear(self) -> None:
        self._data.clear()
