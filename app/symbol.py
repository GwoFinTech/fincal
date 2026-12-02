"""Unified stock symbol format conversion.

Internal canonical format: TICKER.MARKET  (e.g. AAPL.US, 0700.HK)
Futu API format:          MARKET.TICKER with 5-digit HK (e.g. US.AAPL, HK.00700)
Longbridge API format:    TICKER.MARKET  (same as internal — uppercase)
"""
import logging
import re

logger = logging.getLogger(__name__)

# ── Internal → Futu ────────────────────────────────────────────────

def to_futu_code(symbol: str) -> str:
    """Convert internal symbol (AAPL.US, 0700.HK) → Futu format (US.AAPL, HK.00700).

    - Strips whitespace, uppercases
    - Swaps TICKER.MARKET → MARKET.TICKER
    - Pads HK numeric tickers to 5 digits
    """
    s = symbol.strip().upper()
    if "." in s:
        parts = s.rsplit(".", 1)
        if len(parts) == 2:
            ticker, market = parts
            if market == "HK" and ticker.isdigit():
                ticker = ticker.zfill(5)
            return f"{market}.{ticker}"
    return s


# ── Futu → Internal ────────────────────────────────────────────────

def from_futu_code(futu_code: str) -> str:
    """Convert Futu format (US.AAPL, HK.00700) → internal symbol (AAPL.US, 0700.HK).

    - Strips leading zeros from HK tickers: 00700 → 0700 (4-digit canonical)
    - Swaps MARKET.TICKER → TICKER.MARKET
    """
    s = futu_code.strip().upper()
    if "." in s:
        parts = s.split(".", 1)
        if len(parts) == 2:
            market, ticker = parts
            if market == "HK" and ticker.isdigit():
                # 00700 → 700 → 0700 (strip all zeros then pad to 4)
                ticker = (ticker.lstrip("0") or "0").zfill(4)
            return f"{ticker}.{market}"
    return s


# ── Internal normalization ─────────────────────────────────────────

def normalize(symbol: str, market: str) -> str:
    """Normalize any user-supplied symbol into canonical internal format.

    Handles:
      - HK codes with or without leading zeros (700, 0700, 00700)
      - Case insensitivity
      - With or without .HK suffix for HK codes
      - US codes with a stray ``.US`` suffix (AAPL.US) or a Futu-style
        ``US.`` prefix (US.AAPL), stripping both to the canonical bare ticker
    """
    market = market.strip().upper()
    s = symbol.strip().upper()

    if market == "HK":
        s = s.replace(".HK", "")
        if s.isdigit():
            # Ensure 4-digit canonical: 700 → 0700
            s = (s.lstrip("0") or "0").zfill(4)
        return f"{s}.{market}"

    # US stocks are stored as bare tickers (no market suffix, matching the
    # earnings table). Strip any user-supplied ".US" suffix or Futu-style
    # "US." prefix so a pasted code (AAPL.US / US.AAPL) matches the canonical
    # form used by watchlist → earnings lookups (Issue #43).
    if s.startswith("US."):
        s = s[3:]
    if s.endswith(".US"):
        s = s[:-3]
    if s.isdigit():
        # A numeric code is an HK ticker, never a US one (Issue #105):
        # ``normalize('0700', 'US')`` used to hand back a bare ``'0700'`` that no
        # earnings row can ever match, so the write paths could store a ghost
        # symbol.  ``market_mismatch`` refuses those writes first, and
        # ``db.init_db()`` rewrites the legacy ``('0700','US')`` rows it once
        # accepted to the canonical ``('0700.HK','HK')`` (Issue #108) — so a
        # stored row should never reach this branch.  Read paths do not call
        # ``normalize`` directly for that reason; they use ``resolve_stored``,
        # which answers ``None`` instead of raising.
        raise ValueError("symbol_market_mismatch")
    return s


# ── Market identity (Issue #66) ────────────────────────────────────

# The only markets FinCal can serve: the earnings table, the Futu/Longbridge
# sync and the iCal feed all key on US and HK.  A code from any other exchange
# has no calendar behind it, so it must never be presented as one of these.
SERVED_MARKETS = ("US", "HK")

# HKEX codes are numeric; the longest in use is the five-digit ``8xxxx`` RMB
# counter series (``82333`` = the RMB counter of ``2333.HK``, Issue #54).
HK_TICKER_MAX_DIGITS = 5


def _is_hk_ticker(ticker: str) -> bool:
    """True when ``ticker`` is a bare HK code (1–5 digits, no suffix)."""
    return ticker.isdigit() and len(ticker) <= HK_TICKER_MAX_DIGITS


def bare_ticker(code: str) -> str:
    """The ticker part of a code, with any market prefix/suffix removed.

    ``AAPL.US`` → ``AAPL``, ``US.AAPL`` → ``AAPL``, ``700.HK`` → ``700``.  A
    single-letter suffix stays part of the ticker (``BRK.A`` → ``BRK.A``): it is
    a class-share/unit spelling, not a market.
    """
    s = str(code).strip().upper()
    for prefix in ("US.", "HK."):
        if s.startswith(prefix) and len(s) > len(prefix):
            s = s[len(prefix):]
            break
    if "." in s:
        head, tail = s.rsplit(".", 1)
        if head and tail in SERVED_MARKETS:
            s = head
    return s


def market_of(code: str) -> str | None:
    """``'US'`` / ``'HK'`` for a code FinCal can serve, ``None`` otherwise.

    Market identity is a property of the code's suffix, and it must have exactly
    one definition: the sync path used to classify ``000651.SZ`` as "not US/HK"
    while the read path bucketed the same code as a US ticker, so the default
    universe offered 25 A-share codes that can never have an earnings row
    (Issue #66).

    * ``.HK`` → HK; ``.US`` → US; a code with *no* suffix is decided by its own
      shape (Issue #105): 1–5 digits → HK (``1`` / ``700`` / ``0700`` /
      ``82333``), anything with a letter → US (``AAPL``, the historical
      bare-ticker contract);
    * a single-letter suffix is a class share / unit / similar spelling of a US
      listing (``BRK.A``, ``BF.B``, ``MKC.V``, ``ETSS.U``) → US;
    * any other suffix belongs to an exchange FinCal does not serve
      (``.SZ``/``.SH``/``.SS``/``.BJ``, ``.TW``, …) → ``None``, and so does a
      suffix-less code of six or more digits: that is a Shenzhen fund/ETF
      (``159326``, ``512890``) whose suffix was pasted off, and guessing HK
      would invent a nonexistent ``159326.HK``.  ``None`` sends it to the
      ``skipped`` channel that ``/api/universe`` reports.
    """
    s = str(code).strip().upper()
    if not s:
        return None
    for prefix in ("US.", "HK."):
        if s.startswith(prefix) and len(s) > len(prefix):
            return prefix[:-1]
    if "." not in s:
        # No suffix, so the ticker's shape is the only evidence there is.  A
        # bare numeric code is an HK code — the admin form's own placeholder
        # ("0700") produced a US symbol that never had an earnings row and
        # could never be reported (Issue #105).
        if s.isdigit():
            return "HK" if _is_hk_ticker(s) else None
        return "US"
    head, tail = s.rsplit(".", 1)
    if not head:
        return None
    if tail in SERVED_MARKETS:
        return tail
    if len(tail) == 1 and tail.isalpha():
        return "US"
    return None


def market_mismatch(symbol: str, market: str) -> bool:
    """True when ``symbol`` cannot belong to ``market`` (Issue #66).

    Guards the write paths, which used to accept ``market=US`` with an A-share
    code and persist ``600028.SH`` as a US symbol: the row then never matches an
    earnings row while every sync keeps skipping it, so the watchlist entry shows
    an empty row forever with no self-healing path.

    ``market`` is expected to be one of :data:`SERVED_MARKETS` — the callers
    report an unsupported market as a separate error code first.  An empty
    symbol is not a mismatch here either (``symbol_required`` covers it).
    """
    m = str(market).strip().upper()
    s = str(symbol).strip().upper()
    if not s:
        return False
    if m == "HK":
        # HK tickers are numeric and may be pasted bare (700 / 0700 / 00700) or
        # with the suffix; anything else is another market's code.  The same
        # 1–5 digit bound as :func:`market_of` applies, so a suffix-less
        # six-digit Shenzhen fund code (``159326``) is not accepted as HK
        # either — it belongs to the ``skipped`` channel, not to a guess.
        return not (s.endswith(".HK") or ("." not in s and _is_hk_ticker(s)))
    if m == "US":
        return market_of(s) != "US"
    return False


# ── Canonical form of a code the user typed (Issue #136) ───────────

#: A code is ASCII: letters, digits, and the ``.`` / ``-`` that class shares and
#: preferred shares carry (``BRK.A``, ``MKC.V``, ``ABC-PD``).  This is what
#: separates ``00700`` from ``腾讯`` or ``TENCENT HOLDINGS``: ``market_of`` alone
#: would call *any* suffix-less word US and hand ``腾讯`` back as a "code".
_CODE_ALPHABET = re.compile(r"^[A-Z0-9][A-Z0-9.\-]*$")

#: Longest ticker still read as a ticker.  The longest US listing ticker is five
#: characters (``GOOGL``) plus a one-letter class suffix; a longer token is a
#: word or a pasted URL, and treating it as a code would only add a predicate
#: that can never match.
_CODE_TICKER_MAX = 12

#: Longest whole query still read as a code (``US.AAPL`` is 7; the bound only
#: keeps an oversized token out of the normalize path).
_CODE_MAX_LEN = 20


def canonical_code(text: str | None) -> str | None:
    """The canonical internal symbol for a code the user typed, or ``None``.

    The watchlist search is the only way to add a symbol the calendar does not
    already show, and it matched the query text with a bare ``ILIKE``: the write
    path accepted ``00700`` / ``09988`` / ``AAPL.US`` / ``US.AAPL``
    (:func:`normalize_user_symbol`), but searching those same spellings returned
    nothing, so the codes Futu and Longbridge *display* — the first spelling a
    user has in hand — read as "FinCal has never heard of this stock"
    (Issue #136).

    So the search asks this function what the typed text *would* be stored as,
    and matches that spelling in addition to the literal text.  One definition of
    "canonical" (:func:`market_of` → :func:`bare_ticker` → :func:`normalize`),
    the same chain the write path uses, so search and write cannot drift apart.

    ``None`` means "this is not code-shaped at all": empty, containing anything
    outside the code alphabet (a Chinese name, a word with a space, a LIKE
    metacharacter), longer than any ticker, or carrying a suffix from an exchange
    FinCal does not serve (``600028.SH``).  It never invents a market either:
    ``0700.US`` stays unservable rather than being rewritten to ``0700.HK``
    (:func:`resolve_stored`).  A plain word such as ``TENCENT`` is code-shaped and
    comes back as itself — an equality that matches no symbol, so the name tiers
    below it decide the answer exactly as before.
    """
    s = str(text or "").strip().upper()
    if not s or len(s) > _CODE_MAX_LEN or not _CODE_ALPHABET.match(s):
        return None
    market = market_of(s)
    if market is None:
        return None
    ticker = bare_ticker(s)
    if not ticker or len(ticker) > _CODE_TICKER_MAX:
        return None
    try:
        return normalize(ticker, market)
    except ValueError:
        # ``normalize`` refuses the shapes ``market_mismatch`` lets through
        # (``0700.US`` reads as US, then normalizes to bare digits).
        return None


# ── Storage shape (Issue #160) ─────────────────────────────────────

#: A stored HK code: the canonical 4-digit form, or one of the five-digit
#: ``8xxxx`` RMB counters (``82333.HK``, Issue #54).
_SERVABLE_HK = re.compile(r"^\d{4,5}\.HK$")

#: A stored US code: bare ticker, from ``AAPL`` to ``BRK.B`` / ``MTB-L``.  Same
#: alphabet and length bound as :data:`_CODE_ALPHABET` / :data:`_CODE_TICKER_MAX`,
#: which is what makes "a code the search accepts" and "a code the calendar can
#: serve" one rule instead of two.
_SERVABLE_US = re.compile(r"^[A-Z0-9][A-Z0-9.\-]{0,11}$")


def is_servable_code(symbol: str | None, market: str | None) -> bool:
    """True when ``symbol`` is a *stored* spelling FinCal can actually serve.

    :func:`normalize` is permissive on purpose — it takes whatever a user or a
    provider hands it and appends the market suffix — so it happily turns
    ``ST/HK/2967`` (a Longbridge internal counter id) into ``ST/HK/2967.HK`` and
    ``HELLO WORLD`` into a "US ticker".  Both are rows no reader can match: the
    calendar keys on ``0700.HK``-shaped codes, and ``/api/earnings?symbol=…``
    refuses them as ``invalid_symbol`` (Issue #160).

    This is the single answer to "may this pair be persisted?", used by the
    provider ingest (unparsable → ``unresolved``), the user/admin write paths
    (→ 400 ``symbol_invalid``) and the one-off cleanup script.  It checks the
    *canonical* form, so call it after :func:`normalize`, never before.
    """
    m = str(market or "").strip().upper()
    s = str(symbol or "").strip().upper()
    if m == "HK":
        return bool(_SERVABLE_HK.match(s))
    if m == "US":
        return bool(_SERVABLE_US.match(s))
    return False


# ── RMB counters (Issue #161) ──────────────────────────────────────

#: A five-digit HK code in the ``8xxxx`` series: HKEX's dual-counter scheme
#: gives the RMB counter of a main-board listing ``8`` + the four-digit board
#: code (``80700.HK`` = the RMB counter of ``0700.HK``, ``87001.HK`` = that of
#: ``7001.HK``).  Shape only — nothing here may be used to merge or delete rows
#: (Issue #54: treating every five-digit HK code as a duplicate deleted 25 real
#: symbols).
_RMB_COUNTER_HK = re.compile(r"^8(\d{4})\.HK$")


def rmb_counter_primary(symbol: str | None, market: str | None = None) -> str | None:
    """The main-board code an ``8xxxx.HK`` counter stands for, or ``None``.

    This is a pure shape rule, one direction only: it answers *what* the
    counter would be the RMB counter of, never "these two rows are the same
    company".  ``80700.HK`` → ``0700.HK``, ``82333.HK`` → ``2333.HK``,
    ``87001.HK`` → ``7001.HK``; anything else — a four-digit code, a US ticker,
    a six-digit code, a non-HK market — → ``None``.

    The caller decides whether to *show* the relationship: a label is only
    honest when the main-board code really exists in the calendar, and checking
    that is a database question this function cannot answer (Issue #161 — the
    providers return both counters, so the counter alone is not proof the
    main-board listing is tracked).
    """
    if market is not None and str(market).strip().upper() != "HK":
        return None
    match = _RMB_COUNTER_HK.match(str(symbol or "").strip().upper())
    if not match:
        return None
    return f"{match.group(1)}.HK"


# ── User write-path entry point (Issue #117) ───────────────────────

def normalize_user_symbol(symbol: str | None, market: str | None) -> tuple[str, str]:
    """Canonical ``(symbol, market)`` for a code a *user* asked to store.

    ``POST`` and ``DELETE /api/watchlist`` each used to run their own guard and
    then call :func:`normalize`, and the two answered differently: for
    ``0700.US`` :func:`market_mismatch` reads the suffix (US) and lets it
    through, then ``normalize`` strips the suffix, sees a bare numeric code and
    raises — an unhandled ``ValueError``, so the user got a 500
    ``internal_error`` (and the log a full stack) for a spelling the
    normalizer's own docstring advertises.  An empty code was never refused at
    all: ``POST`` stored ``''`` under US, and ``''`` under HK became ``'.HK'``
    because ``normalize`` appends the suffix — rows no reader can serve and
    that ``DELETE`` (the only path that did check ``symbol_required``) could not
    remove.

    One entry point, one contract, the same shape the admin form already has
    (:func:`app.admin_watchlist.normalize_managed_symbol`), with the codes the
    user-facing query API reports: ``invalid_market`` / ``symbol_required`` /
    ``symbol_market_mismatch`` / ``symbol_invalid``.  It refuses rather than
    guesses: ``0700.US`` is not rewritten to ``0700.HK``, matching the read
    paths, which do not invent a market for a stored row either (Issue #108).
    """
    m = str(market or "").strip().upper()
    if m not in SERVED_MARKETS:
        raise ValueError("invalid_market")
    s = str(symbol or "").strip()
    if not s:
        raise ValueError("symbol_required")
    if market_mismatch(s, m):
        raise ValueError("symbol_market_mismatch")
    try:
        canonical = normalize(s, m)
    except ValueError:
        # ``normalize`` refuses shapes ``market_mismatch`` lets through
        # (``0700.US`` reads as market US, then normalizes to bare digits).
        raise ValueError("symbol_market_mismatch") from None
    # Shape check (Issue #160): ``market_mismatch`` only asks "could this be a
    # code of that market", so a US write path still stored ``HELLO WORLD``,
    # ``AA PL`` or ``%20`` — rows no calendar, search tier or earnings read can
    # ever serve.  The stored form is what must be a code, and there is one
    # definition of that (:func:`is_servable_code`), which the provider ingest
    # and the admin form use too.
    if not is_servable_code(canonical, m):
        raise ValueError("symbol_invalid")
    return canonical, m


# ── Stored (already-persisted) rows ────────────────────────────────

def resolve_stored(symbol: str, market: str) -> tuple[str, str] | None:
    """Canonical ``(symbol, market)`` for a row *read from the database*.

    :func:`normalize` raises ``ValueError`` for a spelling it refuses to invent
    a market for, which is the right contract for a write path (the caller
    answers 400/422) but the wrong one for a read path: a single legacy row —
    ``('0700', 'US')``, accepted by every write path before Issue #105 — would
    turn the user's whole calendar, iCal feed and watchlist view into a 500
    (Issue #108).

    So this is the non-throwing entry point: the canonical pair when the row can
    be served, ``None`` when it cannot.  A row is servable when its *stored*
    market is one FinCal serves and the code belongs to that market
    (:func:`market_mismatch`).  No market is guessed here: ``('0700','US')``
    returns ``None`` and is skipped by the reader, because turning it into
    ``0700.HK`` on a read would silently widen what a US-scoped feed shows.
    Converging those rows is ``db.init_db()``'s job (it rewrites them to the
    canonical ``0700.HK`` / ``HK`` before any request runs) — a read path must
    not have write-shaped side effects.
    """
    m = str(market or "").strip().upper()
    s = str(symbol or "").strip()
    if m not in SERVED_MARKETS or not s:
        return None
    if market_mismatch(s, m):
        return None
    try:
        return normalize(s, m), m
    except ValueError:
        # ``normalize`` refuses a few shapes ``market_mismatch`` lets through
        # (``US.0700`` reads as market US, then normalizes to bare digits).
        # Either way the row is not servable; never let it reach the 500 path.
        return None


def resolve_stored_rows(rows, *, context: str) -> list[tuple[str, str]]:
    """``[(symbol, market), …]`` for stored rows, skipping unservable ones.

    ``context`` names the caller in the single warning this may emit, so a
    skipped row stays observable instead of silently shrinking a calendar: the
    alternative — one exception for the whole request — is what made a single
    legacy row an unremovable, whole-subscription outage (Issue #108).
    """
    resolved: list[tuple[str, str]] = []
    skipped: list[tuple[str, str]] = []
    for row in rows:
        pair = resolve_stored(row["symbol"], row["market"])
        if pair is None:
            skipped.append((str(row["symbol"]), str(row["market"])))
            continue
        if pair not in resolved:
            resolved.append(pair)
    if skipped:
        logger.warning(
            "%s: skipped %d stored row(s) that cannot be served (symbol, market)=%s; "
            "the rest of the response is unaffected",
            context, len(skipped), skipped,
        )
    return resolved


# ── Longbridge helpers ─────────────────────────────────────────────

def to_lb_symbol(symbol: str) -> str:
    """Internal symbol is already Longbridge format. Just sanitize."""
    return symbol.strip().upper()


def from_lb_counter_id(counter_id: str) -> tuple[str, str]:
    """Parse Longbridge counter_id (ST/HK/700, ST/US/AAPL) → (symbol, market).

    Returns internal canonical format.
    """
    parts = counter_id.strip().upper().split("/")
    if len(parts) != 3:
        return ("", "")
    market = parts[1]
    ticker = parts[2]
    if market == "HK" and ticker.isdigit():
        ticker = (ticker.lstrip("0") or "0").zfill(4)
    symbol = f"{ticker}.{market}" if market == "HK" else ticker
    return (symbol, market)


def from_lb_calendar_info(info: dict) -> tuple[str, str]:
    """Resolve one Longbridge finance-calendar event to ``(symbol, market)``.

    Issue #104: the calendar used to identify a counter only by
    ``counter_id`` (``"ST/US/AAPL"``).  ``longbridge`` 0.31.0 (installed
    2026-10-26) dropped that field: an event now carries ``symbol``
    (``"AAPL.US"`` / ``"1081.HK"``) plus ``market``.  Reading only
    ``counter_id`` therefore resolved *nothing*, so the whole stage fetched its
    pages, wrote no rows, and still reported success.

    ``symbol`` is the primary source now and ``counter_id`` stays as the
    fallback for older payloads, so either shape works.  The bare ticker goes
    through :func:`normalize` (never string surgery): HK codes arrive as
    ``"763.HK"`` and must become the 4-digit canonical ``"0763.HK"`` the rest of
    the system keys on, or the same company would split into two symbols.

    One payload shape needs more than ``normalize`` (Issue #160): for a
    delisted/renamed counter Longbridge filled ``symbol`` with the *internal
    counter id* (``"ST/HK/2967"``).  Appending the market suffix turned that
    into ``"ST/HK/2967.HK"`` — a code search could show, the watchlist could
    store and no calendar could fill — so a ``/``-bearing ``symbol`` is read as
    a counter id and resolved to ``2967.HK`` instead.  Anything that does not
    come out as a servable code is returned as ``("", "")``, which the sync
    already counts as ``unresolved`` rather than silently dropping.
    """
    raw = str(info.get("symbol") or "").strip()
    market = str(info.get("market") or "").strip().upper()
    if raw:
        if "/" in raw:
            # ``ST/HK/2967`` (and the already-suffixed ``ST/HK/2967.HK``, which
            # the old ingest wrote to the DB) → ``2967.HK``.
            counter = re.sub(r"\.(?:HK|US)$", "", raw, flags=re.IGNORECASE)
            symbol, mkt = from_lb_counter_id(counter)
            return (symbol, mkt) if is_servable_code(symbol, mkt) else ("", "")
        _, _, suffix = raw.rpartition(".")
        if suffix.upper() in ("US", "HK"):
            symbol, mkt = normalize(raw, suffix.upper()), suffix.upper()
            return (symbol, mkt) if is_servable_code(symbol, mkt) else ("", "")
        if market in ("US", "HK"):
            symbol, mkt = normalize(raw, market), market
            return (symbol, mkt) if is_servable_code(symbol, mkt) else ("", "")
    symbol, mkt = from_lb_counter_id(str(info.get("counter_id") or ""))
    return (symbol, mkt) if is_servable_code(symbol, mkt) else ("", "")


# ── Dirty (non-canonical) HK codes ─────────────────────────────────

def is_dirty_hk_5digit(code: str) -> bool:
    """True for a five-digit HK code that ``normalize()`` would rename.

    ``00700`` is a provider's zero-padded spelling of ``0700.HK`` and therefore
    dirty; a legitimate five-digit HKEX code such as ``82333`` (the RMB counter
    of ``2333.HK``, the ``8xxxx`` series) is mapped to itself and must never be
    treated as a duplicate (Issue #54).
    """
    c = code.strip().upper()
    if c.endswith(".HK"):
        c = c[: -len(".HK")]
    return c.isdigit() and len(c) == 5 and normalize(c, "HK") != f"{c}.HK"


# ── Sortable key for HK tickers ────────────────────────────────────

def sort_key(symbol: str) -> str:
    """Provide a sortable key that handles numeric HK codes correctly.

    0700.HK should sort numerically, not lexicographically.
    """
    s = symbol.upper()
    if s.endswith(".HK"):
        num = s.replace(".HK", "")
        if num.isdigit():
            return f"HK:{int(num):06d}"
    return s
