#!/usr/bin/env python3
"""Remove the ``earnings`` rows whose symbol is not a code this calendar serves.

Why
---
Issue #160.  For a delisted/renamed counter Longbridge put its *internal counter
id* into the event's ``symbol`` field (``ST/HK/2967``).  The ingest appended the
market suffix and stored ``ST/HK/2967.HK``: 12 symbols / 13 rows that the search
shows, the watchlist accepts, and every read path then calls unsupported.  The
write side is fixed in ``app/symbol.py`` (``from_lb_calendar_info`` resolves the
counter id, ``normalize_user_symbol`` refuses a non-code); this script cleans up
what the old ingest already wrote.

``is_servable_code`` is the only predicate, so "what this script touches" is
exactly "what the write paths now refuse to create".

Two actions, decided from the data, never from the spelling alone
-----------------------------------------------------------------
For each unservable row the real code is derived from its counter part
(``ST/HK/2967`` → ``2967.HK``) and then:

``delete``
    a servable row already covers the same announcement — same market and date,
    whatever its report type (a ``qf`` release outranks the ``af``/``saf``
    disclosure of the same period, ``app.fiscal.authority_key``) — or the row's
    fiscal period is already represented there, where the schema's unique
    fiscal-identity index forbids a second row.

``rekey``
    nothing servable covers that date or period yet, so the event is kept — its
    ``symbol`` is rewritten to the real code instead.  Deleting it would drop an
    event that has no replacement.

``skip``
    no servable code can be derived (the payload would have to be malformed);
    reported, never touched.

This distinction exists because production is *not* exactly what the Issue
assumed: 11 of the 13 rows have a same-date twin, ``ST/HK/8558.HK 2026-06-25 A``
has none (its real code's only row is 2025-12-04, so the event is re-keyed
instead of dropped), and ``ST/HK/2968.HK 2026-06-29 A`` shares its fiscal period
with the real ``2968.HK 2026-07-28 Q`` row (no room under the unique
fiscal-identity index, so it is backed up and deleted).

Safety
------
* dry-run by default (read-only — no ``CREATE``, no ``UPDATE``, no ``DELETE``);
* ``--apply`` first copies every touched row — whole row, the derived target, the
  action and any ``earnings_estimate_snapshots`` rows that the delete cascades —
  into the append-only table ``earnings_unservable_symbols_backup``;
* the second ``--apply`` is a no-op: the selection is the same predicate, so a
  cleaned row cannot be selected again;
* user watchlist rows still pointing at such a symbol are *reported*, never
  deleted — that is the reader's own list, and the fix for it is ``移除``.

Usage
-----
    python scripts/purge_unservable_symbols.py              # dry-run (read-only)
    python scripts/purge_unservable_symbols.py --json        # machine-readable
    python scripts/purge_unservable_symbols.py --apply       # back up, then clean
"""
from __future__ import annotations

import argparse
import json
import os
import re
import sys
from datetime import datetime, timezone

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from app.db import db_cursor  # noqa: E402
from app.symbol import is_servable_code, normalize  # noqa: E402

BACKUP_TABLE = "earnings_unservable_symbols_backup"
ACTIONS = ("delete", "rekey", "skip")


def derive_servable(symbol: str | None, market: str | None) -> str:
    """The real code an unservable stored spelling points at, or ``""``.

    ``ST/HK/2967`` / ``ST/HK/2967.HK`` → ``2967.HK``; ``ST/US/BRK.B`` →
    ``BRK.B``.  ``normalize`` does the padding/casing, ``is_servable_code``
    decides whether the answer may be stored at all.
    """
    m = str(market or "").strip().upper()
    if m not in ("US", "HK"):
        return ""
    last = str(symbol or "").strip().upper().rsplit("/", 1)[-1]
    last = re.sub(r"\.(?:HK|US)$", "", last, flags=re.IGNORECASE)
    try:
        candidate = normalize(last, m)
    except ValueError:
        return ""
    return candidate if is_servable_code(candidate, m) else ""


def find_unservable_pairs(cur) -> list[tuple[str, str]]:
    """``[(symbol, market)]`` stored in ``earnings`` that cannot be served."""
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


def _existing_target_rows(cur, targets: list[tuple[str, str]]) -> list[dict]:
    if not targets:
        return []
    cur.execute(
        "SELECT id, symbol, market, report_date, report_type, fiscal_year,"
        " fiscal_quarter, is_predicted FROM earnings WHERE (symbol, market) IN %s",
        (tuple(sorted(set(targets))),),
    )
    return [dict(row) for row in cur.fetchall()]


def plan_actions(rows: list[dict], existing: list[dict]) -> list[dict]:
    """Decide ``delete`` / ``rekey`` / ``skip`` for every unservable row.

    ``existing`` are the servable rows at the derived target codes; the decision
    only ever looks at what would collide, never at the row's spelling.
    """
    by_date = {(r["symbol"], r["market"], r["report_date"]) for r in existing}
    fiscal = {(r["symbol"], r["market"], r["fiscal_year"], r["fiscal_quarter"])
              for r in existing
              if not r.get("is_predicted")
              and r.get("fiscal_year") is not None
              and r.get("fiscal_quarter") is not None}
    plans = []
    for row in rows:
        target = derive_servable(row["symbol"], row["market"])
        if not target:
            action, reason = "skip", "no_servable_target"
        elif (target, row["market"], row["report_date"]) in by_date:
            # One announcement can arrive as several events (a ``qf`` release
            # plus its ``af``/``saf`` disclosure, Issue #50); the servable row
            # already carries it, whatever the report type.
            action, reason = "delete", "same_event_servable"
        elif (row.get("fiscal_year") is not None and row.get("fiscal_quarter") is not None
              and not row.get("is_predicted")
              and (target, row["market"], row["fiscal_year"], row["fiscal_quarter"]) in fiscal):
            # The fiscal period already has its servable row; the schema's unique
            # fiscal-identity index means this one cannot be re-keyed.
            action, reason = "delete", "fiscal_period_servable"
        else:
            action, reason = "rekey", "kept_under_real_code"
        plans.append({**row, "target": target, "action": action, "reason": reason})
    return plans


def _snapshot_rows(cur, earning_ids: list[int]) -> list[dict]:
    """``earnings_estimate_snapshots`` rows the DELETE would cascade away."""
    if not earning_ids:
        return []
    cur.execute(
        "SELECT * FROM earnings_estimate_snapshots WHERE earning_id = ANY(%s)"
        " ORDER BY earning_id, captured_at",
        (earning_ids,),
    )
    return [dict(row) for row in cur.fetchall()]


def apply_plans(cur, plans: list[dict], run_id: str) -> dict:
    """Back every touched row up, then delete / re-key it.

    One cursor, one transaction: the backup precedes the mutation, so a failure
    after it leaves the rows untouched (rollback) instead of the reverse.
    """
    from psycopg2.extras import execute_values

    todo = [p for p in plans if p["action"] in ("delete", "rekey")]
    if not todo:
        return {"delete": 0, "rekey": 0}

    deletes = [p for p in todo if p["action"] == "delete"]
    deleted_ids = [p["id"] for p in deletes]
    snapshots = _snapshot_rows(cur, deleted_ids)
    by_earning: dict[int, list[dict]] = {}
    for snap in snapshots:
        by_earning.setdefault(snap["earning_id"], []).append(snap)

    cur.execute(
        f"""CREATE TABLE IF NOT EXISTS {BACKUP_TABLE} (
            id BIGSERIAL PRIMARY KEY,
            earning_id INTEGER NOT NULL,
            symbol TEXT NOT NULL,
            market TEXT NOT NULL,
            action TEXT NOT NULL,
            target_symbol TEXT,
            reason TEXT NOT NULL,
            row_data JSONB NOT NULL,
            related JSONB NOT NULL DEFAULT '[]'::jsonb,
            run_id TEXT NOT NULL,
            purged_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
        )"""
    )
    execute_values(
        cur,
        f"INSERT INTO {BACKUP_TABLE} (earning_id, symbol, market, action,"
        " target_symbol, reason, row_data, related, run_id) VALUES %s",
        [(p["id"], p["symbol"], p["market"], p["action"], p["target"] or None,
          p["reason"], json.dumps(p, ensure_ascii=False, default=str),
          json.dumps(by_earning.get(p["id"], []), ensure_ascii=False, default=str),
          run_id)
         for p in todo],
        template="(%s, %s, %s, %s, %s, %s, %s::jsonb, %s::jsonb, %s)",
        page_size=500,
    )

    deleted = 0
    if deleted_ids:
        cur.execute("DELETE FROM earnings WHERE id = ANY(%s)", (deleted_ids,))
        deleted = cur.rowcount

    rekeyed = 0
    for plan in todo:
        if plan["action"] != "rekey":
            continue
        # The provider gave no name for these rows (the column holds the code),
        # so clear it (an empty string — never NULL: ``company_name`` is ``str``
        # in the response model) and let the usual display-name chain answer
        # instead of printing "0195.HK" as a company name.  The stored spelling
        # may be the unpadded code (``195.HK``), so the test is "is this name
        # just a spelling of the code", not a string comparison.
        name_is_code = (bool(str(plan.get("company_name") or "").strip())
                        and derive_servable(plan.get("company_name"), plan["market"])
                        == plan["target"])
        if name_is_code:
            cur.execute(
                "UPDATE earnings SET symbol = %s, company_name = '',"
                " company_name_en = NULL, updated_at = NOW() WHERE id = %s",
                (plan["target"], plan["id"]),
            )
        else:
            cur.execute(
                "UPDATE earnings SET symbol = %s, updated_at = NOW() WHERE id = %s",
                (plan["target"], plan["id"]),
            )
        rekeyed += 1

    return {"delete": deleted, "rekey": rekeyed}


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="Clean earnings rows whose symbol is not a servable code")
    parser.add_argument("--apply", action="store_true",
                        help="back the rows up, then delete/re-key them")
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
        targets = [(t, row["market"]) for row in rows
                   if (t := derive_servable(row["symbol"], row["market"]))]
        plans = plan_actions(rows, _existing_target_rows(cur, targets))

    counts = {action: sum(1 for p in plans if p["action"] == action) for action in ACTIONS}
    plan_doc = {
        "run_id": run_id,
        "symbols": len(pairs),
        "rows": len(rows),
        "delete": counts["delete"],
        "rekey": counts["rekey"],
        "skip": counts["skip"],
        "watchlist_rows": len(watch),
        "pairs": [{"symbol": s, "market": m} for s, m in pairs],
        "plan": [{"id": p["id"], "symbol": p["symbol"], "market": p["market"],
                  "report_date": str(p["report_date"]), "report_type": p["report_type"],
                  "action": p["action"], "target": p["target"], "reason": p["reason"]}
                 for p in plans],
    }

    if args.json and not args.apply:
        print(json.dumps(plan_doc, ensure_ascii=False, indent=2))
    else:
        note(f"unservable symbols : {len(pairs)}")
        note(f"earnings rows found: {len(rows)}"
             f" (delete {counts['delete']}, re-key {counts['rekey']}, skip {counts['skip']})")
        for p in plans:
            note(f"  {p['action']:<6} {p['symbol']} | {p['market']} | {p['report_date']}"
                 f" | {p['report_type']} | FY{p['fiscal_year']} Q{p['fiscal_quarter']}"
                 f" | row {p['id']} → {p['target'] or '-'} ({p['reason']})")
        if watch:
            note(f"watchlist rows still pointing at them (NOT deleted, remove by hand):"
                 f" {len(watch)}")
            for item in watch:
                note(f"  user {item['user_id']}: {item['symbol']} | {item['market']}")

    if not rows:
        note("\nnothing to clean — the table already carries only servable codes.")
        if args.apply:
            note("second --apply is a no-op (0 rows), as required.")
        if args.json:
            print(json.dumps({**plan_doc, "applied": False,
                              "delete": 0, "rekey": 0}, ensure_ascii=False, indent=2))
        return 0

    if not args.apply:
        note("\ndry-run (read-only): re-run with --apply to back the rows up and clean them.")
        return 0

    with db_cursor() as cur:
        result = apply_plans(cur, plans, run_id)
        remaining = len(find_unservable_pairs(cur))
        cur.execute(f"SELECT count(*) AS total FROM {BACKUP_TABLE}")
        backed_up = (cur.fetchone() or {}).get("total", 0)

    outcome = {**plan_doc, "applied": True, **result,
               "remaining_unservable_pairs": remaining, "backup_rows": backed_up}
    if args.json:
        print(json.dumps(outcome, ensure_ascii=False, indent=2))
    else:
        note(f"\napplied: {result['delete']} row(s) deleted,"
             f" {result['rekey']} row(s) re-keyed, backup rows: {backed_up},"
             f" unservable pairs remaining: {remaining}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
