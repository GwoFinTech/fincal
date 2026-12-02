"""Issue #161: an ``8xxxx.HK`` row is an RMB counter, not a second company.

HKEX's dual-counter scheme lists a company twice: the main board code
(``0700.HK``) plus an RMB-denominated counter under ``8`` + the board code
(``80700.HK``), whose provider name carries ``-R`` / ``-WR``.  Longbridge's
calendar returns events per counter, so `earnings` really does hold both — 25
counters / 103+ rows in production, every one of them with its board code
present (``87001.HK`` → ``7001.HK`` included).

Two things are *not* bugs and must not be "fixed" here:

* the counters are not duplicates to merge or delete — they quote in CNY, most
  carry no EPS estimate at all and their revenue can legitimately differ from
  the board's same-day figure.  Issue #54 already proved that deleting by shape
  removes real listings (25 symbols / 51 rows);
* so the fix is read-path only: the counter keeps its identity and gains one
  verifiable fact — the main-board code it stands for — which is shown in search
  and on the symbol page, and only when that code is actually tracked.

Pinned here:

* ``symbol.rmb_counter_primary``: shape in, one board code out, ``None`` for
  anything that is not an ``8xxxx.HK`` counter (four-digit code, US ticker,
  six digits, another market);
* ``/api/search`` annotates a counter result with ``primary_symbol`` only when
  the board row exists (one indexed lookup for the whole page, no N+1), leaves
  an untracked counter untouched, and adds nothing to a non-counter page;
* ``SearchItem`` declares the field — FastAPI drops undeclared row fields
  silently (#73), which would make the front end's label dead code;
* the page wiring: the search rows print 「人民币柜台 · 0700.HK」 and the symbol
  page's title links back to the board code, both keyed on the server's verdict;
* an executable check against the local PostgreSQL, inside a transaction that is
  always rolled back: the production-shaped counter is labelled, its row count is
  unchanged, and a counter whose board code is absent stays unlabelled.
"""
import re
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
INDEX_HTML = ROOT / "app" / "static" / "index.html"
APP_JS = ROOT / "app" / "static" / "assets" / "app-setup.js"

if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from app.routers.api import search_stocks  # noqa: E402
from app.schemas import SearchItem  # noqa: E402
from app.symbol import rmb_counter_primary  # noqa: E402


class _ScriptedCursor:
    """A cursor whose each ``execute`` is answered by the next scripted page."""

    def __init__(self, *answers):
        self.answers = list(answers)
        self.executed = []

    def execute(self, sql, params=None):
        self.executed.append((sql, params))

    def fetchall(self):
        return list(self.answers.pop(0)) if self.answers else []


def _row(symbol, market="HK", name=""):
    return {"symbol": symbol, "market": market, "row_name": name, "cached_name": None}


# ── The shape rule ──────────────────────────────────────────────────


@pytest.mark.parametrize("counter,primary", [
    ("80700.HK", "0700.HK"),     # Tencent
    ("80016.HK", "0016.HK"),     # leading zeros survive (four digits, zero-padded)
    ("82333.HK", "2333.HK"),
    ("87001.HK", "7001.HK"),     # 汇贤产业信托: the counter of a four-digit code
    ("89988.HK", "9988.HK"),
    ("80700.hk", "0700.HK"),     # case-insensitive
])
def test_a_counter_maps_to_its_board_code(counter, primary):
    assert rmb_counter_primary(counter, "HK") == primary


@pytest.mark.parametrize("symbol,market", [
    ("0700.HK", "HK"),           # the board code itself is not a counter
    ("7001.HK", "HK"),
    ("02333.HK", "HK"),
    ("80700", "HK"),             # suffix-less is not a *stored* HK spelling
    ("80700.HK", "US"),          # market disagreeing with the suffix
    ("807000.HK", "HK"),         # six digits: no HKEX code looks like that
    ("8070.HK", "HK"),
    ("", "HK"),
    (None, "HK"),
])
def test_anything_else_is_not_a_counter(symbol, market):
    assert rmb_counter_primary(symbol, market) is None


def test_the_market_is_optional_and_never_overrides_the_suffix():
    """A stored ``(symbol, market)`` pair is the usual input; the suffix alone suffices."""
    assert rmb_counter_primary("80700.HK") == "0700.HK"
    assert rmb_counter_primary("80700.HK", "HK") == "0700.HK"


def test_the_rule_never_touches_a_board_code_a_four_digit_form_could_not_hold():
    """Only the five-digit ``8xxxx`` series is read; nothing is guessed.

    A counter is ``8`` + the board code, so the output is always one of the 4
    digits that follow.  The rule cannot invent a code of another length — that
    is what keeps it from "repairing" a real five-digit listing (#54).
    """
    for thousand in range(10):
        code = f"8{thousand}123"
        primary = rmb_counter_primary(f"{code}.HK", "HK")
        assert primary == f"{thousand}123.HK"
        assert len(primary.split(".")[0]) == 4


# ── Search annotation ───────────────────────────────────────────────


def test_a_counter_is_annotated_when_its_board_code_is_tracked():
    cur = _ScriptedCursor(
        [_row("0700.HK", name="腾讯控股"), _row("80700.HK", name="TENCENT-R")],
        [{"symbol": "0700.HK"}],
    )
    rows = search_stocks(cur, "tencent")

    by_symbol = {row["symbol"]: row for row in rows}
    assert by_symbol["80700.HK"]["primary_symbol"] == "0700.HK"
    # The board row is a company and says nothing about counters.
    assert "primary_symbol" not in by_symbol["0700.HK"]


def test_a_counter_whose_board_code_is_missing_is_left_alone():
    """The shape is not proof: an ``8xxxx.HK`` code with no board row is not labelled."""
    cur = _ScriptedCursor([_row("80700.HK", name="TENCENT-R")], [])
    rows = search_stocks(cur, "80700")

    assert "primary_symbol" not in rows[0]
    assert rows[0] == {"symbol": "80700.HK", "market": "HK", "company_name": "TENCENT-R"}


def test_a_page_without_counters_does_not_query_again():
    """One statement for an ordinary search — the annotation is opt-in, not a tax."""
    cur = _ScriptedCursor([_row("AAPL", "US", "Apple"), _row("0700.HK", name="腾讯控股")])
    search_stocks(cur, "a")

    assert len(cur.executed) == 1


def test_all_counters_on_a_page_share_one_lookup():
    """No N+1: six counters → still two statements, one sorted ``ANY`` lookup."""
    cur = _ScriptedCursor(
        [_row("80700.HK"), _row("82333.HK"), _row("89988.HK"),
         _row("80700.HK"), _row("80016.HK"), _row("0700.HK"), _row("AAPL", "US", "Apple")],
        [{"symbol": "0700.HK"}, {"symbol": "2333.HK"}, {"symbol": "0016.HK"}],
    )
    rows = search_stocks(cur, "8")

    assert len(cur.executed) == 2
    sql, params = cur.executed[1]
    assert "= ANY(%s)" in sql
    # One entry per distinct board code, in a stable order (the statement is cached
    # per process, so an unordered list would make its parameters nondeterministic).
    assert list(params[0]) == ["0016.HK", "0700.HK", "2333.HK", "9988.HK"]

    labelled = {row["symbol"]: row.get("primary_symbol") for row in rows}
    assert labelled == {
        "80700.HK": "0700.HK",
        "82333.HK": "2333.HK",
        "89988.HK": None,      # 9988.HK is not tracked in this page's lookup answer
        "80016.HK": "0016.HK",
        "0700.HK": None,      # the board row itself never carries the field
        "AAPL": None,
    }


def test_the_response_model_declares_the_field():
    """FastAPI drops undeclared row fields (#73) — the label would never render."""
    assert "primary_symbol" in SearchItem.model_fields
    assert SearchItem.model_fields["primary_symbol"].default is None
    assert SearchItem(symbol="80700.HK", market="HK").primary_symbol is None


# ── The page wiring ─────────────────────────────────────────────────


def _html_and_js():
    return (INDEX_HTML.read_text(encoding="utf-8"),
            APP_JS.read_text(encoding="utf-8"))


def test_both_search_lists_name_the_counter_and_its_board_code():
    html, _ = _html_and_js()
    label = "人民币柜台 · {{ r.primary_symbol }}"
    # The watchlist picker and the symbol page's picker are different lists; a
    # reader meets the counter in both and must be told the same thing.
    assert html.count("v-if=\"r.primary_symbol\"") == 2
    assert html.count(label) == 2
    # Only when the server said so: never `r.symbol.startsWith('8')`.
    assert "r.symbol.startsWith" not in html


def test_the_symbol_page_title_links_back_to_the_board_code():
    html, js = _html_and_js()
    assert "v-if=\"historyPrimary\"" in html
    assert "人民币柜台</span>" in html
    assert "同一家公司：{{ historyPrimary }} →" in html
    assert "openSymbol({ symbol: historyPrimary })" in html
    # The verdict comes from the server, not from the code's own shape.
    assert "const historyPrimary = ref('');" in js
    assert "/^8\\d{4}\\.HK$/.test(code)" in js
    assert "row.primary_symbol" in js
    assert "historyPrimary: hist.historyPrimary" in js


def test_the_label_request_follows_the_selected_symbol():
    """A slow answer for a counter the reader already left must not label the next one."""
    _, js = _html_and_js()
    body = js.split("async function resolveHistoryPrimary(code) {", 1)[1].split("\n    }", 1)[0]
    assert "historyPrimary.value = '';" in body
    assert "if (historySymbol.value !== code) return;" in body
    # The history table never waits for the annotation.
    loader = js.split("async function loadSymbolHistory(symbol) {", 1)[1].split("\n    }", 1)[0]
    assert re.search(r"\n\s+resolveHistoryPrimary\(code\);", loader)
    assert "await resolveHistoryPrimary" not in loader


# ── Executable check against the local PostgreSQL ───────────────────


def _db_connect():
    from app import config
    import psycopg2

    return psycopg2.connect(
        host=config.DB_HOST, port=config.DB_PORT, dbname=config.DB_NAME,
        user=config.DB_USER, password=config.DB_PASSWORD, connect_timeout=3,
    )


def _db_reachable():
    try:
        _db_connect().close()
        return True
    except Exception:  # noqa: BLE001
        return False


def _counter_row_count(cur):
    cur.execute("SELECT count(*) AS n FROM earnings WHERE symbol ~ '^8[0-9]{4}\\.HK$'")
    return cur.fetchone()["n"]


@pytest.mark.integration
@pytest.mark.skipif(not _db_reachable(), reason="local fincal PostgreSQL not available")
def test_a_production_counter_is_labelled_by_its_tracked_board_code():
    """Read-only against real rows: 80700.HK is the RMB counter of 0700.HK.

    The production table holds 25 ``8xxxx`` counters / 103+ rows, every one with
    its board code present, so this asks the real calendar the question the page
    asks.  Nothing is written — which is itself the data-layer acceptance for
    Issue #161 (the fix is read-path only) — and the counter row count must be
    identical before and after.
    """
    import psycopg2.extras

    conn = _db_connect()
    conn.autocommit = False
    try:
        with conn.cursor(cursor_factory=psycopg2.extras.RealDictCursor) as cur:
            before = _counter_row_count(cur)
            rows = {row["symbol"]: row for row in search_stocks(cur, "80700")}
            if "80700.HK" not in rows:
                pytest.skip("this database holds no 80700.HK counter row")
            assert rows["80700.HK"]["primary_symbol"] == "0700.HK"
            board = {row["symbol"]: row for row in search_stocks(cur, "0700")}
            assert "0700.HK" in board
            assert "primary_symbol" not in board["0700.HK"]
            assert _counter_row_count(cur) == before
    finally:
        conn.rollback()
        conn.close()


@pytest.mark.integration
@pytest.mark.skipif(not _db_reachable(), reason="local fincal PostgreSQL not available")
def test_an_untracked_counter_is_left_unlabelled_and_nothing_is_written():
    """Synthetic pair inside one transaction that is always rolled back.

    The codes are chosen from the *unused* part of the ``8xxxx`` space so no real
    row (and no real company) is touched even transiently.  A counter whose board
    code is absent keeps its identity and gains no label — "repairing" the board
    row would be exactly the write Issue #161 rules out.
    """
    import psycopg2.extras

    conn = _db_connect()
    conn.autocommit = False
    try:
        with conn.cursor(cursor_factory=psycopg2.extras.RealDictCursor) as cur:
            cur.execute("SELECT symbol FROM earnings")
            taken = {row["symbol"] for row in cur.fetchall()}
            counter = primary = ""
            for n in range(9998, 0, -1):
                counter, primary = f"8{n:04d}.HK", f"{n:04d}.HK"
                if counter not in taken and primary not in taken:
                    break
            else:  # pragma: no cover - the calendar would have to be full
                pytest.skip("no free 8xxxx code in the calendar")

            before = _counter_row_count(cur)
            cur.execute(
                """INSERT INTO earnings (symbol, market, company_name, report_date,
                       report_type, fiscal_year, fiscal_quarter, date_source, date_status)
                   VALUES (%s, 'HK', %s, DATE '2026-11-18', 'Q', 2026, 3,
                           'longbridge', 'scheduled')""",
                (counter, counter + " PROBE"),
            )

            rows = {row["symbol"]: row for row in search_stocks(cur, counter[:5])}
            assert counter in rows, rows.keys()
            assert "primary_symbol" not in rows[counter], (
                "the board code does not exist, so there is nothing to link to")
            # The read path wrote nothing: only this test's own INSERT is there.
            assert _counter_row_count(cur) == before + 1
    finally:
        conn.rollback()
        conn.close()

    verifier = _db_connect()
    try:
        with verifier.cursor() as cur:
            cur.execute(
                "SELECT count(*) FROM earnings WHERE company_name LIKE '% PROBE'")
            assert cur.fetchone()[0] == 0, "the test transaction was not rolled back"
    finally:
        verifier.close()
