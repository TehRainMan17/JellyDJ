"""
Tests for services/popularity/billboard_scraper.py — the in-house Hot 100 parser
that replaced billboard.py after billboard.com's 2026 markup change.

The fixture HTML mirrors the real row structure observed on billboard.com
(Dec 2026): rank in the first <li>, title in an <h3>, artist in the following
<span>, and stats rendered as labelled text ("LW 1 PEAK 1 WEEKS ON CHART 85"),
repeated for desktop and mobile layouts.

Covers:
  - parse_chart_html(): rank/title/artist, LW/PEAK/WEEKS by label, new entries
    ("LW -") → last_pos None, chart date from #chart-date-picker, rows sorted
    by rank, whitespace collapsed, empty page raises BillboardFetchError
  - stats parsing survives column reordering (the exact failure of billboard.py)
  - fetch_hot100(): caches results, force=True bypasses cache, HTTP errors and
    non-200 responses raise BillboardFetchError
  - BillboardAdapter: trending tracks scored rank 1 → 100, chart presence sums
    matching artist entries, failures degrade to [] / 0.0

Run with: docker exec jellydj-backend python -m pytest tests/test_billboard_scraper.py -v
"""
import sys
import os
sys.path.insert(0, os.path.dirname(os.path.dirname(__file__)))

import pytest

from services.popularity import billboard_scraper as bs
from services.popularity.billboard_scraper import (
    BillboardFetchError, parse_chart_html, fetch_hot100,
)


def _row(rank, title, artist, lw, peak, weeks, stats_first=False):
    stats = (f'<li><div>LW</div><span>{lw}</span></li>'
             f'<li><div>PEAK</div><span>{peak}</span></li>'
             f'<li><div>WEEKS ON CHART</div><span>{weeks}</span></li>')
    heading = (f'<li class="lrv-u-width-100p"><ul><li>'
               f'<h3 id="title-of-a-story" class="c-title">\n\t\t{title}\n\t</h3>'
               f'<span class="c-label">\n\t{artist}\n</span></li></ul></li>')
    body = (stats + heading) if stats_first else (heading + stats)
    return (f'<div class="o-chart-results-list-row-container">'
            f'<ul class="o-chart-results-list-row">'
            f'<li class="o-chart-results-list__item"><span class="c-label">{rank}</span></li>'
            f'<li class="o-chart-results-list__item"><img src="x.jpg"/></li>'
            f'{body}'
            f'<li class="u-hidden@tablet">LW {lw} PEAK {peak} WEEKS ON CHART {weeks}</li>'
            f'</ul></div>')


def _page(rows, date="2026-12-19"):
    picker = f'<div id="chart-date-picker" data-date="{date}"></div>' if date else ""
    return f"<html><body>{picker}{''.join(rows)}</body></html>"


SAMPLE = _page([
    _row(2, "Last Christmas", "Wham!", 3, 2, 60),
    _row(1, "All I Want For Christmas Is You", "Mariah Carey", 1, 1, 85),
    _row(3, "Brand New Song", "Some Artist Featuring Other", "-", 3, 1),
])


# ── parse_chart_html ─────────────────────────────────────────────────────────

class TestParse:
    def test_parses_all_rows_sorted_by_rank(self):
        chart = parse_chart_html(SAMPLE)
        assert len(chart) == 3
        assert [e.rank for e in chart] == [1, 2, 3]

    def test_title_and_artist_whitespace_collapsed(self):
        e = parse_chart_html(SAMPLE)[0]
        assert e.title == "All I Want For Christmas Is You"
        assert e.artist == "Mariah Carey"

    def test_stats_by_label(self):
        e = parse_chart_html(SAMPLE)[1]
        assert (e.last_pos, e.peak_pos, e.weeks) == (3, 2, 60)

    def test_new_entry_has_no_last_position(self):
        e = parse_chart_html(SAMPLE)[2]
        assert e.last_pos is None
        assert e.peak_pos == 3
        assert e.weeks == 1

    def test_chart_date(self):
        assert parse_chart_html(SAMPLE).date == "2026-12-19"

    def test_missing_date_is_none(self):
        chart = parse_chart_html(_page([_row(1, "A", "B", 1, 1, 1)], date=None))
        assert chart.date is None
        assert len(chart) == 1

    def test_column_reordering_does_not_break_stats(self):
        """billboard.py died when columns moved; label matching must not."""
        chart = parse_chart_html(_page([_row(1, "Song", "Artist", 4, 2, 9, stats_first=True)]))
        e = chart[0]
        assert (e.title, e.artist, e.last_pos, e.peak_pos, e.weeks) == ("Song", "Artist", 4, 2, 9)

    def test_empty_page_raises(self):
        with pytest.raises(BillboardFetchError):
            parse_chart_html("<html><body>Access denied</body></html>")

    def test_row_without_heading_skipped(self):
        html = _page([_row(1, "A", "B", 1, 1, 1),
                      '<ul class="o-chart-results-list-row"><li>2</li></ul>'])
        assert len(parse_chart_html(html)) == 1


# ── fetch_hot100 ─────────────────────────────────────────────────────────────

class _Resp:
    def __init__(self, status, text=""):
        self.status_code = status
        self.text = text


class _FakeClient:
    calls = 0
    response = None
    exc = None

    def __init__(self, *a, **kw):
        pass

    def __enter__(self):
        return self

    def __exit__(self, *a):
        return False

    def get(self, url):
        _FakeClient.calls += 1
        if _FakeClient.exc:
            raise _FakeClient.exc
        return _FakeClient.response


@pytest.fixture
def fake_http(monkeypatch):
    import httpx
    bs.clear_cache()
    _FakeClient.calls = 0
    _FakeClient.response = _Resp(200, SAMPLE)
    _FakeClient.exc = None
    monkeypatch.setattr(httpx, "Client", _FakeClient)
    yield _FakeClient
    bs.clear_cache()


class TestFetch:
    def test_fetch_parses(self, fake_http):
        chart = fetch_hot100()
        assert chart[0].artist == "Mariah Carey"

    def test_cached_between_calls(self, fake_http):
        fetch_hot100()
        fetch_hot100()
        assert fake_http.calls == 1

    def test_force_bypasses_cache(self, fake_http):
        fetch_hot100()
        fetch_hot100(force=True)
        assert fake_http.calls == 2

    def test_non_200_raises(self, fake_http):
        fake_http.response = _Resp(403, "blocked")
        with pytest.raises(BillboardFetchError, match="403"):
            fetch_hot100()

    def test_network_error_raises(self, fake_http):
        import httpx
        fake_http.exc = httpx.ConnectError("boom")
        with pytest.raises(BillboardFetchError, match="reach"):
            fetch_hot100()

    def test_failed_fetch_not_cached(self, fake_http):
        fake_http.response = _Resp(500)
        with pytest.raises(BillboardFetchError):
            fetch_hot100()
        fake_http.response = _Resp(200, SAMPLE)
        assert len(fetch_hot100()) == 3


# ── BillboardAdapter ─────────────────────────────────────────────────────────

class TestAdapter:
    def test_trending_scores(self, fake_http):
        from services.popularity.billboard_adapter import BillboardAdapter
        tracks = BillboardAdapter().get_trending_tracks(limit=2)
        assert [t.rank for t in tracks] == [1, 2]
        assert tracks[0].score == 100.0
        assert tracks[1].score == 99.0
        assert all(t.source == "billboard" for t in tracks)

    def test_chart_presence(self, fake_http):
        from services.popularity.billboard_adapter import BillboardAdapter
        a = BillboardAdapter()
        assert a.get_artist_chart_presence("mariah carey") == 100.0
        assert a.get_artist_chart_presence("Nobody") == 0.0
        assert fake_http.calls == 1  # cached across per-artist calls

    def test_failure_degrades_gracefully(self, fake_http):
        from services.popularity.billboard_adapter import BillboardAdapter
        fake_http.response = _Resp(503)
        a = BillboardAdapter()
        assert a.get_trending_tracks() == []
        assert a.get_artist_chart_presence("Mariah Carey") == 0.0
