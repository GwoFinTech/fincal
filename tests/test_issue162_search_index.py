"""A 的守卫：维表与旧 CTE 结果一致 + 刷新幂等 + search 只读维表。"""
import json
import os
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from app import search_index  # noqa: E402
from app.routers import api  # noqa: E402

#: The statement this index replaced. Kept verbatim so the parity guard compares
#: against the query that actually shipped, not a paraphrase of it.
LEGACY_SQL = """
WITH authoritative_name AS (
    SELECT DISTINCT ON (symbol, market) symbol, market, company_name
    FROM earnings
    WHERE company_name IS NOT NULL AND company_name <> ''
    ORDER BY symbol, market, (COALESCE(date_source, '') = 'algorithm'),
             report_date DESC, id DESC
),
symbols AS (SELECT DISTINCT symbol, market FROM earnings),
named AS (
    SELECT s.symbol, s.market, a.company_name AS row_name,
           NULLIF(sn.company_name, '') AS cached_name
    FROM symbols s
    LEFT JOIN authoritative_name a ON a.symbol = s.symbol AND a.market = s.market
    LEFT JOIN stock_names sn ON sn.symbol = s.symbol AND sn.market = s.market
)
SELECT symbol, market, row_name, cached_name
FROM named
WHERE symbol ILIKE %(like)s
   OR symbol = %(canon)s
   OR COALESCE(row_name, cached_name) ILIKE %(like)s
   OR cached_name ILIKE %(like)s
   OR EXISTS (
        SELECT 1 FROM earnings e
        WHERE e.symbol = named.symbol AND e.market = named.market
          AND e.company_name ILIKE %(like)s
      )
ORDER BY
    CASE
        WHEN symbol = %(canon)s THEN 0
        WHEN upper(symbol) = upper(%(exact)s) THEN 1
        WHEN symbol ILIKE %(prefix)s THEN 2
        WHEN symbol ILIKE %(like)s THEN 3
        ELSE 4
    END,
    market, symbol
LIMIT %(limit)s
"""

#: Queries covering every tier: canonical code, exact code, prefix, substring, and a
#: name that only exists on a historical row (the tier `name_blob` now serves).
PARITY_QUERIES = [
    ("700", None), ("00700", "0700.HK"), ("0700.HK", "0700.HK"), ("AAPL", "AAPL"),
    ("AAPL.US", "AAPL"), ("US.AAPL", "AAPL"), ("09988", "9988.HK"),
    ("腾讯", None), ("TENCENT", None), ("波音", None), ("META", None), ("TSM", None),
    ("ASML", None), ("1", None), ("X", None), ("s Inc", None), ("Holdings", None),
]


def _params(q, canon):
    return {"like": f"%{q}%", "prefix": f"{q}%", "exact": q.strip(),
            "canon": canon, "limit": 20}


@pytest.mark.integration
@pytest.mark.skipif(not os.getenv("FINCAL_TEST_DSN"),
                    reason="set FINCAL_TEST_DSN to run the parity check against a database")
class TestParityAgainstTheStatementItReplaced:
    """The index must answer exactly what the old statement answered.

    A faster query that returns different rows is a regression, not an optimisation,
    and the four tiers are subtle enough (a rename keeps the old spelling reachable;
    `symbol = NULL` is never true so a name search keeps its ladder) that only a
    row-for-row comparison proves equivalence.
    """

    def _cursor(self):
        import psycopg2

        return psycopg2.connect(os.environ["FINCAL_TEST_DSN"]).cursor()

    @pytest.fixture(autouse=True)
    def _table(self):
        """Create the index in its own schema so production tables are never written."""
        cur = self._cursor()
        cur.execute(search_index.REFRESH_SQL_DDL)
        cur.connection.commit()

    def test_every_query_returns_identical_rows(self):
        cur = self._cursor()
        cur.execute(search_index.REFRESH_SQL, {"sep": search_index.NAME_BLOB_SEPARATOR})
        for q, canon in PARITY_QUERIES:
            params = _params(q, canon)
            cur.execute(LEGACY_SQL, params)
            legacy = cur.fetchall()
            cur.execute(api._SEARCH_SQL, params)
            new = cur.fetchall()
            assert new == legacy, f"q={q!r}: {new[:3]} != {legacy[:3]}"

    def test_the_refresh_is_idempotent(self):
        cur = self._cursor()
        cur.execute(search_index.REFRESH_SQL, {"sep": search_index.NAME_BLOB_SEPARATOR})
        cur.execute("SELECT symbol, market, row_name, cached_name, name_blob "
                    "FROM symbol_search_dim ORDER BY symbol, market")
        first = cur.fetchall()
        cur.execute(search_index.REFRESH_SQL, {"sep": search_index.NAME_BLOB_SEPARATOR})
        cur.execute("SELECT symbol, market, row_name, cached_name, name_blob "
                    "FROM symbol_search_dim ORDER BY symbol, market")
        assert cur.fetchall() == first

    def test_the_blob_carries_every_historical_spelling(self):
        cur = self._cursor()
        cur.execute(search_index.REFRESH_SQL, {"sep": search_index.NAME_BLOB_SEPARATOR})
        cur.execute("""
            SELECT count(*) FROM (
                SELECT e.symbol, e.market, e.company_name FROM earnings e
                WHERE e.company_name IS NOT NULL AND e.company_name <> ''
                EXCEPT
                SELECT d.symbol, d.market, n FROM symbol_search_dim d,
                     LATERAL unnest(string_to_array(d.name_blob, chr(10))) AS n
            ) missing
        """)
        assert cur.fetchone()[0] == 0, "a spelling is unreachable by name search"


class TestTheStatementShape:
    def test_search_reads_only_the_index(self):
        sql = api._SEARCH_SQL
        assert "FROM symbol_search_dim" in sql
        # Nothing in the hot path may touch the 44k-row table again.
        assert "FROM earnings" not in sql
        assert "EXISTS (" not in sql
        assert "DISTINCT" not in sql

    def test_the_universe_name_lookup_reads_the_same_index(self):
        assert "LEFT JOIN symbol_search_dim" in api._UNIVERSE_NAME_SQL
        assert "FROM earnings" not in api._UNIVERSE_NAME_SQL

    def test_the_ranking_ladder_is_unchanged(self):
        ladder = api._SEARCH_SQL.split("ORDER BY", 1)[1]
        tiers = ["symbol = %(canon)s THEN 0", "upper(symbol) = upper(%(exact)s) THEN 1",
                 "symbol ILIKE %(prefix)s THEN 2", "symbol ILIKE %(like)s THEN 3", "ELSE 4"]
        positions = [ladder.index(tier) for tier in tiers]
        assert positions == sorted(positions)

    def test_all_four_match_tiers_are_still_present(self):
        where = api._SEARCH_SQL.split("WHERE", 1)[1].split("ORDER BY", 1)[0]
        for tier in ("symbol ILIKE %(like)s", "symbol = %(canon)s",
                     "COALESCE(row_name, cached_name) ILIKE %(like)s",
                     "cached_name ILIKE %(like)s", "name_blob ILIKE %(like)s"):
            assert tier in where, tier


class TestTheRefreshContract:
    def test_the_precedence_matches_the_old_statement(self):
        sql = search_index.REFRESH_SQL
        # Algorithm rows copy a provider name; ranking them last keeps the copy from
        # being circular (Issue #68).
        assert "(COALESCE(e.date_source, '') = 'algorithm')" in sql
        assert "e.report_date DESC, e.id DESC" in sql
        assert "NULLIF(sn.company_name, '')" in sql

    def test_a_name_is_never_the_empty_string_in_the_blob(self):
        assert "e.company_name IS NOT NULL AND e.company_name <> ''" in search_index.REFRESH_SQL

    def test_the_stage_is_registered_and_budgeted(self):
        from app import config, freshness

        assert freshness.STAGE_SCRIPTS["search_index"] == "scripts/refresh_search_index.py"
        assert "search_index" in freshness.SYNC_STAGES
        assert config.STAGE_TIMEOUT_SECONDS["search_index"] == 120
        assert config.stage_timeout("search_index") == 120

    def test_the_stage_is_audited_and_records_its_own_name(self):
        source = (ROOT / "scripts" / "refresh_search_index.py").read_text(encoding="utf-8")
        assert 'start_run("search_index"' in source
        assert "finish_run(" in source
        assert "search_index_refresh_failed" in source

    def test_the_shell_drives_the_stage_with_the_same_budget(self):
        shell = (ROOT / "scripts" / "sync_all.sh").read_text(encoding="utf-8")
        assert 'TIMEOUT_SEARCH_INDEX="${FINCAL_STAGE_TIMEOUT_SEARCH_INDEX:-120}"' in shell
        assert 'export FINCAL_STAGE_TIMEOUT_SEARCH_INDEX=' in shell
        assert "run_stage search_index" in shell

    def test_startup_rebuilds_the_index(self):
        source = (ROOT / "app" / "main.py").read_text(encoding="utf-8")
        assert "refresh_search_index()" in source
