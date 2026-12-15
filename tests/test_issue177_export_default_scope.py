"""Issue #177: the default export must be the calendar's default scope.

The default calendar view (「只看自选」 off) is defined as **system universe ∪
the caller's watchlist** (Issue #72): `/api/earnings` merges the caller's
watchlist into the universe, and the SPA badges those rows as ``badge-mine``.
`/api/export` only read the system universe, so a watchlist symbol outside it
(production: GOOGL) was on screen but missing from the downloaded CSV/JSON.

Pinned here:

* default `/api/earnings` and default `/api/export` (JSON and CSV) carry the
  same ``(symbol, market, report_date, report_type)`` set;
* a watchlist symbol outside the universe (GOOGL) is in both;
* watchlist symbols already in the universe are not repeated, and the
  universe keeps a stable order;
* `watchlistOnly=true` still exports only the caller's own symbols;
* an empty watchlist or an unservable stored row never breaks the default
  export (universe stays, bad row skipped).
"""
from __future__ import annotations

import csv
import io
import sys
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
if str(ROOT / "tests") not in sys.path:
    sys.path.insert(0, str(ROOT / "tests"))

from app.main import app  # noqa: E402
from app import db, universe, earnings as earnings_mod  # noqa: E402
from app.auth import get_current_user  # noqa: E402
from app.routers import api as api_mod  # noqa: E402
from app.watchlist.base import WatchlistSource  # noqa: E402

UNIVERSE_US = ["AAPL", "MSFT"]
UNIVERSE_HK = ["0700.HK"]
GOOGL = {"symbol": "GOOGL", "market": "US"}


class _World:
    def __init__(self, watchlist):
        self.watchlist = [dict(r) for r in watchlist]
        self.statements: list[tuple[str, object]] = []
        self.calls: list[dict] = []

    def watchlist_reads(self):
        return [(sql, params) for sql, params in self.statements if "FROM watchlist" in sql]


class _Cursor:
    def __init__(self, world: _World):
        self.world = world
        self._rows: list[dict] = []
        self.rowcount = 0

    def execute(self, sql, params=None):
        norm = " ".join(str(sql).split())
        self.world.statements.append((norm, params))
        self._rows = [dict(r) for r in self.world.watchlist] if "FROM watchlist" in norm else []
        self.rowcount = len(self._rows)

    def fetchall(self):
        return list(self._rows)

    def fetchone(self):
        return {"id": 7, "portal_user_id": 7, "email": "t@t.com", "name": "T",
                "ical_token": "tok-abc"}

    def __enter__(self):
        return self

    def __exit__(self, *a):
        return False


class _Conn:
    def __init__(self, world: _World):
        self.world = world

    def cursor(self, **kw):
        return _Cursor(self.world)

    def __enter__(self):
        return _Cursor(self.world)

    def __exit__(self, *a):
        return False


class _FakeSource(WatchlistSource):
    def fetch_symbols(self):
        return ["AAPL.US", "MSFT.US", "0700.HK"]


@pytest.fixture
def world(monkeypatch):
    w = _World([GOOGL, {"symbol": "AAPL", "market": "US"}, {"symbol": "0700", "market": "HK"}])
    monkeypatch.setattr(db, "db_cursor", lambda: _Conn(w))
    monkeypatch.setattr(
        universe, "_universe",
        universe.SymbolUniverse(source_factory=lambda: _FakeSource()),
    )

    calls: list[dict] = []

    def fake_fetch(symbols=None, markets=None, start=None, end=None):
        calls.append({"symbols": list(symbols or []), "markets": list(markets or []),
                      "start": str(start), "end": str(end)})
        rows = []
        for i, sym in enumerate(symbols or []):
            market = "HK" if sym.endswith(".HK") else "US"
            rows.append({
                "id": i + 1,
                "symbol": sym, "market": market, "company_name": sym,
                "report_date": str(end), "report_type": "Q", "eps_estimate": 1.0,
            })
        return rows

    monkeypatch.setattr(earnings_mod, "fetch_earnings_from_db", fake_fetch)
    w.calls = calls
    api_mod._earnings_cache.invalidate()
    return w


@pytest.fixture
def client():
    app.dependency_overrides = {}
    app.dependency_overrides[get_current_user] = lambda: {
        "id": 7, "email": "t@t.com", "name": "T", "role": "admin",
    }
    yield TestClient(app, raise_server_exceptions=False)
    app.dependency_overrides = {}


def _row_keys(rows):
    return {(r["symbol"], r["market"], str(r["report_date"]), r["report_type"]) for r in rows}


def _csv_rows(resp):
    text = resp.content.decode("utf-8-sig")
    return list(csv.DictReader(io.StringIO(text)))


def test_default_earnings_and_default_export_json_have_the_same_rows(client, world):
    range_qs = "start=2027-01-01&end=2027-03-31"
    earnings_resp = client.get(f"/api/earnings?{range_qs}")
    export_resp = client.get(f"/api/export?{range_qs}&format=json")
    assert earnings_resp.status_code == 200
    assert export_resp.status_code == 200

    screen = _row_keys(earnings_resp.json())
    exported = _row_keys(export_resp.json())
    assert screen == exported
    assert ("GOOGL", "US", "2027-03-31", "Q") in screen
    assert [r["symbol"] for r in export_resp.json()] == ["AAPL", "MSFT", "0700.HK", "GOOGL"]


def test_default_export_csv_carries_the_universe_outside_symbol(client, world):
    resp = client.get("/api/export?start=2027-01-01&end=2027-03-31&format=csv")
    assert resp.status_code == 200
    assert [r["symbol"] for r in _csv_rows(resp)] == ["AAPL", "MSFT", "0700.HK", "GOOGL"]


def test_default_scope_reads_watchlist_once_and_does_not_duplicate_universe_symbols(client, world):
    resp = client.get("/api/export?start=2027-01-01&end=2027-03-31&format=json")
    assert resp.status_code == 200
    assert world.calls == [{
        "symbols": ["AAPL", "MSFT", "0700.HK", "GOOGL"],
        "markets": ["US", "HK"],
        "start": "2027-01-01", "end": "2027-03-31",
    }]
    reads = world.watchlist_reads()
    assert len(reads) == 1 and reads[0][1] == (7,)


def test_watchlist_only_still_exports_only_my_symbols(client, world):
    resp = client.get(
        "/api/export?start=2027-01-01&end=2027-03-31&format=json&watchlistOnly=true")
    assert resp.status_code == 200
    assert [r["symbol"] for r in resp.json()] == ["GOOGL", "AAPL", "0700.HK"]
    assert world.calls[0]["symbols"] == ["GOOGL", "AAPL", "0700.HK"]
    assert "MSFT" not in resp.text


def test_an_empty_watchlist_keeps_the_default_export_on_the_universe(client, world):
    world.watchlist = []
    resp = client.get("/api/export?start=2027-01-01&end=2027-03-31&format=json")
    assert resp.status_code == 200
    assert [r["symbol"] for r in resp.json()] == ["AAPL", "MSFT", "0700.HK"]


def test_an_unservable_watchlist_row_is_skipped_in_the_default_export(client, world):
    world.watchlist = [{"symbol": "", "market": "US"}, GOOGL]
    resp = client.get("/api/export?start=2027-01-01&end=2027-03-31&format=json")
    assert resp.status_code == 200
    assert [r["symbol"] for r in resp.json()] == ["AAPL", "MSFT", "0700.HK", "GOOGL"]
