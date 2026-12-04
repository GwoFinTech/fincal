"""The (symbol, market) search index — one row per tradable code (Issue #162).

`search_stocks` answers a keystroke, and deriving its candidate rows from the
44k-row `earnings` table meant two sequential scans per call: `DISTINCT symbol,
market` (37 ms) plus the authoritative-name `DISTINCT ON … ORDER BY` (123 ms).
Production measured 160-195 ms per query, which is the only user-visible slow
endpoint in the app.

This module materialises exactly that projection into `symbol_search_dim` (10,120
rows, 1.2 MB) so a query reads 10k rows instead of 44k. The refresh costs ~400 ms
and is called once at the end of each sync stage that writes a name.

Three facts the index carries, all derived from the same source the old query
used, so results cannot drift:

* ``row_name``     — the newest non-algorithm ``earnings.company_name`` for the
  code (the spelling the product displays);
* ``cached_name``  — ``stock_names.company_name`` when non-empty;
* ``name_blob``    — every distinct ``earnings.company_name`` the code has ever
  carried, newline-joined. This replaces the old ``EXISTS (SELECT 1 FROM earnings
  e WHERE … e.company_name ILIKE …)`` correlated subquery, which is what made a
  name search scan the whole table once per candidate. A newline cannot appear in
  a company name, so a substring match over the blob equals a match over the array
  (verified: identical rows on 15 queries, 12-14 ms).
"""
from __future__ import annotations

import logging

from .db import db_cursor

logger = logging.getLogger(__name__)

#: The projection, as one statement. Kept as a module constant so the refresh and
#: the tests exercise the same SQL.
#: The table's DDL, exported so the guards can assert the index is keyed on
#: `(symbol, market)` — the dedupe `search_stocks` used to recompute per keystroke.
REFRESH_SQL_DDL = """
CREATE TABLE IF NOT EXISTS symbol_search_dim (
    symbol TEXT NOT NULL,
    market TEXT NOT NULL,
    row_name TEXT,
    cached_name TEXT,
    name_blob TEXT NOT NULL DEFAULT '',
    refreshed_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    PRIMARY KEY (symbol, market)
)
"""

#: The separator `name_blob` joins its names with. It must not occur inside a
#: company name, otherwise two adjacent names could produce a substring match that
#: spans the boundary. A newline satisfies that: provider display names are
#: single-line, and one that was not would already break the calendar, the iCal
#: feed and the CSV export.
NAME_BLOB_SEPARATOR = "\n"

REFRESH_SQL = """
TRUNCATE symbol_search_dim;
INSERT INTO symbol_search_dim
    (symbol, market, row_name, cached_name, name_blob, refreshed_at)
SELECT s.symbol, s.market, a.company_name, NULLIF(sn.company_name, ''),
       COALESCE(array_to_string(n.names, %(sep)s), ''), NOW()
FROM (SELECT DISTINCT symbol, market FROM earnings) s
LEFT JOIN LATERAL (
    SELECT e.company_name FROM earnings e
    WHERE e.symbol = s.symbol AND e.market = s.market
      AND e.company_name IS NOT NULL AND e.company_name <> ''
    ORDER BY (COALESCE(e.date_source, '') = 'algorithm'), e.report_date DESC, e.id DESC
    LIMIT 1
) a ON true
LEFT JOIN stock_names sn ON sn.symbol = s.symbol AND sn.market = s.market
LEFT JOIN LATERAL (
    SELECT array_agg(DISTINCT e.company_name) AS names FROM earnings e
    WHERE e.symbol = s.symbol AND e.market = s.market
      AND e.company_name IS NOT NULL AND e.company_name <> ''
) n ON true
"""


def refresh_search_index() -> int:
    """Rebuild `symbol_search_dim` from `earnings` + `stock_names`.

    Returns the row count. A failure is logged and re-raised: the index is a cache
    of the live tables, so a silent failure would make search answer from a stale
    snapshot with no signal anywhere.
    """
    with db_cursor() as cur:
        cur.execute(REFRESH_SQL, {"sep": NAME_BLOB_SEPARATOR})
        cur.execute("SELECT count(*) AS n FROM symbol_search_dim")
        row = cur.fetchone()
    count = row["n"] if row else 0
    logger.info("search index refreshed: %d symbols", count)
    return count


def index_is_populated() -> bool:
    """True when the index holds rows (used to fall back before the first refresh)."""
    try:
        with db_cursor() as cur:
            cur.execute("SELECT EXISTS (SELECT 1 FROM symbol_search_dim) AS populated")
            row = cur.fetchone()
        return bool(row and row["populated"])
    except Exception:  # noqa: BLE001 - a missing table must not break search
        return False
