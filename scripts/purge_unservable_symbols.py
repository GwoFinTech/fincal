#!/usr/bin/env python3
"""Delete ``earnings`` rows whose symbol is not a code this calendar can serve.

Why
---
Issue #160.  For a delisted/renamed counter Longbridge put its *internal counter
id* into the event's ``symbol`` field (``ST/HK/2967``).  The ingest appended the
market suffix and stored ``ST/HK/2967.HK``: 12 symbols / 13 rows that the search
shows, the watchlist accepts, and every read path then calls unsupported.  The
write side is fixed in ``app/symbol.py`` (``from_lb_calendar_info`` resolves the
counter id, ``normalize_user_symbol`` refuses a non-code); this script removes
the rows the old ingest already wrote.

``is_servable_code`` is the only predicate used, so "what this script deletes" is
exactly "what the write paths now refuse to create" — no hand-written SQL shape.

Safety
------
* dry-run by default (read-only — no ``CREATE``, no ``DELETE``);
* ``--apply`` first copies every row verbatim into the append-only table
  ``earnings_unservable_symbols_backup`` (``row_data JSONB``), then deletes by id;
* the second ``--apply`` is a no-op: the selection is the same predicate, so a
  purged row cannot be selected again;
* user watchlist rows that still point at such a symbol are *reported*, never
  deleted — that is the reader's own list, and the fix for it is ``移除``.

Usage
-----
    python scripts/purge_unservable_symbols.py              # dry-run (read-only)
    python scripts/purge_unservable_symbols.py --json        # machine-readable
    python scripts/purge_unservable_symbols.py --apply       # back up, then delete
"""
from __future__ import annotations

import argparse
import json
import os
import sys
from datetime import datetime, timezone

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from app.db import db_cursor  # noqa: E402
from app.symbol import is_servable_code  # noqa: E402

BACKUP_TABLE = "earnings_unservable_symbols_backup"


def find_unservable_pairs(cur) -> list[tuple[str, str]]:
    """``[(symbol, market)]`` stored in ``earnings`` that cannot be served.

    The predicate runs in Python (it is the same function the write paths use),
    over the distinct pairs rather than the 44k rows, so the read stays cheap.
    """
    cur.execute("SELECT DISTINCT symbol, market FROM earnings ORDER BY market, symbol")
    return [
        (str(row["symbol"]), str(row["market"]))
        for row in cur.fetchall()
        if not is_servable_code(row["symbol"], row["market"])
    ]


def load_rows(cur, pairs: list[tuple[str, str]]) -> list[dict]:
    """Every ``earnings`` row belonging to ``pairs``, whole row included."""
    if not pairs:
        return []
    cur.execute(
        "SELECT * FROM earnings WHERE (symbol, market) IN %s"
        " ORDER BY market, symbol, report_date, id",
        (tuple(pairs),),
    )
    return [dict(row) for row in cur.fetchall()]


def watchlist_references(cur, pairs: list[tuple[str, str]]) -> list[dict]:
    """Watchlist rows still pointing at an unservable pair (reported only)."""
    if not pairs:
        return []
    cur.execute(
        "SELECT user_id, symbol, market FROM watchlist"
        " WHERE (symbol, market) IN %s ORDER BY symbol, user_id",
        (tuple(pairs),),
    )
    return [dict(row) for row in cur.fetchall()]


def backup_and_delete(cur, rows: list[dict], run_id: str) -> int:
    """Copy ``rows`` to the backup table, then delete them by id.

    Both statements run on the caller's cursor, i.e. in one transaction: a delete
    that fails after the backup exists leaves the backup incomplete but the rows
    intact (rollback), never the other way round.
    """
    if not rows:
        return 0
    cur.execute(
        f"""CREATE TABLE IF NOT EXISTS {BACKUP_TABLE} (
            id BIGSERIAL PRIMARY KEY,
            earning_id INTEGER NOT NULL,
            symbol TEXT NOT NULL,
            market TEXT NOT NULL,
            row_data JSONB NOT NULL,
            run_id TEXT NOT NULL,
            purged_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
        )"""
    )
    from psycopg2.extras import execute_values

    execute_values(
        cur,
        f"INSERT INTO {BACKUP_TABLE} (earning_id, symbol, market, row_data, run_id)"
        " VALUES %s",
        [(row["id"], row["symbol"], row["market"],
          json.dumps(row, ensure_ascii=False, default=str), run_id)
         for row in rows],
        template="(%s, %s, %s, %s::jsonb, %s)",
        page_size=500,
    )
    cur.execute("DELETE FROM earnings WHERE id = ANY(%s)", ([row["id"] for row in rows],))
    return cur.rowcount


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="Purge earnings rows whose symbol is not a servable code")
    parser.add_argument("--apply", action="store_true",
                        help="back the rows up, then delete them")
    parser.add_argument("--json", action="store_true",
                        help="emit the plan/result as JSON on stdout")
    args = parser.parse_args(argv)

    # ``--json`` keeps stdout a single document; human lines go to stderr.
    note = (lambda *a, **k: print(*a, file=sys.stderr, **k)) if args.json else print

    run_id = datetime.now(timezone.utc).strftime("purge_unservable_%Y%m%dT%H%M%SZ")

    with db_cursor() as cur:
        pairs = find_unservable_pairs(cur)
        rows = load_rows(cur, pairs)
        watch = watchlist_references(cur, pairs)

    plan = {
        "run_id": run_id,
        "symbols": len(pairs),
        "rows": len(rows),
        "watchlist_rows": len(watch),
        "pairs": [{"symbol": s, "market": m} for s, m in pairs],
        "row_ids": [row["id"] for row in rows],
    }

    if args.json and not args.apply:
        print(json.dumps(plan, ensure_ascii=False, indent=2))
    else:
        note(f"unservable symbols    : {len(pairs)}")
        note(f"earnings rows to purge: {len(rows)}")
        for row in rows:
            note(f"  {row['symbol']} | {row['market']} | {row['report_date']}"
                 f" | {row['report_type']} | FY{row['fiscal_year']}"
                 f" Q{row['fiscal_quarter']} | row {row['id']}")
        if watch:
            note(f"watchlist rows still pointing at them (NOT deleted, remove by hand):"
                 f" {len(watch)}")
            for item in watch:
                note(f"  user {item['user_id']}: {item['symbol']} | {item['market']}")

    if not rows:
        note("\nnothing to purge — the table already carries only servable codes.")
        if args.apply:
            note("second --apply is a no-op (0 rows), as required.")
        if args.json:
            print(json.dumps({**plan, "applied": False, "deleted": 0}, ensure_ascii=False, indent=2))
        return 0

    if not args.apply:
        note("\ndry-run (read-only): re-run with --apply to back the rows up and delete them.")
        return 0

    with db_cursor() as cur:
        deleted = backup_and_delete(cur, rows, run_id)
        remaining = len(find_unservable_pairs(cur))
        cur.execute(f"SELECT count(*) AS total FROM {BACKUP_TABLE}")
        backed_up = (cur.fetchone() or {}).get("total", 0)

    result = {**plan, "applied": True, "deleted": deleted,
              "remaining_unservable_pairs": remaining, "backup_rows": backed_up}
    if args.json:
        print(json.dumps(result, ensure_ascii=False, indent=2))
    else:
        note(f"\napplied: {deleted} row(s) deleted, backup rows: {backed_up},"
             f" unservable pairs remaining: {remaining}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
