"""API routes for watchlist management and earnings data.

Issue #7: layer cache for earnings and popular stocks.
OpenAPI: all endpoints have response_model for schema generation.
"""
import logging
from typing import Literal
from fastapi import APIRouter, Depends, HTTPException
from datetime import date, timedelta
from ..auth import get_current_user, ensure_user
from .. import db, config
from ..company_name import display_name
from ..symbol import (
    canonical_code,
    market_of,
    normalize,
    normalize_user_symbol,
    rmb_counter_primary,
    sort_key,
    resolve_stored_rows,
)
from ..layer_cache import LayerCache
from ..errors import AppError, NotFoundError, ForbiddenError
from ..schemas import (
    AppConfig, UserResponse, WatchlistItem, WatchlistAddResult,
    WatchlistRemoveResult, EarningItem, DecisionResponse, PopularStocks,
    SearchItem, SystemUniverse,
)

router = APIRouter(prefix="/api", tags=["api"])

logger = logging.getLogger(__name__)

# Per-endpoint caches. The default symbol universe lives in app.universe (Issue
# #58) with its own TTL, so /api/popular no longer wraps it in a second,
# hour-long cache that could outlive an upstream change.
# `name` is the metrics label this cache reports under (Issue #83); it is a
# constant, never the per-user key used below.
_earnings_cache = LayerCache(
    default_ttl=120.0,
    stale_ttl=1800.0,
    name="earnings",
    # Bounded, LRU (Issue #86): the key contains caller-chosen dates, so without
    # a cap every distinct window would pin its payload (up to ~2 MiB) in the
    # process forever. The bound matches the iCal feed cache's slot count.
    max_entries=config.EARNINGS_CACHE_MAX_ENTRIES,
)


def invalidate_calendar_caches() -> None:
    """Drop the cached ``/api/earnings`` responses (Issues #58, #72).

    Two writers change the symbol set a cached default-calendar response was
    built from, and both must be visible on the next request instead of after
    the 120s TTL — the cached body alone would keep the old set:

    * :func:`app.universe.invalidate_symbol_universe` after an admin watchlist
      mutation (the universe changed, Issue #58);
    * the user watchlist write paths below (the default view folds the caller's
      own watchlist symbols in, Issue #72).
    """
    _earnings_cache.invalidate()


def _watchlist_key(symbol: str, market: str) -> tuple[str, str]:
    """Canonical ``(symbol, market)`` for a user watchlist write (Issue #117).

    Both write paths shared a hand-written guard and then called ``normalize``,
    and the two disagreed about ``0700.US`` (guard: US, normalizer: a bare
    numeric code) — the uncaught ``ValueError`` became a 500.  The decision now
    lives in one place, and every refusal carries a stable, language-neutral
    code with a 400 (the same codes ``DELETE`` already answered, so no client
    contract changes for an input it already handled).
    """
    try:
        return normalize_user_symbol(symbol, market)
    except ValueError as exc:
        code = str(exc) or "invalid_symbol"
        details = {
            "invalid_market": "market must be US or HK",
            "symbol_required": "symbol is required",
            "symbol_market_mismatch": "symbol suffix does not match the requested market",
            "symbol_invalid": "symbol is not a code this service can serve",
        }.get(code, "invalid symbol")
        raise AppError(code, details, 400) from None


def _validate_window(start: date, end: date, limit_days: int | None = None) -> None:
    """Reject a calendar window that is inverted or wider than the bound.

    The endpoint's ``start``/``end`` are raw ``date`` query parameters, so the
    caller controls both the cache key and the size of the cached payload
    (Issue #86). ``EARNINGS_MAX_WINDOW_DAYS`` keeps a single request inside the
    horizons the product actually shows (default view:
    ``CALENDAR_FORWARD_DAYS`` ahead; watchlist view: the same), and spans the
    one legitimate backwards reach — the calendar's previous month.

    Both failures answer 422 with the language-neutral code ``invalid_window``
    so the client can render its own wording.
    """
    if start > end:
        raise AppError(
            "invalid_window",
            "start must not be after end",
            422,
        )
    span_days = (end - start).days
    limit = config.EARNINGS_MAX_WINDOW_DAYS if limit_days is None else limit_days
    if span_days > limit:
        raise AppError(
            "invalid_window",
            f"window spans {span_days} days, limit is {limit}",
            422,
        )


def _symbol_scope(symbol: str) -> tuple[str, str]:
    """Canonical ``(symbol, market)`` for a symbol-scoped earnings read (Issue #134).

    The database stores HK codes padded and US codes bare, and callers type the
    code they see on the site (``0700.HK`` / ``AAPL`` / ``700``), so the same
    ``canonical_code`` + ``market_of`` pair the rest of the read paths use turns
    the parameter into the two columns the query filters on. A code this product
    cannot serve is refused with a language-neutral code instead of silently
    matching nothing (an empty calendar looks like "this company never
    reports").
    """
    code = canonical_code(symbol)
    market = market_of(code) if code else None
    if not code or not market:
        raise AppError("invalid_symbol", f"unsupported symbol {symbol!r}", 422)
    return code, market


@router.get("/config", response_model=AppConfig)
def api_config():
    """Public config (no auth required)."""
    return {
        "auth_login_url": config.AUTH_LOGIN_URL,
    }


@router.get("/me", response_model=UserResponse)
def api_me(user=Depends(get_current_user)):
    """Get current user info + ical token."""
    fincal_user = ensure_user(user["id"], user["email"], user["name"])
    return {
        "id": fincal_user["id"],
        "portal_user_id": fincal_user["portal_user_id"],
        "email": fincal_user["email"],
        "name": fincal_user["name"],
        "role": user["role"],
        "is_admin": user["role"].strip().lower() == "admin",
        "ical_token": fincal_user["ical_token"],
        "ical_url": f"{config.ICAL_BASE_URL}/ical/{fincal_user['ical_token']}",
    }


@router.get("/watchlist", response_model=list[WatchlistItem])
def api_watchlist(user=Depends(get_current_user)):
    """Get user's watchlist."""
    fincal_user = ensure_user(user["id"], user["email"], user["name"])
    with db.db_cursor() as cur:
        cur.execute(
            "SELECT symbol, market FROM watchlist WHERE user_id = %s ORDER BY market, symbol",
            (fincal_user["id"],),
        )
        return [dict(row) for row in cur.fetchall()]


@router.post("/watchlist", response_model=WatchlistAddResult)
def api_add_watchlist(symbol: str, market: str = "US", user=Depends(get_current_user)):
    """Add a stock to watchlist."""
    fincal_user = ensure_user(user["id"], user["email"], user["name"])
    # One validation contract for both write paths (Issue #117): the guard and
    # the normalizer must agree, every refusal is a client error with a stable
    # code, and an empty code can never become a stored row.
    normalized, market = _watchlist_key(symbol, market)
    with db.db_cursor() as cur:
        cur.execute(
            """INSERT INTO watchlist (user_id, symbol, market) VALUES (%s, %s, %s)
            ON CONFLICT (user_id, symbol, market) DO NOTHING RETURNING *""",
            (fincal_user["id"], normalized, market),
        )
        row = cur.fetchone()
    from .ical import invalidate_ical_cache
    # The feed cache is keyed by the FinCal user id, not by the credential
    # (Issue #112), so invalidating must name the user whose watchlist changed.
    invalidate_ical_cache(fincal_user["id"])
    # The default calendar view folds this user's own watchlist into its symbol
    # set (see _fetch below), so the response cached for the caller has to go as
    # well — the watchlist page reads live and would otherwise disagree with the
    # calendar about the symbol just added for up to 120s (Issue #72).
    invalidate_calendar_caches()
    return dict(row) if row else {"status": "already_exists"}


@router.delete("/watchlist", response_model=WatchlistRemoveResult)
def api_remove_watchlist(symbol: str, market: str = "US", user=Depends(get_current_user)):
    """Remove a stock from watchlist."""
    fincal_user = ensure_user(user["id"], user["email"], user["name"])
    # Same contract as POST (Issues #66/#108/#117): a request that cannot name a
    # stored row is a client error (400), not a 500 from ``normalize()`` raising
    # ``ValueError``, and not a silent 200 either.
    normalized, market = _watchlist_key(symbol, market)
    with db.db_cursor() as cur:
        cur.execute(
            "DELETE FROM watchlist WHERE user_id = %s AND symbol = %s AND market = %s",
            (fincal_user["id"], normalized, market),
        )
        # ``rowcount`` decides the answer: this used to return "removed" for a
        # symbol that was never there, which is the same false success Issue #82
        # removed from the UI, one layer down.
        removed = cur.rowcount
    if not removed:
        raise AppError("watchlist_entry_not_found", "watchlist entry not found", 404)
    from .ical import invalidate_ical_cache
    invalidate_ical_cache(fincal_user["id"])  # by user, not token (Issue #112)
    # Same reason as in api_add_watchlist: a removed symbol must not linger on
    # the calendar (Issue #72).
    invalidate_calendar_caches()
    return {"status": "removed"}


def _watchlist_scope(user_id: int, *, context: str) -> tuple[list[str], list[str]]:
    """The caller's own watchlist as ``(symbols, markets)`` for a scoped read.

    One definition serves ``/api/earnings?watchlistOnly=true`` and
    ``/api/export?watchlistOnly=true`` (Issue #159): the file a reader downloads
    must come from the same symbol set as the grid they were looking at, not
    from the default universe. Unservable stored rows are skipped, never raised
    (Issue #108), and the caller decides what an empty scope means.
    """
    with db.db_cursor() as cur:
        cur.execute(
            "SELECT symbol, market FROM watchlist WHERE user_id = %s",
            (user_id,),
        )
        rows = cur.fetchall()
    resolved = resolve_stored_rows(rows, context=context)
    symbols = [sym for sym, _ in resolved]
    markets = list(dict.fromkeys(mkt for _, mkt in resolved))
    return symbols, markets


def _default_scope(user_id: int, *, context: str) -> tuple[list[str], list[str]]:
    """The default calendar/export scope: system universe ∪ caller's watchlist.

    One definition serves `/api/earnings` (default view) and `/api/export`
    (default export), so the file a reader downloads holds the same symbols
    as the grid on screen (Issue #72 / #159 / #177). The universe keeps a
    stable order (``dict.fromkeys``), watchlist symbols already in the
    universe are not repeated, and unservable stored rows are skipped, never
    raised (Issue #108).
    """
    from ..universe import popular_stocks

    universe_us, universe_hk = popular_stocks()
    symbols = list(dict.fromkeys([*universe_us, *universe_hk]))
    markets = ["US", "HK"]
    mine_symbols, mine_markets = _watchlist_scope(user_id, context=context)
    for symbol in mine_symbols:
        if symbol not in symbols:
            symbols.append(symbol)
    for market in mine_markets:
        if market not in markets:
            markets.append(market)
    return symbols, markets


@router.get("/earnings", response_model=list[EarningItem])
def api_earnings(
    start: date | None = None,
    end: date | None = None,
    watchlistOnly: bool = False,
    symbol: str | None = None,
    user=Depends(get_current_user),
):
    """Get earnings calendar data with layer cache (Issue #7)."""
    from ..earnings import fetch_earnings_from_db

    fincal_user = ensure_user(user["id"], user["email"], user["name"])

    if start is None:
        start = date.today() - timedelta(days=7)
    if end is None:
        # Keep the default window on the shared calendar horizon instead of a
        # local literal: a caller that omits `end` used to get 90 days while the
        # watchlist view and the iCal feed reached 420 (Issue #59).
        end = date.today() + timedelta(days=config.CALENDAR_FORWARD_DAYS)

    # The window is both cache-key material and the size of the payload, so it
    # is validated before either is used (Issue #86): an unbounded
    # ``start``/``end`` pair let one authenticated caller create an unlimited
    # number of ~2 MiB cache entries (a ten-year window was accepted and cached
    # as-is). Rejections carry the language-neutral code ``invalid_window``;
    # bulk history remains available through ``/api/export``.
    # Issue #134: one symbol's past quarters is a different question from a
    # month of the calendar, and the read that answers it stays the same read —
    # `fetch_earnings_from_db` already filters by symbol. The scope gets its own
    # bound (`EARNINGS_HISTORY_MAX_WINDOW_DAYS`), because a dozen rows do not
    # justify the universe-wide payload limit.
    if symbol:
        code, market = _symbol_scope(symbol)
        _validate_window(start, end, config.EARNINGS_HISTORY_MAX_WINDOW_DAYS)
        history_key = f"earnings:history:{code}:{market}:{start}:{end}"

        def _fetch_one():
            return fetch_earnings_from_db(
                symbols=[code], markets=[market], start=start, end=end
            )

        data, _entry = _earnings_cache.get_or_refresh(history_key, _fetch_one, ttl=120.0)
        return data

    _validate_window(start, end)

    cache_key = f"earnings:{start}:{end}:{watchlistOnly}:{fincal_user['id']}"
    # The key is per user, so any writer that changes this user's symbol set must
    # drop it (invalidate_calendar_caches) or the calendar keeps the old body
    # (Issue #72).

    if watchlistOnly:
        # A stored row that cannot be served is skipped (and logged once), never
        # raised: one legacy spelling used to 500 the whole view (Issue #108).
        symbols, markets = _watchlist_scope(
            fincal_user["id"], context="GET /api/earnings?watchlistOnly=true"
        )
        if not symbols:
            return []
        return fetch_earnings_from_db(symbols=symbols, markets=markets, start=start, end=end)
    else:
        def _fetch():
            all_symbols, all_markets = _default_scope(
                fincal_user["id"], context="GET /api/earnings"
            )
            return fetch_earnings_from_db(symbols=all_symbols, markets=all_markets, start=start, end=end)

        data, entry = _earnings_cache.get_or_refresh(cache_key, _fetch, ttl=120.0)
        return data


@router.get("/earnings/{earning_id}/decision", response_model=DecisionResponse)
def api_earning_decision(earning_id: int, user=Depends(get_current_user)):
    """Decision-support facts with source-specific unavailable states, never synthetic values."""
    from ..earnings import fetch_earning_with_history
    from ..phase3 import (build_decision_metrics, growth_trend,
                          merge_provider_growth, revision_trend)

    ensure_user(user["id"], user["email"], user["name"])
    # Issue #118: the row and its history come from the same read boundary as the
    # calendar, both exports and the iCal feed, so this panel can neither publish
    # an actual the list withholds nor count a quarter that has not reported.
    earning, history = fetch_earning_with_history(earning_id)
    if not earning:
        raise NotFoundError("earning")
    with db.db_cursor() as cur:
        cur.execute("SELECT captured_at,eps_estimate,revenue_estimate,source FROM earnings_estimate_snapshots WHERE earning_id=%s ORDER BY captured_at", (earning_id,))
        snapshots = [dict(row) for row in cur.fetchall()]
        cur.execute("SELECT currency_symbol,target_price,strong_buy,buy,hold,underperform,sell,recommendation,provider_updated_at,fetched_at,source FROM earnings_institution_ratings WHERE symbol=%s AND market=%s AND source='longbridge'", (earning["symbol"], earning["market"]))
        rating = cur.fetchone()
        cur.execute("SELECT status,reason,source,checked_at FROM earnings_guidance_status WHERE symbol=%s AND market=%s AND source='longbridge'", (earning["symbol"], earning["market"]))
        guidance = cur.fetchone()
        # Issue #146: the provider stores period-over-period growth per statement
        # line, which this app's own history cannot reproduce for ~97% of symbols.
        # The row for *this* period feeds the panel; the last 8 feed the trend.
        cur.execute("""
            SELECT fiscal_year, fiscal_quarter, revenue_yoy, eps_yoy, revenue_qoq, eps_qoq,
                   revenue_base, eps_base, reason, source
            FROM earnings_growth
            WHERE symbol=%s AND market=%s
            ORDER BY fiscal_year DESC, fiscal_quarter DESC
            LIMIT 8
        """, (earning["symbol"], earning["market"]))
        growth_rows = [dict(row) for row in cur.fetchall()]
    metrics = build_decision_metrics(history, earning_id)
    provider_row = next(
        (row for row in growth_rows
         if row["fiscal_year"] == earning.get("fiscal_year")
         and row["fiscal_quarter"] == earning.get("fiscal_quarter")), None)
    metrics["actual_growth"] = merge_provider_growth(metrics["actual_growth"], provider_row)
    return {
        "status": "available", "revision_trend": revision_trend(snapshots),
        "institution_rating": dict(rating) if rating else {"status": "unavailable", "source": "longbridge"},
        "guidance": dict(guidance) if guidance else {"status": "unavailable", "reason": "longbridge_guidance_endpoint_unavailable", "source": "longbridge"},
        **metrics,
        "actual_growth_trend": growth_trend(growth_rows),
        "provenance": {"revision_trend": "earnings_estimate_snapshots / Longbridge finance-calendar", "institution_rating": "Longbridge institution-rating", "actual_growth": "earnings actuals (Longbridge/Futu as recorded); a period pair is only compared when both actuals share a declared currency and basis. Where the provider reports its own yoy/qoq for the statement line (Futu), that figure is shown instead of the recomputed ratio — `actual_growth.source` says which one you are looking at", "actual_growth_trend": "earnings_growth (provider yoy per statement line; a period whose currency or basis changed is withheld with a reason)", "price_reaction": "unavailable: no reliable provider configured", "beat_miss_streak": "earnings actuals + the estimate recorded at the time; a quarter is only counted when its own estimate/actual pair is comparably attributed"},
    }


@router.get("/popular", response_model=PopularStocks)
def api_popular(user=Depends(get_current_user)):
    """Get the list of popular stocks shown by default (Issue #7).

    Served straight from the live universe accessor (Issue #58): its TTL is the
    one that governs how fresh this answer is, so an upstream add/remove cannot
    hide behind a second, longer-lived cache.
    """
    from ..universe import popular_stocks_by_market

    return popular_stocks_by_market()


# ── System universe: read-only view of the default watchlist ────────────────
#
# Every user's calendar, export and iCal feed is built from one symbol range:
# the configured watchlist source (``WATCHLIST_SOURCE``).  Until now only an
# admin could see what that range *is* — ``/api/admin/overview`` — so a normal
# user could not tell whether a missing symbol was never tracked or simply had
# no upcoming report, and could not explain 「为什么日历里只有这些公司」.
#
# This endpoint answers that for any signed-in user, and it is read-only by
# construction: there is no mutation counterpart under ``/api`` (the editable
# list stays admin-only at ``/api/admin/watchlist``).  It reads the same
# ``app.universe`` accessor the calendar uses, so it cannot drift from what is
# actually served, and it reports each symbol's origin so a user can tell
# FinCal's own additions apart from the shared upstream list.
#
# One display name per ``(symbol, market)``, shared by the search list and the
# read-only system-universe view: the newest *provider* row's spelling, with the
# ``stock_names`` cache as fallback.  Which of the two a reader actually sees is
# ``company_name.display_name`` (Issue #139): both columns leave the statement and
# the rule is applied once, in Python, so this list, the calendar and the iCal
# feed cannot pick differently.
_AUTHORITATIVE_NAME_CTE = """authoritative_name AS (
    SELECT DISTINCT ON (symbol, market) symbol, market, company_name
    FROM earnings
    WHERE company_name IS NOT NULL AND company_name <> ''
    ORDER BY symbol, market, (COALESCE(date_source, '') = 'algorithm'),
             report_date DESC, id DESC
)"""

# Same index the search list reads (Issue #162): the universe page needs the display
# name of ~118 codes and used to derive it from the 44k-row `earnings` table.
_UNIVERSE_NAME_SQL = """
SELECT p.symbol, p.market, d.row_name, d.cached_name
FROM unnest(%(symbols)s::text[], %(markets)s::text[]) AS p(symbol, market)
LEFT JOIN symbol_search_dim d ON d.symbol = p.symbol AND d.market = p.market
"""


def _managed_codes() -> set[str] | None:
    """``{'US:AAPL', 'HK:0700.HK'}`` of the FinCal-managed symbols.

    ``None`` when the managed table cannot be read: the universe itself is still
    answerable, so the origin column degrades to "unknown" instead of failing the
    whole view.
    """
    from ..symbol import bare_ticker

    try:
        with db.db_cursor() as cur:
            cur.execute("SELECT symbol, market FROM managed_watchlist")
            rows = cur.fetchall()
    except Exception as exc:
        logger.warning("system universe: managed watchlist unreadable: %s", exc)
        return None
    codes: set[str] = set()
    for row in rows:
        market = (row["market"] or "").strip().upper()
        raw = (row["symbol"] or "").strip().upper()
        if not raw:
            continue
        codes.add(f"{market}:{normalize(bare_ticker(raw), market) if market == 'HK' else bare_ticker(raw)}")
    return codes


def _universe_names(pairs: list[tuple[str, str]]) -> dict[tuple[str, str], str]:
    """Display names for the universe, one per ``(symbol, market)``.

    Same precedence the search list uses (``_AUTHORITATIVE_NAME_CTE`` plus the
    cache, through ``company_name.display_name``): the newest provider row's
    spelling normally, the Chinese cached name when only the provider's Latin one
    exists (Issue #139).  A failure here only costs the names — the range itself
    is what the page is for.
    """
    if not pairs:
        return {}
    try:
        with db.db_cursor() as cur:
            cur.execute(_UNIVERSE_NAME_SQL, {
                "symbols": [pair[0] for pair in pairs],
                "markets": [pair[1] for pair in pairs],
            })
            rows = cur.fetchall()
    except Exception as exc:
        logger.warning("system universe: name lookup failed: %s", exc)
        return {}
    return {(row["symbol"], row["market"]): display_name(row["row_name"], row["cached_name"])
            for row in rows}


@router.get("/universe", response_model=SystemUniverse)
def api_universe(user=Depends(get_current_user)):
    """The default watchlist range the whole system tracks (read-only)."""
    from ..universe import popular_stocks, universe_status
    from ..watchlist import source_description

    us, hk = popular_stocks()
    status = universe_status()
    # Issue #93: this endpoint serves every signed-in user, so it describes the
    # source in coarse terms — the admin overview keeps the exact host/port/name.
    description = source_description(include_location=False)

    pairs = sorted([(symbol, "US") for symbol in us] + [(symbol, "HK") for symbol in hk],
                   key=lambda pair: (pair[1], sort_key(pair[0])))
    managed = _managed_codes()
    names = _universe_names(pairs)

    items = []
    for symbol, market in pairs:
        origin = None
        if managed is not None:
            origin = "managed" if f"{market}:{symbol}" in managed else "shared"
        items.append({
            "symbol": symbol,
            "market": market,
            "company_name": names.get((symbol, market), ""),
            "origin": origin,
        })

    return {
        **description,
        "source": status.get("source") or "",
        "stale": bool(status.get("stale")),
        "error_code": status.get("error_code"),
        "updated_at": status.get("last_success_at"),
        "fetched_at": status.get("fetched_at"),
        "counts": {"US": len(us), "HK": len(hk), "total": len(us) + len(hk)},
        "items": items,
        "skipped": list(status.get("skipped_symbols") or []),
    }


# ── Watchlist search (Issue #69) ────────────────────────────────────────────
#
# `/api/search` is the watchlist page's only add-candidate source, so one code has
# to come back as one candidate.  The previous statement selected
# `DISTINCT symbol, market, company_name` straight off `earnings`, and that name is
# a *row-level* display field: Longbridge and Futu each write their own spelling and
# a rename leaves the older rows behind, so `DISTINCT` emitted the same symbol once
# per spelling (`0700.HK TENCENT` and `0700.HK 腾讯控股`, 43/112 of the visible
# universe).  Worse, `ORDER BY market, symbol` ranked a name-substring hit exactly
# like an exact code hit under the same `LIMIT 20`, so `q=META` was drowned by
# `MetaLight` / `Ardagh Metal Packaging` / … and the symbol itself fell out of view.
#
# The statement now:
#   * keeps one row per `(symbol, market)`;
#   * displays the name the rest of the product already shows for that symbol — the
#     newest *provider* row's spelling.  Algorithm-owned rows are ranked last because they
#     merely copy a provider name, and a symbol's newest rows are its predictions (the
#     ordering rule `predict_earnings._COMPANY_NAME_SQL` uses, Issue #68).  The
#     `stock_names` cache (Kurumi > Longbridge > Futu, `app/company_name.py`) is the
#     fallback for a symbol whose own rows never carried a name, and — when it holds
#     the Chinese name while the rows only have the provider's Latin one — the name the
#     reader actually sees, through `company_name.display_name` (Issue #139).  Both
#     columns leave the statement and the rule is applied once, in Python: naming this
#     list from the cache first instead would print a second spelling beside the one the
#     calendar and the watchlist use — 23 of today's 65 multi-spelling symbols differ
#     that way, and 21 of the 112 visible symbols would answer a code search with a name
#     their calendar events never show;
#   * still *finds* a symbol by any spelling that is attached to it anywhere — its own
#     rows (including a rename it no longer uses) or its cached name — so narrowing the
#     display name does not narrow the search;
#   * orders the matches by relevance — exact *canonical* code, exact code,
#     code prefix, code substring, then name-only — with `market, symbol` keeping
#     each tier stable.
#
# The code tier reads the query through `symbol.canonical_code` (Issue #136):
# `ILIKE` alone matched the typed text literally, so the write path's own
# accepted spellings (`00700`, `09988`, `AAPL.US`, `US.AAPL` — what Futu and
# Longbridge display) searched to zero rows while `POST /api/watchlist` stored
# them happily.  `_search_pattern` stays literal; the canonical spelling joins
# the `WHERE` as an equality and outranks every substring tier, which also puts
# `0700.HK` ahead of `7001.HK` for `q=700`.  `%(canon)s` is `NULL` for a name
# query, and `symbol = NULL` is `NULL` — never true — so a name search keeps
# exactly the ladder it had.
# Issue #162: the candidate rows come from `symbol_search_dim` (app/search_index.py)
# instead of being derived from `earnings` per keystroke. The four match tiers are
# unchanged — only the fourth one reads a precomputed column (`name_blob`, every
# spelling the code has carried) instead of a correlated subquery over 44k rows.
_SEARCH_SQL = """
SELECT symbol, market, row_name, cached_name
FROM symbol_search_dim
WHERE symbol ILIKE %(like)s
   OR symbol = %(canon)s
   OR COALESCE(row_name, cached_name) ILIKE %(like)s
   OR cached_name ILIKE %(like)s
   OR name_blob ILIKE %(like)s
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


def _search_pattern(q: str) -> str:
    """The user's text as a literal LIKE pattern (Issue #69).

    `%` and `_` are LIKE metacharacters; unescaped, typing `_` in the search box
    would match any character and a bare `%` would return the first page of the
    whole table.  Backslash is PostgreSQL's default LIKE escape character.
    """
    escaped = q.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")
    return f"%{escaped}%"


def _annotate_rmb_counters(cur, results: list[dict]) -> None:
    """Label a search row that is the RMB counter of a tracked main-board code.

    Issue #161: HKEX's dual-counter scheme gives a listing a second, RMB-denominated
    counter under ``8xxxx`` (``80700.HK`` for ``0700.HK``), and the providers return
    both, so `earnings` holds two "companies" that are really one.  The counter is
    not a duplicate to be merged away — it quotes in CNY, its EPS is usually absent
    and its revenue can legitimately differ from the board's (Issue #54 showed what
    deleting five-digit codes costs) — but a reader who sees ``80700.HK TENCENT-R``
    beside ``0700.HK 腾讯控股`` has no way to know they are the same company.

    So the row keeps its identity and gains one fact, ``primary_symbol``, and only
    when that fact is verifiable: the shape rule (:func:`rmb_counter_primary`)
    proposes ``0700.HK``, and the calendar must actually hold it.  One indexed
    ``symbol = ANY(...)`` lookup for the whole page (only when a counter is in the
    results), the same statement shape the read path already uses elsewhere.  A
    counter whose main-board code is *not* tracked is left exactly as it was.
    """
    candidates = []
    for item in results:
        primary = rmb_counter_primary(item.get("symbol"), item.get("market"))
        if primary:
            candidates.append(primary)
    if not candidates:
        return
    cur.execute(
        "SELECT DISTINCT symbol FROM earnings WHERE symbol = ANY(%s)",
        (sorted(set(candidates)),),
    )
    tracked = {row["symbol"] for row in cur.fetchall()}
    for item in results:
        primary = rmb_counter_primary(item.get("symbol"), item.get("market"))
        if primary and primary in tracked:
            item["primary_symbol"] = primary


def search_stocks(cur, q: str, limit: int = 20) -> list[dict]:
    """One row per symbol matching ``q``, most relevant first (Issue #69).

    ``q`` is matched both literally and as the canonical code it would be stored
    as (Issue #136), so ``00700`` finds ``0700.HK`` and ``AAPL.US`` finds ``AAPL``.
    The displayed name is ``company_name.display_name`` of the row spelling and
    the cache (Issue #139): searching 波音 answers ``BA 波音``, not ``BA Boeing``.
    An ``8xxxx.HK`` RMB counter additionally carries ``primary_symbol`` when the
    main-board code is tracked (Issue #161, :func:`_annotate_rmb_counters`).
    """
    like = _search_pattern(q)
    cur.execute(_SEARCH_SQL, {
        "like": like,
        "prefix": like[1:] if len(like) > 1 else like,   # strip the leading wildcard
        "exact": q.strip(),
        "canon": canonical_code(q),
        "limit": limit,
    })
    results = []
    for row in cur.fetchall():
        item = dict(row)
        item["company_name"] = display_name(item.pop("row_name", None),
                                           item.pop("cached_name", None))
        results.append(item)
    _annotate_rmb_counters(cur, results)
    return results


@router.get("/search", response_model=list[SearchItem])
def api_search_stocks(q: str, user=Depends(get_current_user)):
    """Search the earnings universe for stocks to add to the watchlist.

    One source only: the `earnings` table (Issue #71).  The endpoint used to
    fall back to `longbridge stock-search` when the table had no match, but no
    such subcommand exists in the Longbridge CLI — the installed one exposes
    `finance-calendar`, `static`, `consensus`, `forecast-eps` and
    `institution-rating`, none of which search by keyword.  The branch could
    therefore never succeed (inside the service image the binary is not even
    present) and its failure was swallowed by a bare ``except: pass``, so "the
    fallback failed" and "the universe really has no match" were
    indistinguishable from the outside.  Removing it keeps the endpoint honest
    about where its answers come from; `tests/test_search_dedupe.py` now checks
    every ``longbridge <subcommand>`` the code calls against the real CLI, so a
    command name can no longer drift out of existence unnoticed.

    A miss is logged instead of silently returning ``[]``, which is what made
    the old dead branch invisible: `logger.info` carries the query (and its
    length), never the caller.
    """
    with db.db_cursor() as cur:
        results = search_stocks(cur, q)

    if not results:
        logger.info("search: no universe match for q=%r (len=%d)", q, len(q or ""))

    return results


#: The canonical CSV column order, used only when an export has no rows.
#: Must stay equal to the column order of a populated export (Issue #159 test).
EXPORT_FALLBACK_FIELDS: tuple[str, ...] = (
    "id", "symbol", "market", "company_name", "report_date", "report_type",
    "fiscal_year", "fiscal_quarter", "eps_estimate", "eps_actual",
    "revenue_estimate", "revenue_actual", "before_after", "updated_at",
    "is_predicted", "date_source", "date_status", "estimate_source",
    "estimate_as_of", "estimate_currency", "estimate_basis",
    "actual_source", "actual_as_of", "actual_currency", "actual_basis",
    "company_name_en", "consensus_currency", "consensus_eps_gaap",
    "consensus_eps_adjusted", "consensus_revenue", "consensus_ebit",
    "consensus_net_income", "consensus_normalized_net_income",
    "consensus_fetched_at", "estimate_collected_at",
    "comparison_unavailable_reason",
    # Issue #147: provenance of the pair the beat/miss was computed from,
    # when it came from the provider's own consensus instead of the
    # row's estimate/actual columns.
    "ebit_pair_estimate", "ebit_pair_actual", "ebit_pair_currency",
    "ebit_pair_analysts", "ebit_pair_source",
    "net_income_pair_estimate", "net_income_pair_actual",
    "net_income_pair_currency", "net_income_pair_analysts",
    "net_income_pair_source",
    "eps_pair_estimate", "eps_pair_actual", "eps_pair_currency",
    "eps_pair_analysts", "eps_pair_source",
    "revenue_pair_estimate", "revenue_pair_actual", "revenue_pair_currency",
    "revenue_pair_analysts", "revenue_pair_source",
    # Issue #176: provider's own estimate YoY ratios, part of EarningItem.
    "estimate_eps_yoy", "estimate_revenue_yoy",
)


@router.get("/export")
def api_export(
    start: date,
    end: date,
    format: Literal["csv", "json"] = "csv",
    watchlistOnly: bool = False,
    user=Depends(get_current_user),
):
    """Export earnings data as CSV or JSON.

    Issue #127: `format` used to be a bare `str` with a single `== "json"` branch,
    so `format=jsoon`, `format=JSON` or `format=xlsx` all returned a **CSV** with
    HTTP 200 — a typo produced a file with the wrong format and no signal at all.
    Declaring the enum makes FastAPI answer 422 and name the allowed values; the
    Content-Type below now follows the branch that actually ran.

    Issue #159: the export ignored the calendar's scope, so with 「只看自选」 on
    the screen showed 9 rows and the file held the whole 53-row universe.
    The `watchlistOnly` flag now routes through the same watchlist read as
    `/api/earnings`; it is a real boolean parameter, so a typo is a 422 instead
    of another silent universe-wide download. An empty watchlist exports the
    header-only file that was asked for — it never falls back to the universe.

    Issue #177: the default (toggle off) branch now reads the shared
    ``_default_scope`` — system universe ∪ the caller's own watchlist — the
    same symbol set `/api/earnings` uses for the default view. Previously a
    watchlist symbol outside the 118-symbol universe (e.g. GOOGL) was on
    screen but missing from the CSV/JSON.
    """
    from ..earnings import fetch_earnings_from_db
    from fastapi.responses import StreamingResponse
    import csv, io, json as json_mod

    fincal_user = ensure_user(user["id"], user["email"], user["name"])
    if watchlistOnly:
        symbols, markets = _watchlist_scope(
            fincal_user["id"], context="GET /api/export?watchlistOnly=true"
        )
        # `fetch_earnings_from_db` treats an empty symbol list as "no symbol
        # filter", i.e. the whole table (and a whole-universe download from a
        # stale universe cache otherwise). Short-circuit instead: 「我的」空就是空。
        data = (
            fetch_earnings_from_db(symbols=symbols, markets=markets, start=start, end=end)
            if symbols else []
        )
    else:
        symbols, markets = _default_scope(
            fincal_user["id"], context="GET /api/export"
        )
        data = fetch_earnings_from_db(symbols=symbols, markets=markets, start=start, end=end)

    if format == "json":
        return data

    output = io.StringIO()
    # Issue #128: Excel for Windows reads a BOM-less UTF-8 CSV through the local
    # code page, so 「腾讯控股」 opens as mojibake unless the user goes through
    # 导入 → 选择 UTF-8 every time. The BOM costs three bytes and every other
    # reader (pandas, csv, LibreOffice) skips it.
    output.write("\ufeff")
    writer = csv.writer(output)
    # Derive the column set from the actual rows so the CSV field set stays in
    # lockstep with the JSON export (which returns `data` verbatim). This keeps
    # provenance/status (date_source, date_status, estimate_source, actual_source)
    # and consensus_* fields from drifting out of sync with the EarningItem
    # contract (Issue #47). Columns follow first-appearance order across rows;
    # empty data falls back to a canonical list so the header is still emitted.
    fields: list[str] = []
    seen: set[str] = set()
    for r in data:
        for k in r.keys():
            if k not in seen:
                seen.add(k)
                fields.append(k)
    if not fields:
        # The header of an empty export must be the same header a populated one
        # has, or a reader who parses both gets two different column sets (and
        # pandas silently mislabels the empty file). `EXPORT_FALLBACK_FIELDS`
        # follows the row order `fetch_earnings_from_db` produces; the Issue #159
        # test pins the two headers equal, so a new column cannot be added to one
        # side only.
        fields = list(EXPORT_FALLBACK_FIELDS)
    writer.writerow(fields)
    for r in data:
        writer.writerow([r.get(f) for f in fields])
    output.seek(0)
    return StreamingResponse(
        output,
        media_type="text/csv",
        headers={"Content-Disposition": f"attachment; filename=fincal-earnings-{start}-{end}.csv"},
    )
