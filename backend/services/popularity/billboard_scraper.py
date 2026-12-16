"""
Billboard Hot 100 scraper — in-house replacement for the billboard.py library.

Why this exists
---------------
Billboard has no public API. JellyDJ used the third-party `billboard.py`
package, which scrapes billboard.com. In late 2026 Billboard changed the chart
row markup, and billboard.py reads each row's stats ("last week", "peak",
"weeks on chart") by *column position*, so every fetch died with
`BillboardParseException: Failed to parse metadata value: last`. The library
is unmaintained, so we parse the page ourselves.

Robustness strategy
-------------------
- Title/artist come from the row's `h3` heading and the span after it.
- Stats are found by their visible *labels* ("LW", "PEAK", "WEEKS ON CHART")
  in the row text instead of by column index, so reordering or adding columns
  does not break parsing.
- The fetched chart is cached in-process for CACHE_TTL_SECONDS so callers that
  ask per-artist (get_artist_chart_presence) don't hit billboard.com once per
  artist.

Public API
----------
    fetch_hot100(force=False) -> BillboardChart   (raises BillboardFetchError)
    parse_chart_html(html)    -> BillboardChart   (pure, used by tests)
"""
from __future__ import annotations

import logging
import re
import threading
import time
from dataclasses import dataclass, field
from typing import Optional

log = logging.getLogger(__name__)

HOT_100_URL = "https://www.billboard.com/charts/hot-100/"
CACHE_TTL_SECONDS = 3600
REQUEST_TIMEOUT = 20.0

# Billboard serves the full chart to ordinary browsers; a generic desktop UA
# avoids the stripped-down response some sites give to unknown clients.
_HEADERS = {
    "User-Agent": (
        "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
        "(KHTML, like Gecko) Chrome/131.0 Safari/537.36"
    ),
    "Accept": "text/html,application/xhtml+xml",
    "Accept-Language": "en-US,en;q=0.9",
}

_ROW_SELECTOR = "ul.o-chart-results-list-row"
_LW_RE = re.compile(r"\bLW\s+(\d+|-|NEW|RE-?ENTRY)\b", re.IGNORECASE)
_PEAK_RE = re.compile(r"\bPEAK\s+(\d+)\b", re.IGNORECASE)
_WEEKS_RE = re.compile(r"\bWEEKS ON CHART\s+(\d+)\b", re.IGNORECASE)


class BillboardFetchError(Exception):
    """Billboard could not be fetched or the page could not be parsed."""


@dataclass
class BillboardEntry:
    rank: int
    title: str
    artist: str
    last_pos: Optional[int] = None   # None = new / re-entry
    peak_pos: Optional[int] = None
    weeks: Optional[int] = None


@dataclass
class BillboardChart:
    date: Optional[str]
    entries: list[BillboardEntry] = field(default_factory=list)

    def __len__(self) -> int:
        return len(self.entries)

    def __iter__(self):
        return iter(self.entries)

    def __getitem__(self, idx):
        return self.entries[idx]


def _clean(text: str) -> str:
    return " ".join(text.split())


def _int_or_none(m: Optional[re.Match]) -> Optional[int]:
    if not m:
        return None
    try:
        return int(m.group(1))
    except ValueError:
        return None  # "-", "NEW", "RE-ENTRY"


def parse_chart_html(html: str) -> BillboardChart:
    """Parse a billboard.com chart page. Raises BillboardFetchError if no rows."""
    from bs4 import BeautifulSoup

    soup = BeautifulSoup(html, "html.parser")

    date_el = soup.select_one("#chart-date-picker")
    chart_date = date_el.get("data-date") if date_el else None

    entries: list[BillboardEntry] = []
    for idx, row in enumerate(soup.select(_ROW_SELECTOR), start=1):
        heading = row.select_one("h3")
        if not heading:
            continue
        title = _clean(heading.get_text(" "))
        artist_el = heading.find_next_sibling("span")
        artist = _clean(artist_el.get_text(" ")) if artist_el else ""
        if not title:
            continue

        # Rank: first list item holds the position number. Fall back to row
        # order if the markup changes.
        rank = idx
        first_li = row.select_one("li")
        if first_li:
            digits = re.match(r"\s*(\d+)", first_li.get_text(" "))
            if digits:
                rank = int(digits.group(1))

        text = _clean(row.get_text(" "))
        entries.append(BillboardEntry(
            rank=rank,
            title=title,
            artist=artist,
            last_pos=_int_or_none(_LW_RE.search(text)),
            peak_pos=_int_or_none(_PEAK_RE.search(text)),
            weeks=_int_or_none(_WEEKS_RE.search(text)),
        ))

    if not entries:
        raise BillboardFetchError(
            "Billboard page loaded but no chart rows were found — "
            "billboard.com layout may have changed"
        )
    entries.sort(key=lambda e: e.rank)
    return BillboardChart(date=chart_date, entries=entries)


_cache_lock = threading.Lock()
_cache: dict = {"chart": None, "at": 0.0}


def fetch_hot100(force: bool = False) -> BillboardChart:
    """Fetch and parse the current Hot 100, using a 1-hour in-process cache."""
    with _cache_lock:
        cached = _cache["chart"]
        if cached is not None and not force and time.time() - _cache["at"] < CACHE_TTL_SECONDS:
            return cached

    import httpx
    try:
        with httpx.Client(timeout=REQUEST_TIMEOUT, follow_redirects=True, headers=_HEADERS) as client:
            resp = client.get(HOT_100_URL)
    except httpx.HTTPError as e:
        raise BillboardFetchError(f"Could not reach billboard.com: {e}") from e
    if resp.status_code != 200:
        raise BillboardFetchError(f"billboard.com returned HTTP {resp.status_code}")

    chart = parse_chart_html(resp.text)
    with _cache_lock:
        _cache["chart"] = chart
        _cache["at"] = time.time()
    return chart


def clear_cache() -> None:
    with _cache_lock:
        _cache["chart"] = None
        _cache["at"] = 0.0
