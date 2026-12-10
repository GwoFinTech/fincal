#!/usr/bin/env python
"""Issue #170: screen which symbols the provider actually publishes a pair for.

One cheap ``financials/estimate`` call per symbol (0.46s measured) against 13.5s for
a full sync, so probing first and syncing only the hits is what makes widening
coverage affordable — a full-universe sync is 36.7 hours, screening is 1.25.

This script **writes only** ``futu_pair_coverage``. It never touches ``earnings``,
``earnings_provider_metrics`` or any read path, so running it can only ever inform
a later sync, never change what the calendar shows.

Resumable by construction: it picks the least-recently-checked symbols, so a run
that stops at its ``--limit`` continues where it left off on the next invocation.
"""
from __future__ import annotations

import argparse
import logging
import os
import sys
import time

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from app import config, futu_webapi  # noqa: E402
from app.db import db_cursor  # noqa: E402
from app.symbol import to_futu_code  # noqa: E402
from scripts.sync_futu import (  # noqa: E402
    FutuRateLimiter,
    FutuStageStats,
    OUTCOME_OK,
    futu_call,
)

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
logger = logging.getLogger(__name__)

OUTCOME_HAS_PAIR = "has_pair"
OUTCOME_NO_PAIR = "no_pair"
OUTCOME_ERROR = "error"

#: How long a verdict we actually received stays trusted.  A provider can start
#: publishing consensus for a symbol it used to skip, so a permanent verdict would
#: freeze coverage at whatever the first pass happened to see.
#:
#: This window deliberately does **not** cover ``error`` rows: a rate limit or a
#: transport failure is not an answer about the symbol, and shelving it for a month
#: cost 80 of 487 screened symbols their coverage (measured).
RECHECK_DAYS = 30

#: The candidate pool: symbols Longbridge has data for that Futu has never paired.
#: ``earnings`` stores symbol and market in separate columns and HK symbols already
#: carry their ``.HK`` suffix while US ones are bare — the probe must not append a
#: second suffix (that produced ``HK.6888.HK`` and 「invalid symbol」 for every HK
#: row, which read exactly like 「Futu has no HK data」).
_CANDIDATES_SQL = """
    SELECT e.symbol, e.market
    FROM earnings e
    WHERE (e.estimate_source = 'longbridge' OR e.actual_source = 'longbridge')
      AND NOT EXISTS (
        SELECT 1 FROM earnings_provider_metrics pm
        WHERE pm.symbol = e.symbol AND pm.market = e.market)
      AND NOT EXISTS (
        SELECT 1 FROM futu_pair_coverage c
        WHERE c.symbol = e.symbol AND c.market = e.market
          -- Only a verdict we actually received is trusted for the recheck
          -- window.  An ``error`` is not an answer: a rate limit or a transport
          -- failure says nothing about the symbol, so it must be retried on the
          -- next run.  Trusting it for 30 days locked 80 rate-limited symbols
          -- out until 2027-01-08 and threw away their coverage for nothing.
          --
          -- The test must read ``<> 'error'`` and not ``= 'error'``: this sits
          -- inside a NOT EXISTS that *excludes* matching rows, so the first
          -- version had the sense backwards and excluded exactly the rows that
          -- needed retrying.
          AND c.outcome <> 'error'
          AND c.checked_at > NOW() - (%s || ' days')::interval)
    GROUP BY e.symbol, e.market
    ORDER BY count(*) DESC, e.symbol
    LIMIT %s
"""

_UPSERT_SQL = """
    INSERT INTO futu_pair_coverage
        (symbol, market, outcome, currency, history_periods, pair_periods,
         period_type, last_error, checked_at)
    VALUES (%s, %s, %s, %s, %s, %s, %s, %s, NOW())
    ON CONFLICT (symbol, market) DO UPDATE SET
        outcome = EXCLUDED.outcome,
        currency = EXCLUDED.currency,
        history_periods = EXCLUDED.history_periods,
        pair_periods = EXCLUDED.pair_periods,
        period_type = EXCLUDED.period_type,
        last_error = EXCLUDED.last_error,
        checked_at = NOW()
"""


def futu_code_for(symbol: str, market: str) -> str:
    """Join the internal form only when the suffix is missing.

    HK rows already read ``0810.HK``; US rows are bare ``CLMT``.  Appending
    unconditionally made ``HK.6888.HK`` and every HK probe came back
    「invalid symbol」 — a probe bug that looked exactly like zero coverage.
    """
    internal = symbol if "." in symbol else f"{symbol}.{market}"
    return to_futu_code(internal)


def screen_one(client, symbol: str, market: str, *, limiter=None, stats=None,
               timeout_seconds: int = 60) -> tuple[str, dict]:
    """One symbol's verdict: ``(outcome, fields)``.

    A pair needs **both** sides and a real currency: half a pair compares nothing,
    and ``unknown`` is not a currency (Issue #148), so neither may count as a hit.

    Calls go through :func:`futu_call` rather than the client directly.  The
    provider quota is per credential, not per process, so a screening run that
    paces itself with a bare ``sleep`` steals quota that ``sync_futu``'s limiter
    cannot see — that is what produced 80 rate-limited ``error`` rows out of 487.
    Going through the shared limiter also means one rejection waits out a window
    and retries instead of being recorded as a verdict.
    """
    code = futu_code_for(symbol, market)
    if limiter is None:
        limiter = FutuRateLimiter()
    if stats is None:
        stats = FutuStageStats()

    def _call():
        return client.get_financials_estimate(
            code, estimate_type="EPS_GAAP", hist_count=20)

    try:
        outcome, data = futu_call(
            code, "estimate", _call, limiter, stats,
            timeout_seconds=timeout_seconds)
    except Exception as exc:  # noqa: BLE001 - screening must record every failure
        return OUTCOME_ERROR, {"last_error": f"{type(exc).__name__}: {exc}"[:300]}

    if outcome != OUTCOME_OK:
        # ``rate_limited`` is the honest label for a quota rejection that survived
        # the retries; it is still an ``error`` row because we never got an answer.
        return OUTCOME_ERROR, {"last_error": str(data)[:300]}

    if not isinstance(data, dict):
        return OUTCOME_ERROR, {"last_error": f"unexpected payload: {type(data).__name__}"}

    history = data.get("history") or []
    currency = data.get("currency")
    pairs = [p for p in history
             if p.get("consensus") is not None and p.get("actual") is not None]
    fields = {
        "currency": currency,
        "history_periods": len(history),
        "pair_periods": len(pairs),
        "period_type": data.get("period_type"),
        "last_error": None,
    }
    if not pairs:
        return OUTCOME_NO_PAIR, fields
    if not currency or str(currency).strip().lower() in ("unknown", ""):
        # A pair quoted in an unknown currency cannot be compared, so it is not a
        # usable hit even though the provider returned numbers (Issue #148).
        fields["last_error"] = "pair returned without a usable currency"
        return OUTCOME_NO_PAIR, fields
    return OUTCOME_HAS_PAIR, fields


def screen_candidates(candidates, client, *, limiter=None, stats=None,
                      pause: float = 0.0, dry_run: bool = False,
                      on_result=None) -> dict[str, int]:
    """Screen a candidate list, stopping early if the breaker trips.

    Split out of :func:`main` so the circuit breaker can be tested by behaviour
    rather than by grepping the source for a ``break``: a source-text guard stayed
    green when the breaker was replaced with ``if False``.

    ``on_result`` receives ``(symbol, market, outcome, fields)`` per symbol and is
    where :func:`main` does the upsert, so the loop itself never touches the
    database and a dry run cannot write.
    """
    counts = {OUTCOME_HAS_PAIR: 0, OUTCOME_NO_PAIR: 0, OUTCOME_ERROR: 0}
    if limiter is None:
        limiter = FutuRateLimiter()
    if stats is None:
        stats = FutuStageStats()

    for i, (symbol, market) in enumerate(candidates, start=1):
        outcome, fields = screen_one(client, symbol, market,
                                     limiter=limiter, stats=stats)
        counts[outcome] += 1
        if on_result is not None:
            on_result(symbol, market, outcome, fields)
        if stats.rate_limited:
            # The shared limiter already waited out a window per retry and the
            # circuit breaker still tripped: continuing would burn quota that the
            # real sync needs, so stop and let the next run resume.
            logger.error(
                "stopping early at %d/%d: the provider kept refusing requests "
                "(%d consecutive); %d symbols are left for the next run",
                i, len(candidates), stats.consecutive_rate_limited,
                len(candidates) - i)
            break
        if pause:
            time.sleep(pause)
    return counts


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--limit", type=int, default=200,
                        help="how many symbols to screen this run (default 200)")
    parser.add_argument("--recheck-days", type=int, default=RECHECK_DAYS,
                        help=f"trust a verdict this long (default {RECHECK_DAYS})")
    parser.add_argument("--pause", type=float, default=0.3,
                        help="extra floor between symbols, on top of the shared "
                             "sliding-window limiter; the provider quota is per "
                             "credential, so this only needs to keep screening "
                             "from starving the real sync")
    parser.add_argument("--dry-run", action="store_true",
                        help="probe and report, write nothing")
    args = parser.parse_args()

    client = futu_webapi.create_client()
    if client is None:
        logger.error("no Futu client (credentials missing); nothing screened")
        return 2

    with db_cursor() as cur:
        cur.execute(_CANDIDATES_SQL, (str(args.recheck_days), args.limit))
        # ``db_cursor`` yields dict rows, so index access raises KeyError: 0.
        candidates = [(row["symbol"], row["market"]) for row in cur.fetchall()]
    if not candidates:
        logger.info("nothing left to screen (every candidate has a fresh verdict)")
        return 0

    logger.info("screening %d symbol(s), pause %.1fs, dry_run=%s",
                len(candidates), args.pause, args.dry_run)

    limiter = FutuRateLimiter()
    stats = FutuStageStats()
    started = time.monotonic()
    seen = {"n": 0}

    def _record(symbol, market, outcome, fields):
        seen["n"] += 1
        if not args.dry_run:
            with db_cursor() as cur:
                cur.execute(_UPSERT_SQL, (
                    symbol, market, outcome, fields.get("currency"),
                    fields.get("history_periods"), fields.get("pair_periods"),
                    fields.get("period_type"), fields.get("last_error"),
                ))
        logger.info("[%d/%d] %-14s %-9s pairs=%s cur=%s %s",
                    seen["n"], len(candidates), futu_code_for(symbol, market),
                    outcome, fields.get("pair_periods", "-"),
                    fields.get("currency", "-"),
                    (fields.get("last_error") or "")[:70])

    counts = screen_candidates(
        candidates, client, limiter=limiter, stats=stats,
        pause=args.pause, on_result=_record)

    elapsed = time.monotonic() - started
    logger.info("screened %d in %.0fs (%.2fs/symbol): %s",
                seen["n"], elapsed, elapsed / max(seen["n"], 1), counts)
    logger.info("limiter: %d retries, %d rate-limited calls, %.0fs spent waiting",
                stats.retries, stats.rate_limited_calls, limiter.waited_seconds)
    if not args.dry_run:
        with db_cursor() as cur:
            cur.execute("SELECT outcome, count(*) AS n FROM futu_pair_coverage GROUP BY 1")
            logger.info("coverage table now: %s",
                        {row["outcome"]: row["n"] for row in cur.fetchall()})
    return 0


if __name__ == "__main__":
    sys.exit(main())
