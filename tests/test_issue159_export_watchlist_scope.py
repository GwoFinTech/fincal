"""Issue #159: `/api/export` must follow 「只看自选」, not the whole universe.

The calendar has two scopes — the default universe plus the caller's own
symbols, and 「只看自选」 which keeps only the caller's 18 symbols — but the
export path had none: ``GET /api/export`` always read ``popular_stocks()``.
With the toggle on the screen showed 9 rows for a month while the downloaded
file held 53, 44 of them other people's tickers, and ``watchlistOnly=true`` was
silently ignored by the endpoint (200 + the same 53 rows).

Pinned here:

* default export still reads the universe, byte-for-byte the same body;
* ``watchlistOnly=true`` reads the same watchlist as ``/api/earnings``;
* an empty watchlist exports the header-only file, never the universe;
* an unparsable value is a 422, not another silent universe download;
* the SPA's request string carries the scope, and the toast says which one.
"""
from __future__ import annotations

import csv
import io
import json
import os
import shutil
import subprocess
import sys
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
if str(ROOT / "tests") not in sys.path:
    sys.path.insert(0, str(ROOT / "tests"))

import frontend_contract as fc  # noqa: E402
from app.main import app  # noqa: E402
from app import db, universe, earnings as earnings_mod  # noqa: E402
from app.auth import get_current_user  # noqa: E402
from app.watchlist.base import WatchlistSource  # noqa: E402

APP_JS = fc.APP_JS
INDEX_HTML = fc.INDEX_HTML
VENDOR_VUE = ROOT / "app" / "static" / "assets" / "vendor" / "vue.global.prod.js"

WATCHLIST_ROWS = [
    {"symbol": "AAPL", "market": "US"},
    {"symbol": "0700", "market": "HK"},
]


class _World:
    """The little bit of database these endpoints touch, plus a query log."""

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
        # ensure_user(): a real row so the upsert path returns instead of raising.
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
    w = _World(WATCHLIST_ROWS)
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
            market = markets[i] if markets and i < len(markets) else "US"
            rows.append({
                "symbol": sym, "market": market, "company_name": sym,
                "report_date": str(end), "report_type": "Q", "eps_estimate": 1.0,
            })
        return rows

    monkeypatch.setattr(earnings_mod, "fetch_earnings_from_db", fake_fetch)
    w.calls = calls
    return w


@pytest.fixture
def client():
    app.dependency_overrides = {}
    app.dependency_overrides[get_current_user] = lambda: {
        "id": 7, "email": "t@t.com", "name": "T", "role": "admin",
    }
    yield TestClient(app, raise_server_exceptions=False)
    app.dependency_overrides = {}


def _csv_rows(resp) -> list[dict]:
    text = resp.content.decode("utf-8-sig")
    return list(csv.DictReader(io.StringIO(text)))


def _csv_header(resp) -> list[str]:
    text = resp.content.decode("utf-8-sig")
    return next(csv.reader(io.StringIO(text)))


# ── 后端：作用域 ────────────────────────────────────────────────────────

def test_default_export_reads_the_universe_plus_my_watchlist(client, world):
    """Issue #177: the default export is the calendar's default scope.

    #159 kept the default export from narrowing to the watchlist; #177 pins
    the other half of the same contract from #72: the scope is the system
    universe ∪ the caller's watchlist, so a symbol of mine outside the
    universe is on screen and in the file.
    """
    resp = client.get("/api/export?start=2026-11-01&end=2026-11-30&format=json")
    assert resp.status_code == 200
    assert world.calls == [{
        "symbols": ["AAPL", "MSFT", "0700.HK"], "markets": ["US", "HK"],
        "start": "2026-11-01", "end": "2026-11-30",
    }]
    # The caller has a watchlist; the default export merges it into the
    # universe exactly once (its symbols are already in the universe here).
    reads = world.watchlist_reads()
    assert len(reads) == 1 and reads[0][1] == (7,)
    assert [r["symbol"] for r in resp.json()] == ["AAPL", "MSFT", "0700.HK"]


def test_watchlist_scope_exports_only_my_symbols(client, world):
    resp = client.get(
        "/api/export?start=2026-11-01&end=2026-11-30&format=json&watchlistOnly=true")
    assert resp.status_code == 200
    assert world.calls == [{
        "symbols": ["AAPL", "0700.HK"], "markets": ["US", "HK"],
        "start": "2026-11-01", "end": "2026-11-30",
    }]
    body = resp.json()
    assert [r["symbol"] for r in body] == ["AAPL", "0700.HK"]
    assert "MSFT" not in resp.text
    # Same read as /api/earnings: one stored-row query for this user.
    reads = world.watchlist_reads()
    assert len(reads) == 1 and reads[0][1] == (7,)


def test_watchlist_scope_csv_has_only_my_rows(client, world):
    resp = client.get(
        "/api/export?start=2026-11-01&end=2026-11-30&format=csv&watchlistOnly=true")
    assert resp.status_code == 200
    assert resp.headers["content-type"].startswith("text/csv")
    assert [r["symbol"] for r in _csv_rows(resp)] == ["AAPL", "0700.HK"]
    # Same column set and filename as the unscoped export — scope changes rows only.
    assert "eps_estimate" in _csv_header(resp)
    assert resp.headers["content-disposition"] == (
        "attachment; filename=fincal-earnings-2026-11-01-2026-11-30.csv")


def test_an_empty_watchlist_exports_the_header_only_file(client, world):
    world.watchlist = []
    resp = client.get(
        "/api/export?start=2026-11-01&end=2026-11-30&format=csv&watchlistOnly=true")
    assert resp.status_code == 200
    assert resp.content.startswith(b"\xef\xbb\xbf"), "the CSV BOM must still be there"
    assert _csv_rows(resp) == []
    assert len(_csv_header(resp)) > 10
    # Never a universe-wide read: an empty 「我的」 is empty, not everyone's.
    assert world.calls == []


def test_an_empty_watchlist_exports_empty_json(client, world):
    world.watchlist = []
    resp = client.get(
        "/api/export?start=2026-11-01&end=2026-11-30&format=json&watchlistOnly=true")
    assert resp.status_code == 200
    assert resp.json() == []
    assert world.calls == []


def test_an_unservable_stored_row_is_skipped_not_fatal(client, world):
    world.watchlist = [{"symbol": "", "market": "US"}, {"symbol": "AAPL", "market": "US"}]
    resp = client.get(
        "/api/export?start=2026-11-01&end=2026-11-30&format=json&watchlistOnly=true")
    assert resp.status_code == 200
    assert [r["symbol"] for r in resp.json()] == ["AAPL"]


def test_an_empty_export_has_the_same_header_as_a_populated_one(client, world, monkeypatch):
    """An empty file must parse with the same columns as a full one (Issue #159)."""
    from app.routers import api as api_mod

    full_row = {name: "" for name in api_mod.EXPORT_FALLBACK_FIELDS}
    monkeypatch.setattr(earnings_mod, "fetch_earnings_from_db", lambda **kw: [dict(full_row)])
    populated = client.get("/api/export?start=2026-11-01&end=2026-11-30")
    monkeypatch.setattr(earnings_mod, "fetch_earnings_from_db", lambda **kw: [])
    empty = client.get("/api/export?start=2026-11-01&end=2026-11-30")
    assert _csv_header(populated) == list(api_mod.EXPORT_FALLBACK_FIELDS)
    assert _csv_header(empty) == _csv_header(populated)


@pytest.mark.parametrize("bad", ["maybe", "watchlist", "1.5"])
def test_an_unparsable_scope_is_rejected_instead_of_ignored(client, world, bad):
    resp = client.get(
        f"/api/export?start=2026-11-01&end=2026-11-30&format=json&watchlistOnly={bad}")
    assert resp.status_code == 422, (
        f"watchlistOnly={bad!r} returned {resp.status_code} — a typo must not "
        "silently download the whole universe")
    assert world.calls == [], "a rejected request must not read earnings at all"


def test_the_openapi_schema_declares_the_scope_as_a_boolean():
    params = {
        p["name"]: p for p in
        app.openapi()["paths"]["/api/export"]["get"].get("parameters", [])
    }
    assert "watchlistOnly" in params, "clients read the contract from the schema"
    assert params["watchlistOnly"]["schema"]["type"] == "boolean"
    assert params["watchlistOnly"]["required"] is False


# ── 前端：请求串带上屏幕的作用域 ─────────────────────────────────────────

requires_node = pytest.mark.skipif(
    not shutil.which("node") or not VENDOR_VUE.exists(),
    reason="node and the vendored Vue build are needed for the composable probe",
)

PROBE = r"""
const fs = require('fs');
const vm = require('vm');

const sandbox = {
  console, Promise, JSON, Math, Date, String, Number, Object, Array, Boolean, Intl,
  Error, TypeError, decodeURIComponent, encodeURIComponent, isNaN, parseInt, parseFloat,
  __timers: [],
};
sandbox.window = { location: { origin: 'https://fincal.test' } };
sandbox.setTimeout = (fn, ms) => { sandbox.__timers.push(ms); return sandbox.__timers.length; };
sandbox.clearTimeout = () => {};
sandbox.URL = {
  createObjectURL: () => 'blob:mock/download',
  revokeObjectURL: () => {},
};
sandbox.__clicks = [];
sandbox.document = {
  body: { appendChild() {} },
  createElement() {
    return { href: '', download: '', click() { sandbox.__clicks.push(this.download); }, remove() {} };
  },
};
vm.createContext(sandbox);
vm.runInContext(fs.readFileSync(process.env.VUE_PATH, 'utf8'), sandbox);
vm.runInContext('const { ref, computed, watch, nextTick, onMounted } = Vue;', sandbox);
vm.runInContext(Object.values(JSON.parse(process.env.APP_FUNCS)).join('\n\n'),
  sandbox, { filename: 'app-setup.js' });

const driver = `
(async () => {
  function response() {
    return {
      ok: true, status: 200,
      headers: { get: () => 'attachment; filename=fincal-earnings-2026-11-01-2026-11-30.csv' },
      blob: () => Promise.resolve({ size: 10 }),
      text: () => Promise.resolve(''),
    };
  }
  async function run(scope) {
    const calls = [];
    globalThis.fetch = async (url) => { calls.push(url); return response(); };
    const toasts = [];
    const viewMode = ref('month');
    const currentDate = ref(new Date(2026, 10, 19, 12, 0, 0));
    const watchlistOnly = ref(scope);
    const exp = useExport(viewMode, currentDate, (m) => toasts.push(m), () => {}, watchlistOnly);
    await exp.downloadExport();
    return { calls, toasts };
  }
  const out = {};
  out.off = await run(false);
  out.on = await run(true);

  // The toggle is live: flipping it after setup changes the next download.
  const calls = [];
  globalThis.fetch = async (url) => { calls.push(url); return response(); };
  const watchlistOnly = ref(false);
  const exp = useExport(ref('month'), ref(new Date(2026, 10, 19)), () => {}, () => {}, watchlistOnly);
  await exp.downloadExport();
  watchlistOnly.value = true;
  await exp.downloadExport();
  out.flip = calls;
  return out;
})()
`;

vm.runInContext(driver, sandbox, { filename: 'app-setup.js' })
  .then((out) => console.log(JSON.stringify(out)))
  .catch((error) => {
    console.error(String((error && error.stack) || error));
    process.exit(1);
  });
"""

PROBED_FUNCTIONS = ("localYmd", "exportRange", "exportFilename", "useExport")


def _run_probe() -> dict:
    js = APP_JS.read_text(encoding="utf-8")
    funcs = {name: fc.function_source(js, name) for name in PROBED_FUNCTIONS}
    env = {**os.environ, "VUE_PATH": str(VENDOR_VUE), "APP_FUNCS": json.dumps(funcs)}
    completed = subprocess.run(
        ["node", "-e", PROBE], capture_output=True, text=True, timeout=120, env=env,
    )
    assert completed.returncode == 0, completed.stderr
    return json.loads(completed.stdout.strip().splitlines()[-1])


@pytest.fixture(scope="module")
def probe() -> dict:
    return _run_probe()


@requires_node
def test_the_scope_off_request_string_is_unchanged(probe):
    assert probe["off"]["calls"] == [
        "/api/export?start=2026-11-01&end=2026-11-30&format=csv"]
    assert probe["off"]["toasts"] == ["已导出 2026-11-01 → 2026-11-30"]


@requires_node
def test_the_scope_on_request_string_carries_the_toggle(probe):
    assert probe["on"]["calls"] == [
        "/api/export?start=2026-11-01&end=2026-11-30&format=csv&watchlistOnly=true"]
    # The reader is told which scope the file has, same words as the checkbox.
    assert probe["on"]["toasts"] == ["已导出 2026-11-01 → 2026-11-30（我的自选）"]


@requires_node
def test_flipping_the_toggle_changes_the_next_download(probe):
    assert probe["flip"] == [
        "/api/export?start=2026-11-01&end=2026-11-30&format=csv",
        "/api/export?start=2026-11-01&end=2026-11-30&format=csv&watchlistOnly=true",
    ]


def test_the_setup_passes_the_live_toggle_to_useExport():
    js = APP_JS.read_text(encoding="utf-8")
    assert ("const exp = useExport(cal.viewMode, cal.currentDate, showToast, "
            "() => { user.value = null; }, watchlistOnly);") in js


def test_the_button_title_names_the_scope_when_it_is_on():
    html = INDEX_HTML.read_text(encoding="utf-8")
    assert ":title=\"'导出 ' + exportRangeLabel + (watchlistOnly ? '（我的自选）' : '')" in html
