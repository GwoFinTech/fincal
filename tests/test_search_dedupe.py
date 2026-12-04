"""Issue #69: `/api/search` returns one candidate per symbol, most relevant first.

`/api/search` is the watchlist page's only add-candidate source.  It used to select
`DISTINCT symbol, market, company_name` straight off `earnings`, whose `company_name`
is a *row-level* display field: the provider that wrote a row decides the spelling,
and a rename leaves the older rows behind.  So one symbol came back once per spelling
(`0700.HK TENCENT` **and** `0700.HK 腾讯控股` — 43 of the 112 visible symbols), the
front end rendered duplicate `v-for` keys, and `ORDER BY market, symbol` put an
exact code hit in the same tier as a name substring hit under one `LIMIT 20`, so
`q=META` was buried under `MetaLight` / `Ardagh Metal Packaging` / … at row 15.

Covered here:

* the statement's contract — one row per `(symbol, market)`, the name the calendar
  shows for that symbol (the newest *provider* row, never an algorithm row's copied
  name, with the `stock_names` cache as the fallback), and the relevance ladder;
* LIKE metacharacters in the query are escaped rather than treated as wildcards;
* one source only (Issue #71): the endpoint reads the universe and shells out to
  nothing, a miss is logged instead of swallowed, and every `longbridge` subcommand
  the code names is validated against the installed CLI;
* an executable check against the local PostgreSQL: two spellings of one test symbol
  come back as a single row carrying the newest name.  It runs inside a transaction
  that is always rolled back, so no row is ever committed.
"""
import re
import sys
from pathlib import Path
from unittest import mock

import pytest

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from app.routers.api import _SEARCH_SQL, _search_pattern, search_stocks  # noqa: E402
from app import search_index  # noqa: E402


class _RecordingCursor:
    """Minimal cursor that records the statement and its parameters."""

    def __init__(self, rows=None):
        self.rows = rows or []
        self.executed = []

    def execute(self, sql, params=None):
        self.executed.append((sql, params))

    def fetchall(self):
        return list(self.rows)


# ── The statement's contract ────────────────────────────────────────


def test_statement_keys_the_result_by_symbol_and_market():
    """One row per symbol: the dedupe must be on `(symbol, market)`, not the name.

    Issue #162 moved the projection into `symbol_search_dim`, whose primary key *is*
    `(symbol, market)` — so the dedupe is now a constraint rather than a `DISTINCT`
    the planner has to recompute on every keystroke.
    """
    assert "FROM symbol_search_dim" in _SEARCH_SQL
    assert "PRIMARY KEY (symbol, market)" in search_index.REFRESH_SQL_DDL
    # The old statement's key included the display name, which is what split a symbol
    # into one row per provider spelling.
    assert "DISTINCT symbol, market, company_name" not in _SEARCH_SQL
    assert "DISTINCT symbol, market, company_name" not in search_index.REFRESH_SQL


def test_statement_names_a_candidate_the_way_the_calendar_names_it():
    """Displayed name: the newest provider row, resolved by the shared rule.

    The index ships both spellings and `company_name.display_name` decides
    (Issue #139): the row's own name normally — naming this list from the cache
    *first* would print a spelling the calendar and the watchlist never show for
    that symbol (23 of today's 65 multi-spelling symbols differ between the two)
    — and the cached Chinese name when the row only has the provider's Latin one.
    """
    assert "SELECT symbol, market, row_name, cached_name" in _SEARCH_SQL
    # The precedence now lives in the refresh statement that fills the index.
    assert "LEFT JOIN stock_names" in search_index.REFRESH_SQL
    # Algorithm rows only copy a provider name, and a symbol's newest rows *are* its
    # predictions — ranking them last is what keeps the copy from being circular
    # (the ordering rule `predict_earnings._COMPANY_NAME_SQL` uses, Issue #68).
    assert "(COALESCE(e.date_source, '') = 'algorithm')" in search_index.REFRESH_SQL
    assert "e.report_date DESC, e.id DESC" in search_index.REFRESH_SQL


def test_statement_finds_a_symbol_by_its_cached_and_historical_names():
    """Narrowing the *displayed* name must not narrow the search itself."""
    # A rename must not take the old spelling out of the index: every spelling the
    # code has carried is materialised into `name_blob` by the refresh.
    assert "name_blob ILIKE %(like)s" in _SEARCH_SQL
    assert "array_agg(DISTINCT e.company_name)" in search_index.REFRESH_SQL
    # ...nor may a symbol stop being reachable by the name the cache resolved for it.
    assert "cached_name ILIKE %(like)s" in _SEARCH_SQL
    assert "COALESCE(row_name, cached_name) ILIKE %(like)s" in _SEARCH_SQL


def test_the_blob_joins_on_a_separator_no_company_name_contains():
    """A substring match over `name_blob` equals a match over the array of names —
    as long as the separator cannot occur inside a name, since two names sharing a
    boundary could otherwise produce a false positive.

    Asserted against the live separator rather than a literal in the SQL text: the
    escape spelling is a PostgreSQL detail and a rewrite to `chr(10)` must not turn
    this guard red while the property still holds.
    """
    assert search_index.NAME_BLOB_SEPARATOR == "\n"
    assert len(search_index.NAME_BLOB_SEPARATOR) == 1
    # The provider names this index aggregates are single-line display strings; a
    # newline in one would already break the calendar, the iCal feed and the CSV.
    assert "\n" not in "腾讯控股 TENCENT Holdings Boeing 波音 Apple Inc."


def test_the_refresh_uses_the_exported_separator():
    assert "array_to_string(n.names, %(sep)s)" in search_index.REFRESH_SQL
    assert "%(sep)s" in search_index.REFRESH_SQL


def test_statement_ranks_an_exact_code_before_a_name_substring():
    """The ladder is exact canonical code → exact code → prefix → substring → name."""
    ladder = _SEARCH_SQL.split("ORDER BY", 1)[1]
    assert ladder.index("symbol = %(canon)s THEN 0") < \
        ladder.index("upper(symbol) = upper(%(exact)s) THEN 1") < \
        ladder.index("symbol ILIKE %(prefix)s THEN 2") < \
        ladder.index("symbol ILIKE %(like)s THEN 3") < ladder.index("ELSE 4")
    # Each tier stays stable, and the page is still 20 rows.
    assert "market, symbol" in ladder
    assert "LIMIT %(limit)s" in _SEARCH_SQL


def test_search_wires_the_parameters_the_statement_declares():
    cur = _RecordingCursor(rows=[])
    search_stocks(cur, "0700")

    sql, params = cur.executed[0]
    assert sql is _SEARCH_SQL
    assert params["like"] == "%0700%"
    assert params["prefix"] == "0700%"
    assert params["exact"] == "0700"
    # The canonical spelling travels with the query (Issue #136).
    assert params["canon"] == "0700.HK"
    assert params["limit"] == 20


def test_search_trims_the_exact_match_and_returns_dict_rows():
    # RealDictCursor (the read path's cursor) yields mapping rows; `search_stocks`
    # copies them into plain dicts so FastAPI can serialise them into `SearchItem`.
    cur = _RecordingCursor(rows=[{"symbol": "AAPL", "market": "US",
                                  "row_name": "Apple", "cached_name": "苹果"}])
    rows = search_stocks(cur, " AAPL ")
    assert cur.executed[0][1]["exact"] == "AAPL"
    assert rows == [{"symbol": "AAPL", "market": "US", "company_name": "苹果"}]


# ── Query text is matched literally ─────────────────────────────────


def test_like_metacharacters_are_escaped():
    assert _search_pattern("a_b") == "%a\\_b%"
    assert _search_pattern("10%") == "%10\\%%"
    assert _search_pattern("a\\b") == "%a\\\\b%"


def test_the_metacharacter_escapes_reach_the_statement():
    """`q=%` must search for a percent sign, not return the first page of the table."""
    cur = _RecordingCursor(rows=[])
    search_stocks(cur, "%")
    assert cur.executed[0][1] == {"like": "%\\%%", "prefix": "\\%%", "exact": "%",
                                  "canon": None, "limit": 20}
    search_stocks(cur, "_")
    assert cur.executed[1][1]["like"] == "%\\_%"


# ── One source: the earnings universe (Issue #71) ───────────────────


class _FakeConn:
    def __enter__(self):
        return _RecordingCursor(rows=[])

    def __exit__(self, *a):
        return False


class _RowsConn:
    """Same, but the statement answers with the rows a real cursor would."""

    def __init__(self, rows):
        self.rows = rows

    def __enter__(self):
        return _RecordingCursor(rows=self.rows)

    def __exit__(self, *a):
        return False


def test_search_never_shells_out_to_a_provider_cli():
    """The table is the only source (Issue #71).

    `api_search_stocks` used to append rows from `longbridge stock-search` when the
    universe had no match.  No such subcommand exists in the Longbridge CLI, so the
    branch returned exit code 2 (or raised `FileNotFoundError` in the service image,
    which carries no CLI at all) and a bare `except: pass` swallowed it — the second
    source never answered anything in any environment.  Shelling out here again would
    be that dead branch coming back, so the call is made to fail loudly.
    """
    from app.routers import api

    with mock.patch.object(api.db, "db_cursor", lambda: _FakeConn()), \
            mock.patch("subprocess.run", side_effect=AssertionError(
                "GET /api/search must not shell out to a provider CLI")):
        assert api.api_search_stocks("0700", user={"id": 1}) == []


def test_search_returns_the_universe_rows_untouched():
    """The DB answer *is* the response: nothing is appended to it."""
    from app.routers import api

    rows = [{"symbol": "0700.HK", "market": "HK", "row_name": "TENCENT",
             "cached_name": "腾讯控股"}]
    with mock.patch.object(api.db, "db_cursor", lambda: _RowsConn(rows)), \
            mock.patch("subprocess.run", side_effect=AssertionError("must not shell out")):
        assert api.api_search_stocks("0700", user={"id": 1}) == [
            {"symbol": "0700.HK", "market": "HK", "company_name": "腾讯控股"}]


def test_a_miss_is_logged_rather_than_swallowed(caplog):
    """An empty answer has to be diagnosable somewhere.

    "the fallback failed" and "the universe really has no match" were
    indistinguishable from outside the process; the miss now leaves a record that
    names the query, so the next search complaint starts from the log.
    """
    import logging

    from app.routers import api

    with caplog.at_level(logging.INFO, logger="app.routers.api"), \
            mock.patch.object(api.db, "db_cursor", lambda: _FakeConn()):
        assert api.api_search_stocks("ZZNOPE", user={"id": 1}) == []

    assert any("ZZNOPE" in r.getMessage() for r in caplog.records), caplog.text


# ── The CLI contract: subcommands in the code must exist in the CLI ──

#: `["longbridge", "<subcommand>", …]` — the literal argv shape.  The `[` matters:
#: `start_run("longbridge", "longbridge", …)` names a *stage*, not a subcommand.
_LITERAL_CALL = re.compile(r"""\[\s*["']longbridge["']\s*,\s*["']([\w-]+)["']""")
#: The commands `sync_consensus` hands to `provider_json`, which are not adjacent
#: to the literal (the argv is built inside that helper).
_DYNAMIC_CALL = re.compile(r"""provider_json\(\s*["']([\w-]+)["']""")
#: One line of `longbridge --help`: the name, then at least two spaces, then text.
_HELP_COMMAND = re.compile(r"^\s{2,8}([a-z][a-z0-9-]*)\s{2,}\S", re.MULTILINE)


def _longbridge_subcommands_in_source() -> dict[str, list[str]]:
    """Every ``longbridge <subcommand>`` the production code asks for, by file."""
    found: dict[str, list[str]] = {}
    sources = sorted((ROOT / "app").rglob("*.py")) + sorted((ROOT / "scripts").rglob("*.py"))
    for path in sources:
        text = path.read_text(encoding="utf-8")
        for match in list(_LITERAL_CALL.finditer(text)) + list(_DYNAMIC_CALL.finditer(text)):
            name = match.group(1)
            if name.startswith("-"):     # a flag such as `--version`, not a subcommand
                continue
            found.setdefault(name, []).append(str(path.relative_to(ROOT)))
    return found


def _longbridge_help() -> str:
    import subprocess

    try:
        proc = subprocess.run(["longbridge", "--help"], capture_output=True,
                              text=True, timeout=15)
    except (FileNotFoundError, OSError):     # pragma: no cover - depends on the host
        pytest.skip("the longbridge CLI is not installed on this host")
    if proc.returncode != 0:                 # pragma: no cover - depends on the host
        pytest.skip(f"longbridge --help exited {proc.returncode}")
    return proc.stdout + proc.stderr


def test_the_scan_sees_every_caller_shape():
    """A regex that stopped matching must not pass as "no subcommands" (Issue #71)."""
    found = _longbridge_subcommands_in_source()
    assert {"static", "finance-calendar"} <= set(found), found      # literal argv
    assert {"consensus", "forecast-eps", "institution-rating"} <= set(found), found  # provider_json


def test_every_longbridge_subcommand_the_code_calls_exists_in_the_cli():
    """The command names are validated against the CLI that has to answer them.

    This is the check whose absence let `stock-search` live in `api_search_stocks`
    for four months: `scripts/sync_consensus.py` already stores
    ``{"checked_command": "longbridge --help"}`` as evidence for "this endpoint is
    unavailable", and the same evidence decides whether a call the code makes can
    ever succeed.
    """
    found = _longbridge_subcommands_in_source()
    known = set(_HELP_COMMAND.findall(_longbridge_help()))
    assert known, "could not parse any subcommand out of `longbridge --help`"
    missing = {name: where for name, where in found.items() if name not in known}
    assert not missing, f"the CLI has no such subcommand: {missing}"


# ── Executed against the local database (skipped when unreachable) ──

TEST_SYMBOL = "ZZSEARCH"
TEST_OTHER = "ZZSEARCH2"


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


@pytest.mark.integration
@pytest.mark.skipif(not _db_reachable(), reason="local fincal PostgreSQL not available")
def test_one_row_per_symbol_on_a_real_database():
    """Two spellings of one symbol are one candidate, named by the newest row.

    Everything happens inside one transaction that is rolled back in `finally`, so
    the production table is never modified by running the suite.
    """
    import psycopg2.extras
    from datetime import date

    conn = _db_connect()
    conn.autocommit = False
    try:
        with conn.cursor(cursor_factory=psycopg2.extras.RealDictCursor) as cur:
            cur.execute(
                "DELETE FROM stock_names WHERE symbol IN (%s, %s)", (TEST_SYMBOL, TEST_OTHER))
            cur.execute(
                "DELETE FROM earnings WHERE symbol IN (%s, %s)", (TEST_SYMBOL, TEST_OTHER))
            # The provider renamed the company: the oldest row keeps the old spelling.
            for report_date, fiscal_year, name, source in (
                (date(2026, 3, 4), 2025, "ZZ Old Spelling", "futu"),
                (date(2026, 6, 3), 2026, "ZZ New Spelling", "futu"),
            ):
                cur.execute(
                    """INSERT INTO earnings (symbol, market, company_name, report_date,
                           report_type, fiscal_year, fiscal_quarter, date_source, date_status)
                       VALUES (%s, 'US', %s, %s, 'Q', %s, 1, %s, 'scheduled')""",
                    (TEST_SYMBOL, name, report_date, fiscal_year, source))
            # A prediction copies the name; it must never become the displayed one.
            cur.execute(
                """INSERT INTO earnings (symbol, market, company_name, report_date,
                       report_type, fiscal_year, fiscal_quarter, date_source, date_status,
                       is_predicted)
                   VALUES (%s, 'US', 'ZZ Stale Copy', %s, 'Q', 2027, 1, 'algorithm',
                           'scheduled', TRUE)""",
                (TEST_SYMBOL, date(2027, 3, 4)))
            # The other symbol is not renamed; its only name lives in the cache.
            cur.execute(
                """INSERT INTO earnings (symbol, market, company_name, report_date,
                       report_type, fiscal_year, fiscal_quarter, date_source, date_status)
                   VALUES (%s, 'US', '', %s, 'Q', 2026, 1, 'longbridge', 'scheduled')""",
                (TEST_OTHER, date(2026, 5, 5)))
            cur.execute(
                """INSERT INTO stock_names (symbol, market, company_name, source)
                   VALUES (%s, 'US', 'ZZ Cached Name', 'kurumi')""", (TEST_OTHER,))

            rows = search_stocks(cur, TEST_SYMBOL.lower())

            assert [(r["symbol"], r["company_name"]) for r in rows] == [
                (TEST_SYMBOL, "ZZ New Spelling"),
                (TEST_OTHER, "ZZ Cached Name"),
            ], f"expected one row per symbol with its authoritative name, got {rows}"
            # The old spelling still finds the symbol, under the current name.
            assert [r["symbol"] for r in search_stocks(cur, "Old Spelling")] == [TEST_SYMBOL]
            # And the cached name of a symbol whose own rows are unnamed still finds
            # it, even though the displayed name comes from the rows when they have one.
            assert [r["symbol"] for r in search_stocks(cur, "Cached Name")] == [TEST_OTHER]
    finally:
        conn.rollback()
        conn.close()

    verifier = _db_connect()
    try:
        with verifier.cursor() as cur:
            cur.execute("SELECT count(*) FROM earnings WHERE symbol LIKE 'ZZSEARCH%'")
            assert cur.fetchone()[0] == 0, "the test transaction was not rolled back"
    finally:
        verifier.close()
