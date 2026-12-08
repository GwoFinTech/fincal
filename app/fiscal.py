"""Fiscal-period identity and authority for ``earnings`` rows (Issue #50).

The ``earnings`` table is keyed by ``(symbol, market, report_date, report_type)``
— a *display* key that changes every time a provider reschedules an event.  The
persistent identity of an earnings event is the fiscal period
``(symbol, market, fiscal_year, fiscal_quarter)``: when Longbridge and Futu
disagree about the announcement day, or a provider moves a confirmed date, the
naive ``report_date`` key inserts a *second* row for the same period instead of
updating the existing one.  Left alone, one period is then rendered twice with
contradictory values, and every outlet picks its own winner:

* iCal collapsed by fiscal UID (Issue #40) and used ``_authority_key``,
* ``/api/earnings`` and CSV/JSON export returned **both** rows,
* ``phase3.build_decision_metrics`` overwrote a period's entry with whichever
  row happened to come last in ``ORDER BY report_date``.

This module is the single source of truth for the identity and for *which* row
represents a period, so the read paths (API, export, iCal, derived metrics) and
the reconciliation script all agree.  The write paths use
:func:`collapse_rows_by_period` / :func:`reschedule_confirmed_rows` to update the
period's existing row instead of inserting a new one; ``predict_earnings``
re-dates a superseded *prediction* the same way (Issue #60), which is why
:func:`authority_key` ranks two pure predictions by their latest computation.

Note on value arbitration: when two rows of one period carry *different* actuals,
picking the value is a product decision (Issue #50 risk section — the source
priority alone would promote suspicious Futu magnitudes).  The read paths
therefore only collapse rows and never merge conflicting values; the
reconciliation script preserves every dropped value in a backup table.

Issue #52 hardening: ``reschedule_confirmed_rows`` moves a period's row onto the
provider's new date, but the table's unique key is the *display* key
``(symbol, market, report_date, report_type)``, which a **different** fiscal
period (or a predicted row) may already own.  Each move is therefore validated
against that natural key and wrapped in a savepoint, so one unmovable row can
never abort a whole sync run.

Issue #81 completion (production incident 2026-10-12, run 113): #52 delegated the
blocked case to the caller's ``ON CONFLICT`` merge, which does not hold.  The
merge **promotes the conflicting row** (``is_predicted = FALSE``), so delegating
a period's own *stale prediction* holding the provider's date promoted that
prediction into a second confirmed row of the period — straight into
``idx_earnings_fiscal_identity`` (the fiscal-identity partial unique index of
#50) — and one period aborted the whole batch (``execute_values`` writes the
batch as one statement, so all 188 Futu rows and the entire actuals stage of that
week were lost).  Two write-path rules close it:

* a period's own stale prediction that holds the provider's date is *removed*
  while the period's confirmed row moves onto that date, so the batch row merges
  into the confirmed row by natural key (see the ``target_occupied`` branch);
* a provider upsert may only turn a conflicting row into a confirmed row while
  that row carries the **incoming row's own** fiscal identity
  (:data:`CONFIRM_IDENTITY_PROMOTION`), so no upsert can ever mint a second
  confirmed identity for a period;
* the period→confirmed-row lookup behind both rules reads *every* page of the
  batch: ``execute_values`` leaves only its last page's result in the cursor, so
  a 424-row Futu batch had an identity map of its last 24 periods, and the rows
  of the other 4 pages were inserted next to the confirmed row their period
  already had (13 rows rejected by the identity index in the 2026-10-14
  production run).  A blind spot in this lookup is indistinguishable, to the
  caller, from "this period has no stored row yet".
"""
from __future__ import annotations

import logging
from dataclasses import dataclass, field
from datetime import date, datetime

logger = logging.getLogger(__name__)

#: Fields that together identify an earnings event across the whole system.
IDENTITY_FIELDS = ("symbol", "market", "fiscal_year", "fiscal_quarter")

#: Catch-all report type used by every write path when no other type is known.
DEFAULT_REPORT_TYPE = "Q"

# ── Report type: one period may carry two Longbridge events ────────────────
#
# Longbridge publishes *two* calendar events for the same fiscal period of many
# companies and both declare ``period='4'``:
#
# * ``period_type='qf'/'3q'`` — 业绩公布, the quarterly release (quarterly figures);
# * ``period_type='saf'`` / ``'af'`` — 半年报/年报 disclosure, whose figures are
#   the half-year / full-year totals (DEA 2026-02-21 qf revenue 87.7M against
#   2026-02-23 af revenue 334M for the same ``FY2025 Q4``).
#
# The persistent identity is the fiscal period, so the two events cannot both
# own it.  The product convention is that the **release** row represents the
# period and a disclosure never becomes its own row; ``report_type`` records
# which kind of event a row came from so both the read path and the write path
# can apply that rule instead of guessing from dates.

REPORT_TYPE_QUARTERLY = "Q"
REPORT_TYPE_HALF_YEAR = "H"
REPORT_TYPE_ANNUAL = "A"

#: Longbridge ``ext.financial_report.period_type`` → persisted ``report_type``.
PERIOD_TYPE_REPORT_TYPES = {"qf": REPORT_TYPE_QUARTERLY, "3q": REPORT_TYPE_QUARTERLY,
                            "saf": REPORT_TYPE_HALF_YEAR, "af": REPORT_TYPE_ANNUAL}

#: Report types that are a disclosure *about* a period, not its release.
DISCLOSURE_REPORT_TYPES = frozenset({REPORT_TYPE_HALF_YEAR, REPORT_TYPE_ANNUAL})


#: Issue #168: where a row's fiscal identity came from.  Four writers used to
#: infer ``(fiscal_year, fiscal_quarter)`` by four different rules and the upserts
#: resolved conflicts with ``CASE WHEN earnings.fiscal_year IS NULL THEN EXCLUDED…
#: ELSE earnings.fiscal_year END`` — first writer wins, the rest can only fill a
#: blank.  That made the identity unauditable: nothing on the row said whether it
#: was the provider's own declaration or a calendar-month guess that happens to be
#: right only for a December year-end.
#:
#: Declaring the source does not change any value; it records which rule produced
#: it, so a reader can tell a provider statement from a heuristic and a later run
#: can upgrade a weak identity without guessing what it is replacing.
IDENTITY_PROVIDER = "provider"
IDENTITY_FROM_CLOSINGS = "derived_from_closings"
IDENTITY_CALENDAR = "calendar_heuristic"
IDENTITY_UNDECLARED = "undeclared"

#: Every value the column may hold.  ``NULL`` is also legal and means 「written
#: before this column existed」 — those rows carry an identity we cannot attribute,
#: which is not the same as a row that never had one.
IDENTITY_SOURCES = (
    IDENTITY_PROVIDER,
    IDENTITY_FROM_CLOSINGS,
    IDENTITY_CALENDAR,
    IDENTITY_UNDECLARED,
)

#: How much each source outranks another, highest first.  A re-delivered row may
#: upgrade an identity's provenance but never downgrade it: a provider declaration
#: is evidence, and a later calendar guess must not relabel it as a guess.
IDENTITY_RANK = {
    IDENTITY_PROVIDER: 3,
    IDENTITY_FROM_CLOSINGS: 2,
    IDENTITY_CALENDAR: 1,
    IDENTITY_UNDECLARED: 0,
}


def identity_source_for(source: str | None, *, has_identity: bool) -> str:
    """The ``fiscal_identity_source`` value for a write.

    ``source`` is whichever rule produced the identity and ``has_identity`` says
    whether the write carries ``(fiscal_year, fiscal_quarter)`` at all.

    A write without an identity is always ``undeclared`` - that is the whole point
    of the value, and it is what the 77 identity-less rows are labelled with.

    A write *with* an identity must name its rule.  An unrecognised or missing
    source raises instead of defaulting to ``provider``: silently recording a
    guess as a provider declaration is the failure this column was added to make
    visible, and a default would re-create it in the one place meant to stop it.
    """
    if not has_identity:
        return IDENTITY_UNDECLARED
    if source not in IDENTITY_RANK or source == IDENTITY_UNDECLARED:
        raise ValueError(
            "a write carrying a fiscal identity must declare where it came from; "
            f"got {source!r}, expected one of "
            + ", ".join(repr(name) for name in IDENTITY_SOURCES
                        if name != IDENTITY_UNDECLARED)
        )
    return source


def identity_rank_sql(column: str) -> str:
    """SQL yielding the rank of ``column``'s value, or ``-1`` when NULL/unknown."""
    pairs = ", ".join(f"('{name}', {rank})" for name, rank in IDENTITY_RANK.items())
    return (f"COALESCE((SELECT t.rank FROM (VALUES {pairs}) AS t(name, rank) "
            f"WHERE t.name = {column}), -1)")


def identity_upgrade_expression(column: str = "fiscal_identity_source") -> str:
    """SQL for "accept the incoming source only if it outranks the stored one".

    A label is evidence, so it is never downgraded: a provider declaration must
    not be relabelled as a calendar guess by a later run.  Three cases are not a
    straight rank comparison:

    * stored ``NULL`` - the row predates this column, so any declaration claims it;
    * incoming ``NULL`` - the writer had nothing to say, so the stored value stays;
    * stored ``undeclared`` - the row was written without an identity because none
      could be derived, so any real incoming identity upgrades it.  This is the
      path the 77 identity-less rows take when a provider finally states a period.
    """
    stored = identity_rank_sql(f"earnings.{column}")
    incoming = identity_rank_sql(f"EXCLUDED.{column}")
    return (
        f"CASE WHEN earnings.{column} IS NULL THEN EXCLUDED.{column} "
        f"WHEN EXCLUDED.{column} IS NULL THEN earnings.{column} "
        f"WHEN earnings.{column} = '{IDENTITY_UNDECLARED}' THEN EXCLUDED.{column} "
        f"WHEN {incoming} > {stored} THEN EXCLUDED.{column} "
        f"ELSE earnings.{column} END"
    )
def report_type_for_period_type(period_type) -> str:
    """Map a Longbridge ``period_type`` to the persisted ``report_type``."""
    return PERIOD_TYPE_REPORT_TYPES.get(str(period_type or "").strip().lower(),
                                        DEFAULT_REPORT_TYPE)


def is_disclosure(report_type) -> bool:
    """True when ``report_type`` is a half-year/annual disclosure, not a release."""
    return str(report_type or "").strip().upper() in DISCLOSURE_REPORT_TYPES


def fiscal_key(parts_or_row) -> tuple | None:
    """Return the persistent fiscal identity of a row/mapping, or ``None``.

    ``None`` means the row carries no usable fiscal period (missing symbol,
    market, year or quarter).  Such rows keep the date-based behaviour they had
    before this module existed — they can never be proven to be duplicates.
    """
    if isinstance(parts_or_row, dict):
        get = parts_or_row.get
    else:
        # A 4-tuple/dict-like object (symbol, market, fiscal_year, fiscal_quarter)
        return fiscal_key_from_parts(*parts_or_row[:4])
    symbol, market = get("symbol"), get("market")
    fy, fq = get("fiscal_year"), get("fiscal_quarter")
    return fiscal_key_from_parts(symbol, market, fy, fq)


def fiscal_key_from_parts(symbol, market, fiscal_year, fiscal_quarter) -> tuple | None:
    """Return ``(symbol, market, fiscal_year, fiscal_quarter)`` or ``None``."""
    if not symbol or not market:
        return None
    if fiscal_year in (None, "") or fiscal_quarter in (None, ""):
        return None
    try:
        return (str(symbol), str(market), int(fiscal_year), int(fiscal_quarter))
    except (TypeError, ValueError):
        return None


def report_date_of(row, report_date=None) -> date | None:
    """Coerce a row/argument report date to ``date`` (``None`` when unusable)."""
    value = report_date if report_date is not None else row.get("report_date")
    if isinstance(value, datetime):
        return value.date()
    if isinstance(value, date):
        return value
    if isinstance(value, str):
        try:
            return date.fromisoformat(value[:10])
        except ValueError:
            return None
    return None


def has_actuals(row) -> bool:
    """True when the row carries a reported EPS or revenue actual."""
    return row.get("eps_actual") is not None or row.get("revenue_actual") is not None


def authority_key(row, report_date=None) -> tuple:
    """Rank the rows that share one fiscal period; the smallest wins.

    Ordering, and why (Issue #50, extended by Issue #60 and the report-type rule):

    1. confirmed before predicted — a prediction must never mask real data;
    2. a quarterly **release** row before a half-year/annual **disclosure** row —
       Longbridge emits both events for one period (``qf/4`` quarterly figures and
       ``af`` full-year figures, both ``period='4'``); the release is the period's
       event, so the disclosure must not win the identity even though its date is
       later (DEA: qf 2026-02-21 revenue 87.7M vs af 2026-02-23 revenue 334M);
    3. rows carrying actuals before rows without — a ``scheduled`` row must not
       hide the same period's reported actual (2068.HK / 2600.HK in the issue);
    4. for two *pure predictions* (algorithm rows without actuals) the newest
       ``updated_at`` — a prediction is derived data and the most recent
       computation is the authoritative one.  A corrected prediction may
       legitimately move to an *earlier* date (Issue #60 fixes dates that were
       invented from averaged months), and the older row only survives because
       the table's key is the display date; ranking by date first would keep
       showing the stale one.  Rows carrying provider data are unaffected: for
       them this slot is always ``0``;
    5. newest ``report_date`` — the provider's own latest announcement day, so
       the displayed date no longer depends on *when* each sync happened to run;
    6. newest ``updated_at`` and then highest ``id`` — deterministic tie-breaks.

    Deliberately *not* part of the ranking: ``date_source`` priority.  Promoting
    Futu over Longbridge here is exactly the arbitration #50 requires a sanity
    guard and a product decision for, so it stays out of the read path.
    """
    predicted = 1 if row.get("is_predicted") else 0
    disclosure = 1 if is_disclosure(row.get("report_type")) else 0
    reported = 0 if has_actuals(row) else 1
    ts = row.get("updated_at") or row.get("created_at")
    # Only a pure prediction (algorithm-owned, no actuals) ranks by recency first.
    pure_prediction = predicted and not has_actuals(row)
    recency = -ts.timestamp() if pure_prediction and isinstance(ts, datetime) else 0
    row_date = report_date_of(row, report_date)
    date_key = -row_date.toordinal() if row_date else 0
    ts_key = -ts.timestamp() if isinstance(ts, datetime) else 0
    row_id = row.get("id")
    id_key = -(row_id if isinstance(row_id, int) else 0)
    return (predicted, disclosure, reported, recency, date_key, ts_key, id_key)


def sort_key(row) -> tuple:
    """Deterministic ``ORDER BY report_date, market, symbol`` equivalent."""
    row_date = report_date_of(row)
    return (
        "" if row_date is None else row_date.isoformat(),
        str(row.get("market") or ""),
        str(row.get("symbol") or ""),
    )


def fiscal_year_after_closing(closings, report_date) -> int | None:
    """Fiscal year an event belongs to, given the symbol's annual-report history.

    A fiscal year is *closed* by its annual report: everything after that closing
    belongs to the next fiscal year, whatever month the year ends in.  A company
    with a December year-end that published FY2025 in February 2026 reports FY2026
    from April 2026 onwards; a company with a March year-end (VTECH, and most
    Japanese ADRs) that published FY2026 in May 2026 publishes its November
    half-year as **FY2027** H1 — the calendar-month rule in
    ``scripts/sync_earnings.py::_fiscal_year_for`` called that FY2026 and the
    consistency check then rejected it, so 487 rows lost their fiscal identity
    (Issue #113).

    ``closings`` are the symbol's confirmed annual rows as
    ``{"fiscal_year", "report_date"}``.  The closing must be *strictly* earlier
    than the event: re-syncing the annual report itself must keep deriving the
    year it closes, not the one after it.
    """
    candidate = report_date_of({}, report_date)
    if candidate is None or not closings:
        return None
    best_year = None
    best_date = None
    for row in closings:
        closed = report_date_of(row)
        if closed is None or closed >= candidate:
            continue
        try:
            fiscal_year = int(row.get("fiscal_year"))
        except (TypeError, ValueError):
            continue
        if best_date is None or closed > best_date:
            best_date = closed
            best_year = fiscal_year
    if best_year is None:
        return None
    return best_year + 1


def fiscal_label_consistent(symbol, market, fiscal_year, fiscal_quarter,
                            report_date, existing_rows) -> bool:
    """Return whether a fiscal label preserves date order for one symbol/year.

    A higher fiscal quarter must not be dated before a lower quarter of the same
    fiscal year, and a lower quarter must not be dated after a higher one.  The
    check is deliberately conservative: incomplete rows or a different symbol,
    market, or fiscal year do not provide evidence to reject the candidate.
    """
    candidate = report_date_of({}, report_date)
    try:
        candidate_quarter = int(fiscal_quarter)
        candidate_year = int(fiscal_year)
    except (TypeError, ValueError):
        return True
    if candidate is None or not symbol or not market:
        return True

    for row in existing_rows or ():
        if row.get("symbol") != symbol or row.get("market") != market:
            continue
        try:
            row_year = int(row.get("fiscal_year"))
            row_quarter = int(row.get("fiscal_quarter"))
        except (TypeError, ValueError):
            continue
        if row_year != candidate_year or row_quarter == candidate_quarter:
            continue
        row_date = report_date_of(row)
        if row_date is None:
            continue
        if row_quarter < candidate_quarter and row_date > candidate:
            return False
        if row_quarter > candidate_quarter and row_date < candidate:
            return False
    return True


def collapse_fiscal_duplicates(rows: list[dict]) -> list[dict]:
    """Collapse rows sharing a fiscal period — or one announcement's date — to one.

    Rows without a fiscal identity are passed through the period pass untouched.
    The winner is chosen with :func:`authority_key` and keeps its own field values
    (no cross-row merging, no invented arbitration).  Output stays in the API's
    documented ``report_date, market, symbol`` order.

    Issue #87: the provider emits one announcement twice — as a quarterly
    ``release`` and as a half-year/annual ``disclosure`` — and the two need not
    share a fiscal label (the release can still carry a pre-#75 ``Q4`` label while
    the disclosure is the corrected ``Q2``) or carry one at all (ADR symbols).
    Their fiscal identities differ, so the period pass cannot see them as one
    event even though every read path shows them as two rows on one date.  A
    same-date pass therefore collapses a *mixed* release/disclosure group — and
    only a mixed one, so two same-day disclosures or two releases are left alone —
    keeping the release, which is the period's own event.

    Issue #162 adds a third pass: one annual report stored twice under two
    consecutive ``fiscal_year`` labels (the writer derived the second label from
    the first row it had just written) is folded to the label that predates the
    drift.  The three passes compose: period identity first, then the fiscal-year
    shadow, then the one-announcement/one-date rule.
    """
    kept: list[dict] = []
    positions: dict[tuple, int] = {}
    for row in rows:
        key = fiscal_key(row)
        if key is None:
            kept.append(row)
            continue
        position = positions.get(key)
        if position is None:
            positions[key] = len(kept)
            kept.append(row)
        elif authority_key(row) < authority_key(kept[position]):
            kept[position] = row
    kept = _collapse_fiscal_year_shadows(kept)
    return sorted(_collapse_same_date(kept), key=sort_key)


def _same_date_rank(row) -> tuple:
    """Rank same-day rows: the release wins, then :func:`authority_key`."""
    return (1 if is_disclosure(row.get("report_type")) else 0, authority_key(row))


#: How close two rows of one fiscal quarter must be to be the same announcement
#: (Issue #162).  Two consecutive annual reports are a year apart; the drift
#: that mints a shadow row moves the duplicate by at most a couple of weeks.
SHADOW_FISCAL_YEAR_WINDOW_DAYS = 14


def _shadow_key(row) -> tuple | None:
    """Identity a shadow duplicate is minted under: report type + fiscal quarter."""
    key = fiscal_key(row)
    if key is None:
        return None
    return (key[0], key[1], str(row.get("report_type") or "").strip().upper(), key[3])


def _collapse_fiscal_year_shadows(rows: list[dict]) -> list[dict]:
    """Drop the second row of one annual report that drifted a fiscal year ahead.

    Issue #162: ``scripts/sync_earnings.py`` derives a future annual event's
    ``fiscal_year`` from the latest *confirmed* annual row strictly before it.
    The first sync of ``0300.HK 2027-03-29`` saw only the FY2025 report
    (2026-03-30) and wrote ``fy2026``; the next sync, with Longbridge's
    re-announcement at 2027-03-30, already saw that fy2026 row as a closing and
    wrote a second ``fy2027`` row one day later.  Their fiscal identities differ,
    so the period pass cannot fold them, and production carried 397 such pairs.

    The drift only ever *adds* a year (the future row is mistaken for a closing
    of the previous one), so the smaller ``fiscal_year`` is the original label.
    Within one ``(symbol, market, report_type, fiscal_quarter)`` group, a row is
    a shadow when another row of the *same quarter* is dated within
    :data:`SHADOW_FISCAL_YEAR_WINDOW_DAYS` and carries a smaller fiscal year.
    A row that carries actuals is never hidden by a scheduled sibling: a shadow
    is by construction a future row without figures.
    """
    groups: dict[tuple, list[tuple[int, date, int]]] = {}
    for index, row in enumerate(rows):
        key = _shadow_key(row)
        identity = fiscal_key(row)
        row_date = report_date_of(row)
        if key is None or identity is None or row_date is None:
            continue
        groups.setdefault(key, []).append((index, row_date, identity[2]))

    shadows: set[int] = set()
    for members in groups.values():
        if len(members) < 2:
            continue
        for index, row_date, fiscal_year in members:
            for other, other_date, other_year in members:
                if other == index or other_year >= fiscal_year:
                    continue
                if abs((row_date - other_date).days) > SHADOW_FISCAL_YEAR_WINDOW_DAYS:
                    continue
                if has_actuals(rows[index]) and not has_actuals(rows[other]):
                    continue
                shadows.add(index)
                break
    if shadows:
        logger.debug("collapsed %d shadow fiscal-year row(s)", len(shadows))
        return [row for index, row in enumerate(rows) if index not in shadows]
    return rows


def _collapse_same_date(rows: list[dict]) -> list[dict]:
    """Keep one row per ``(symbol, market, report_date)`` when a disclosure is involved.

    A release and a disclosure on the same date are the same announcement, so the
    release survives; two rows of the same kind are left as they are (a genuinely
    different second announcement must not be folded away — Issue #87 risk note).
    """
    collapsed: list[dict] = []
    positions: dict[tuple, int] = {}
    for row in rows:
        row_date = report_date_of(row)
        if row_date is None or not row.get("symbol") or not row.get("market"):
            collapsed.append(row)
            continue
        key = (row.get("symbol"), row.get("market"), row_date)
        position = positions.get(key)
        if position is None:
            positions[key] = len(collapsed)
            collapsed.append(row)
            continue
        incumbent = collapsed[position]
        if is_disclosure(row.get("report_type")) == is_disclosure(incumbent.get("report_type")):
            # Two releases (or two rows of one disclosure kind) on one date: not
            # provably the same announcement, so keep both.
            collapsed.append(row)
            continue
        if _same_date_rank(row) < _same_date_rank(incumbent):
            collapsed[position] = row
    return collapsed


def collapse_rows_by_period(rows: list, identity_of, date_of, rank_of=None, dropped=None) -> list:
    """Write-path variant of :func:`collapse_fiscal_duplicates` for raw tuples.

    One provider response can hold the same fiscal period at two dates (adjacent
    calendar windows overlap).  Inserting both would create a duplicate row, so
    the period's newest candidate survives; candidates without a fiscal identity
    are kept as-is (they are already de-duplicated by their natural key).

    ``rank_of`` (optional) returns the row's report-type rank: a lower rank wins
    before the date is compared, so a quarterly release beats the later-dated
    annual disclosure of the same period instead of being replaced by it.

    ``dropped`` (optional) is a list the discarded candidates are appended to, so
    a caller can report how many rows the collapse removed and why (Issue #50
    follow-up: a dropped half-year/annual disclosure of a period whose release is
    in the same response is not a duplicate to be silent about).
    """
    kept: list = []
    positions: dict[tuple, int] = {}
    for row in rows:
        key = identity_of(row)
        if key is None:
            kept.append(row)
            continue
        position = positions.get(key)
        if position is None:
            positions[key] = len(kept)
            kept.append(row)
            continue
        incumbent = kept[position]
        if rank_of is not None:
            new_rank, old_rank = rank_of(row), rank_of(incumbent)
            if new_rank != old_rank:
                if new_rank < old_rank:
                    kept[position] = row
                    if dropped is not None:
                        dropped.append(incumbent)
                elif dropped is not None:
                    dropped.append(row)
                continue
        if _is_newer(date_of(row), date_of(incumbent)):
            kept[position] = row
            if dropped is not None:
                dropped.append(incumbent)
        elif dropped is not None:
            dropped.append(row)
    return kept


def _is_newer(left, right) -> bool:
    if left in (None, ""):
        return False
    if right in (None, ""):
        return True
    return str(left) > str(right)


# ── Estimate/actual comparability (Issue #61) ──────────────────────────────
#
# Every display of a "surprise" (``(actual - estimate) / |estimate|``) used to be
# unconditional, yet the two figures come from different providers with different
# attribution: the estimate is Longbridge's calendar figure in the listing's quote
# currency, while the actual is often Futu's financial statement in the *reporting*
# currency (TSM: USD estimate vs TWD actual, ×32; BABA/PDD/NIO/XPEV: USD vs CNY,
# ×6.8).  For US small caps the same row carried two numbers 5×–1800× apart with
# same currency code (KTOS -0.00512 vs 5.540795), i.e. a base/unit difference the
# API could not describe at all.  A row now claims its attribution and this module
# decides whether the two numbers may be subtracted; the reason codes are
# language-independent, so no user-visible prose lives in the API.

#: Label meaning "the provider did not state this".
UNKNOWN_ATTRIBUTION = "unknown"

#: Row-level reason codes for :func:`comparison_unavailable_reason`.
COMPARISON_CURRENCY_UNKNOWN = "currency_unknown"
COMPARISON_CURRENCY_MISMATCH = "currency_mismatch"
COMPARISON_BASIS_MISMATCH = "basis_mismatch"
COMPARISON_BASIS_UNVERIFIED = "basis_unverified"


def declared_attribution(row, field: str) -> str | None:
    """Return a row's currency/basis label, or ``None`` when it is not declared.

    ``None`` (missing, empty or the explicit ``unknown`` marker) means the
    provider never said which currency/base the number is in — callers must treat
    it as "unattributed" rather than assume the listing's default.
    """
    value = row.get(field)
    if value is None:
        return None
    text = str(value).strip()
    if not text or text.lower() == UNKNOWN_ATTRIBUTION:
        return None
    return text.upper()


def has_comparable_values(row) -> bool:
    """True when the row carries at least one complete estimate/actual pair."""
    return (
        row.get("eps_estimate") is not None and row.get("eps_actual") is not None
    ) or (
        row.get("revenue_estimate") is not None and row.get("revenue_actual") is not None
    )


def _same_declared_source(row) -> bool:
    estimate_source = row.get("estimate_source")
    actual_source = row.get("actual_source")
    if not estimate_source or not actual_source:
        return False
    return str(estimate_source).strip().lower() == str(actual_source).strip().lower()


def comparison_unavailable_reason(row) -> str | None:
    """Why the row's estimate/actual pair must not be subtracted (Issue #61).

    ``None`` means the pair is attributed consistently — same known currency, and
    either the same stated basis on both sides or one provider computing both
    numbers — so a surplus percentage describes a real difference.  Anything else
    returns a language-independent reason code:

    * ``currency_unknown`` — the estimate or the actual carries no currency, so
      the two numbers cannot be proven to be the same unit of money;
    * ``currency_mismatch`` — both sides are attributed and differ (quote currency
      against reporting currency);
    * ``basis_mismatch`` — both sides state a basis and the bases differ
      (GAAP against adjusted);
    * ``basis_unverified`` — different providers (or an unattributed source) and
      at least one side does not state its basis, so a GAAP-vs-adjusted or
      per-share-unit difference cannot be ruled out.

    Rows without a complete estimate/actual pair return ``None``: there is nothing
    to compare, and the read paths already render a missing value as "—".
    """
    if not has_comparable_values(row):
        return None
    estimate_currency = declared_attribution(row, "estimate_currency")
    actual_currency = declared_attribution(row, "actual_currency")
    if estimate_currency is None or actual_currency is None:
        return COMPARISON_CURRENCY_UNKNOWN
    if estimate_currency != actual_currency:
        return COMPARISON_CURRENCY_MISMATCH
    estimate_basis = declared_attribution(row, "estimate_basis")
    actual_basis = declared_attribution(row, "actual_basis")
    if estimate_basis and actual_basis:
        return None if estimate_basis == actual_basis else COMPARISON_BASIS_MISMATCH
    # At least one side left its basis unstated — and providers state it only
    # sometimes (Longbridge's calendar never does), so requiring both sides to
    # declare it refused essentially every cross-provider pair: 86% of the rows in
    # the default universe showed 「—」 with the currency already matching (AAPL,
    # AMD, AMZN …).  A stated *disagreement* remains fatal (the branch above); an
    # unstated basis is no longer treated as a suspected mismatch, because the two
    # figures have already been proven to be the same currency and the same
    # estimate/actual pair for one period.
    return None


# ── Provider-native consensus/actual pairs (Issue #147) ────────────────────
#
# Why a second pair exists at all: for an issuer whose *quote* currency differs from
# its *reporting* currency — every Chinese issuer listed in HK or as a US ADR — the
# calendar estimate (HKD/USD, restated) and the statement actual (CNY) cannot be
# subtracted, and :func:`comparison_unavailable_reason` refuses to. Measured before
# this fix: 0700.HK 2026Q3 「—」, and the same for 9988/9868/0981/BABA/PDD.

#: Row field names the read path fills when it adopts the provider's own pair.
#: Provider metrics we adopt (Issue #148). The endpoint's ``estimate_type`` answers
#: EPS_GAAP / REVENUE / EBIT / NET_INCOME_GAAP; the panel compares EPS and revenue, so
#: those two are fetched, and each carries its **own** currency.
METRIC_EPS = "EPS_GAAP"
METRIC_REVENUE = "REVENUE"
METRIC_EBIT = "EBIT"
METRIC_NET_INCOME = "NET_INCOME_GAAP"

#: Metric → the prefix its five row fields share. Table-driven because the panel now
#: compares four metrics and hand-writing twenty near-identical field names is how a
#: copy-paste typo becomes a column nobody populates.
PROVIDER_METRIC_PREFIX = {
    METRIC_EPS: "eps_pair",
    METRIC_REVENUE: "revenue_pair",
    METRIC_EBIT: "ebit_pair",
    METRIC_NET_INCOME: "net_income_pair",
}
_PAIR_SUFFIXES = ("estimate", "actual", "currency", "analysts", "source")


def pair_field_names(metric: str) -> tuple[str, ...]:
    """The five row fields carrying one metric's provider pair."""
    prefix = PROVIDER_METRIC_PREFIX[metric]
    return tuple(f"{prefix}_{suffix}" for suffix in _PAIR_SUFFIXES)


EPS_PAIR_FIELDS = pair_field_names(METRIC_EPS)
REVENUE_PAIR_FIELDS = pair_field_names(METRIC_REVENUE)
EBIT_PAIR_FIELDS = pair_field_names(METRIC_EBIT)
NET_INCOME_PAIR_FIELDS = pair_field_names(METRIC_NET_INCOME)

#: Every pair field the read path may attach, in panel order.
ALL_PAIR_FIELDS = tuple(field for metric in PROVIDER_METRIC_PREFIX
                        for field in pair_field_names(metric))

_CURRENCY_BLOCKERS = (COMPARISON_CURRENCY_MISMATCH, COMPARISON_CURRENCY_UNKNOWN)


def needs_metric_pair(row, metric: str) -> bool:
    """True when ``metric``'s comparison on this row is blocked by the currency alone.

    A basis mismatch is not fixed by the provider pair (the numbers are already in one
    currency by then), and a row with no figures at all has nothing to rescue.

    Revenue / EBIT / net income read their *own* columns; only EPS lives in the
    ``eps_*`` pair the calendar has always carried.
    """
    if metric == METRIC_EPS:
        if row.get("eps_estimate") is None and row.get("eps_actual") is None:
            return False
    elif metric == METRIC_REVENUE:
        if row.get("revenue_estimate") is None and row.get("revenue_actual") is None:
            return False
    else:
        # EBIT and net income have no Longbridge-vs-Futu column pair on the row (the
        # calendar carries consensus for them in ``consensus_ebit`` / ``consensus_net_income``
        # without a currency of their own), so they are rescued whenever a pair exists —
        # that is exactly the case these rows are blocked in.
        return bool(row.get("symbol"))
    reason = row.get("comparison_unavailable_reason") or comparison_unavailable_reason(row)
    return reason in _CURRENCY_BLOCKERS


def needs_provider_pair(row) -> bool:
    """True when the row's *EPS* comparison is blocked by the currency alone."""
    return needs_metric_pair(row, METRIC_EPS)


def attach_eps_pair(row, pair) -> dict:
    """Adopt a provider-native EPS pair on a row whose own pair is currency-blocked.

    ``pair`` is ``{currency, consensus, actual, num_analysts, source}`` or ``None``.
    The pair is only adopted when both numbers are present: showing an estimate whose
    actual is missing would replace "blocked" with "half a row".
    """
    if not pair:
        return row
    return _attach_pair(row, pair, EPS_PAIR_FIELDS)


def attach_revenue_pair(row, pair) -> dict:
    """Adopt a provider-native revenue pair (Issue #148) — same rule as EPS."""
    if not pair:
        return row
    return _attach_pair(row, pair, REVENUE_PAIR_FIELDS)


def attach_metric_pair(row, metric: str, pair) -> dict:
    """Adopt ``metric``'s provider pair on this row (Issue #149)."""
    if not pair:
        return row
    return _attach_pair(row, pair, pair_field_names(metric))


#: Sentinels the currency normaliser emits when the provider left the field empty
#: (``provenance.UNKNOWN_ATTRIBUTION`` is the literal "unknown"). A pair whose currency
#: is one of these cannot be subtracted: adoption would replace 「—（币种不同）」 with a
#: percentage computed across an unnamed currency. Production has such pairs (PHUN,
#: 2600.HK).
_UNUSABLE_CURRENCIES = (None, "", "unknown", COMPARISON_CURRENCY_UNKNOWN)


def _attach_pair(row, pair, prefix_fields) -> dict:
    estimate, actual = pair.get("consensus"), pair.get("actual")
    currency = pair.get("currency")
    if estimate is None or actual is None or currency in _UNUSABLE_CURRENCIES:
        return row
    estimate_field, actual_field, currency_field, analysts_field, source_field = prefix_fields
    row[estimate_field] = estimate
    row[actual_field] = actual
    row[currency_field] = currency
    row[analysts_field] = pair.get("num_analysts")
    row[source_field] = pair.get("source") or "futu"
    return row


def needs_revenue_pair(row) -> bool:
    """True when the row's *revenue* comparison is blocked by the currency alone."""
    return needs_metric_pair(row, METRIC_REVENUE)


def revenue_blocked(row) -> bool:
    """True when the row's revenue surplus must stay withheld.

    Issue #148: once the provider's own revenue pair is adopted the surplus is
    computable (one provider, one currency, one unit), so this predicate now answers
    "is revenue still incomparable **after** adoption" — the reason field alone can
    still say ``currency_mismatch`` because it describes the row's own two sources,
    not the adopted pair.
    """
    if row.get("revenue_estimate") is None and row.get("revenue_actual") is None:
        return False
    if row_revenue_pair(row) is not None:
        return False
    reason = row.get("comparison_unavailable_reason") or comparison_unavailable_reason(row)
    return reason is not None


def row_metric_pair(row, metric: str) -> dict | None:
    """The adopted pair for ``metric`` as a dict, or ``None`` — one shape, all metrics."""
    estimate_field, actual_field, currency_field, analysts_field, source_field = \
        pair_field_names(metric)
    estimate = row.get(estimate_field)
    actual = row.get(actual_field)
    if estimate is None or actual is None:
        return None
    return {"estimate": estimate, "actual": actual,
            "currency": row.get(currency_field),
            "num_analysts": row.get(analysts_field),
            "source": row.get(source_field)}


def row_eps_pair(row) -> dict | None:
    """The adopted EPS pair — the shape ``/decision`` and the streak consume."""
    return row_metric_pair(row, METRIC_EPS)


def row_revenue_pair(row) -> dict | None:
    """The adopted revenue pair (Issue #148)."""
    return row_metric_pair(row, METRIC_REVENUE)


def row_ebit_pair(row) -> dict | None:
    """The adopted EBIT pair (Issue #149)."""
    return row_metric_pair(row, METRIC_EBIT)


def row_net_income_pair(row) -> dict | None:
    """The adopted net-income pair (Issue #149)."""
    return row_metric_pair(row, METRIC_NET_INCOME)


# ── Display values: pair first, row columns second (Issue #154) ────────────
#
# The panel has read its figures through ``epsPair()``/``revenuePair()`` since
# #147/#148: where the provider's own pair was adopted, that pair *is* the number
# the site prints.  The iCal body kept interpolating the row columns, so one
# period carried two different figures in two outlets — ``7.371337 (HKD)`` in the
# subscription beside ``7.37 CNY`` in the panel — and 「对比：不可用（币种不同）」
# for a row whose comparison the site had already computed.  These helpers are the
# Python side of that one display rule; nothing here decides *whether* to adopt a
# pair (that stays in :func:`attach_metric_pair`).

#: The row columns a metric's estimate/actual fall back to when no pair exists.
#: EBIT and net income have no calendar column of their own (only the consensus
#: ones), which is why their actual side is ``None``.
_METRIC_ROW_COLUMNS = {
    METRIC_EPS: ("eps_estimate", "eps_actual"),
    METRIC_REVENUE: ("revenue_estimate", "revenue_actual"),
    METRIC_EBIT: ("consensus_ebit", None),
    METRIC_NET_INCOME: ("consensus_net_income", None),
}

#: Which attribution column documents each side of the row's own pair.
_ATTRIBUTION_FIELD = {"estimate": "estimate_currency", "actual": "actual_currency"}

#: The metrics the iCal body prints, in the order the panel's table shows them.
BODY_METRICS = (METRIC_REVENUE, METRIC_EPS)


def metric_pair_values(row, metric: str) -> dict | None:
    """The adopted provider pair for ``metric``, or ``None``.

    同 ``row_metric_pair``，但名字说明调用方的意图：这是「用来显示的」那一对，
    不是「行上碰巧有的」字段。Both numbers present is the contract — half a pair is
    no pair (``_attach_pair`` never writes one).
    """
    return row_metric_pair(row, metric)


def metric_value(row, metric: str, side: str, use_pair: bool = True):
    """``estimate``/``actual`` of ``metric`` as the panel shows it (Issue #154).

    Pair first, the row's own column second — exactly ``metricEstimate`` /
    ``metricActual`` in ``app-setup.js``.  ``use_pair=False`` is for the callers
    that must keep the row column: a row whose actual is still withheld (#111)
    has nothing to compare, and mixing the pair's estimate with the row's actual
    would print two currencies in one sentence.
    """
    if side not in _ATTRIBUTION_FIELD:
        raise ValueError(f"unknown side: {side!r}")
    if use_pair:
        pair = metric_pair_values(row, metric)
        if pair is not None:
            return pair[side]
    estimate_field, actual_field = _METRIC_ROW_COLUMNS[metric]
    return row.get(estimate_field if side == "estimate" else actual_field)


def metric_currency(row, metric: str, side: str, use_pair: bool = True) -> str | None:
    """The currency that belongs to :func:`metric_value`'s number.

    A pair states one currency for both sides; a row column carries its own
    ``estimate_currency`` / ``actual_currency`` and may legitimately declare none
    (``None`` then, never the listing's default — Issue #61).
    """
    if side not in _ATTRIBUTION_FIELD:
        raise ValueError(f"unknown side: {side!r}")
    if use_pair:
        pair = metric_pair_values(row, metric)
        if pair is not None:
            currency = pair.get("currency")
            return str(currency).upper() if currency else None
    return declared_attribution(row, _ATTRIBUTION_FIELD[side])


def metric_has_figures(row, metric: str) -> bool:
    """True when ``metric`` has anything to print on this row (pair or column)."""
    if metric_pair_values(row, metric) is not None:
        return True
    estimate_field, actual_field = _METRIC_ROW_COLUMNS[metric]
    return any(row.get(field) is not None
               for field in (estimate_field, actual_field) if field)


def paired_figures(row, metrics=BODY_METRICS) -> list[str] | None:
    """The printed metrics that stand entirely on the provider's own pair.

    ``None`` — meaning "do not claim a comparison" — when at least one metric the
    body prints still reads the row's own columns, or when the row prints nothing.
    Issue #154: a body that shows the pair's EPS beside the row's cross-currency
    revenue cannot say 「同一币种」 about the row.
    """
    printed = [metric for metric in metrics if metric_has_figures(row, metric)]
    if not printed:
        return None
    if not all(metric_pair_values(row, metric) is not None for metric in printed):
        return None
    return printed


def paired_currencies(row, metrics) -> list[str]:
    """Distinct currencies of the pairs behind ``metrics``, sorted for a stable body."""
    currencies = {metric_currency(row, metric, "estimate") for metric in metrics}
    return sorted(currency for currency in currencies if currency)


# ── Unreleased actuals (Issue #111) ────────────────────────────────────────
#
# ``date_status`` answers "has this event been disclosed?".  It used to be derived
# from *values alone* — ``eps_actual IS NOT NULL OR revenue_actual IS NOT NULL`` —
# while ``report_date`` came from the provider untouched, so a row dated in the
# future could read ``reported`` (18 production rows on 2026-11-03, e.g. PFIS with
# an actual EPS three days before its own report date).  A report that has not
# happened yet cannot have an actual, so the read paths need one shared rule that
# compares the two: this section is that rule.

#: Reason code for "the row carries an actual but its report date is still ahead".
#: Language-independent like the other ``COMPARISON_*`` codes; the UI owns wording.
COMPARISON_REPORT_DATE_IN_FUTURE = "report_date_in_future"


def report_date_value(row) -> date | None:
    """Return a row's ``report_date`` as a :class:`datetime.date`, or ``None``.

    Rows reach this module from psycopg (``date``), from the JSON export/API
    round-trip (ISO string) and from tests (either) — all three must compare.
    """
    value = row.get("report_date")
    if isinstance(value, datetime):
        return value.date()
    if isinstance(value, date):
        return value
    if isinstance(value, str) and value.strip():
        try:
            return date.fromisoformat(value.strip()[:10])
        except ValueError:
            return None
    return None


def _coerce_today(today) -> date:
    if today is None:
        return date.today()
    if isinstance(today, datetime):
        return today.date()
    if isinstance(today, date):
        return today
    if isinstance(today, str) and today.strip():
        try:
            return date.fromisoformat(today.strip()[:10])
        except ValueError:
            return date.today()
    return date.today()


def report_date_is_future(row, today=None) -> bool:
    """True when the row's report date has not arrived yet.

    ``today`` lets a caller pin the clock (tests, or the database's own
    ``CURRENT_DATE`` so the read path and the write path agree on the day).
    """
    report_date = report_date_value(row)
    if report_date is None:
        return False
    return report_date > _coerce_today(today)


def has_unreleased_actuals(row, today=None) -> bool:
    """True when the row states an actual for a report that has not happened.

    Also true once :func:`hide_unreleased_actuals` has already masked the row —
    the flag travels as the reason code, so a second consumer (the iCal feed reads
    rows the API already post-processed) reaches the same verdict.
    """
    if row.get("comparison_unavailable_reason") == COMPARISON_REPORT_DATE_IN_FUTURE:
        return True
    if not report_date_is_future(row, today):
        return False
    return row.get("eps_actual") is not None or row.get("revenue_actual") is not None


def unreleased_actuals_reason(row) -> str | None:
    """The reason code a withheld actual carries, or ``None`` when nothing is withheld.

    ``report_date_in_future`` means the row's numbers were masked at the read
    boundary (Issues #111/#118): there is no actual to report, so every derived
    metric has to state the same cause instead of looking like missing data.
    """
    return COMPARISON_REPORT_DATE_IN_FUTURE if has_unreleased_actuals(row) else None


def hide_unreleased_actuals(rows, today=None) -> int:
    """Mask the actuals of future-dated rows in place; return how many were masked.

    This is the single read-boundary rule (``fetch_earnings_from_db``), so the
    calendar, both exports, the iCal feed and the decision panel cannot disagree:
    the row keeps its estimates and its date, loses the numbers that cannot be
    known yet, reads ``scheduled`` (or ``predicted``) instead of ``reported``, and
    carries :data:`COMPARISON_REPORT_DATE_IN_FUTURE` so every "较预期" surface is
    withheld with a stated cause rather than an empty cell.

    It never writes: the stored actuals stay where they are (the provider's
    retraction problem is a separate decision, Issue #111 方案 3).
    """
    masked = 0
    for row in rows:
        if not has_unreleased_actuals(row, today):
            continue
        row["eps_actual"] = None
        row["revenue_actual"] = None
        row["actual_as_of"] = None
        row["date_status"] = "predicted" if row.get("is_predicted") else "scheduled"
        row["comparison_unavailable_reason"] = COMPARISON_REPORT_DATE_IN_FUTURE
        masked += 1
    return masked


def _same_actual_source(first_row, second_row) -> bool:
    """True when one provider wrote both rows' actuals."""
    first_source = first_row.get("actual_source")
    second_source = second_row.get("actual_source")
    if not first_source or not second_source:
        return False
    return str(first_source).strip().lower() == str(second_source).strip().lower()


#: The derived metrics that compare two different fiscal periods' actuals.
GROWTH_VALUE_FIELDS = {"eps": "eps_actual", "revenue": "revenue_actual"}


def growth_unavailable_reason(current_row, prior_row, metric: str = "eps") -> str | None:
    """Why two periods' actuals must not be turned into a growth percentage (#63).

    The cross-period counterpart of :func:`comparison_unavailable_reason`: 同比
    (same quarter, prior year) and 环比 (previous quarter) subtract the same
    metric from two **different** rows, so the row-level contract does not cover
    them — production rendered ``+5647.7%`` for TSM while the same panel called
    the same row's estimate/actual pair non-comparable.

    ``None`` means the two actuals are attributed consistently — a declared,
    identical currency, and either the same stated basis on both sides or both
    numbers written by one provider — so the ratio describes a real change.
    Otherwise the same language-independent reason codes as the row-level rule
    are returned (``currency_unknown`` / ``currency_mismatch`` /
    ``basis_mismatch`` / ``basis_unverified``).

    ``metric`` selects the compared column (``eps`` → ``eps_actual``,
    ``revenue`` → ``revenue_actual``).  A missing row or a missing value returns
    ``None``: there is no pair to compute, which the read paths already render as
    "—" without it being a comparability problem.
    """
    try:
        field = GROWTH_VALUE_FIELDS[metric]
    except KeyError:  # pragma: no cover - a typo must never silently compare EPS
        raise ValueError(f"unknown growth metric: {metric!r}") from None
    if not current_row or not prior_row:
        return None
    if current_row.get(field) is None or prior_row.get(field) is None:
        return None
    current_currency = declared_attribution(current_row, "actual_currency")
    prior_currency = declared_attribution(prior_row, "actual_currency")
    if current_currency is None or prior_currency is None:
        return COMPARISON_CURRENCY_UNKNOWN
    if current_currency != prior_currency:
        return COMPARISON_CURRENCY_MISMATCH
    current_basis = declared_attribution(current_row, "actual_basis")
    prior_basis = declared_attribution(prior_row, "actual_basis")
    if current_basis and prior_basis:
        return None if current_basis == prior_basis else COMPARISON_BASIS_MISMATCH
    # The row-level rule no longer treats an unstated basis as a mismatch, but a
    # *period* ratio is a different risk: the two actuals come from different
    # periods and a provider switch can change the unit as well (LITE: 4.371945
    # from Longbridge against -84.65 from Futu — the same currency, not the same
    # scale, which rendered -2037% as 同比).  One provider computing both actuals
    # is harmless; across providers an unstated basis keeps the ratio withheld.
    return None if _same_actual_source(current_row, prior_row) else COMPARISON_BASIS_UNVERIFIED


def _identity_query() -> str:
    return (
        "SELECT e.id, e.symbol, e.market, e.fiscal_year, e.fiscal_quarter,"
        " e.report_date, e.report_type, e.is_predicted,"
        " e.eps_actual, e.revenue_actual, e.updated_at"
        " FROM earnings e"
        " JOIN (VALUES %s) AS v(symbol, market, fiscal_year, fiscal_quarter)"
        " ON e.symbol = v.symbol AND e.market = v.market"
        " AND e.fiscal_year = v.fiscal_year AND e.fiscal_quarter = v.fiscal_quarter"
        " WHERE e.is_predicted = FALSE"
    )


#: Savepoint guarding a single reschedule UPDATE (Issue #52).
_RESCHEDULE_SAVEPOINT = "fincal_reschedule"

#: Entries per identity lookup of :func:`reschedule_confirmed_rows` (Issue #81).
#: Bounds one ``VALUES`` list (the query must stay a sane size for a 10k-row
#: batch) while still covering **every** entry: see the loop's comment for why the
#: lookup cannot be a single paged call.
_IDENTITY_LOOKUP_PAGE = 200

#: ``ON CONFLICT ... DO UPDATE`` fragment that lets a provider upsert confirm a
#: conflicting **prediction** row — and only while that row carries the incoming
#: row's own fiscal identity (Issue #81).
#:
#: Both provider write paths (``scripts/sync_futu.py``, ``scripts/sync_earnings.py``)
#: used a bare ``is_predicted = FALSE``: whatever row happened to hold the natural
#: key was promoted, including a prediction of a *different* fiscal period whose
#: period already has a confirmed row elsewhere — a second confirmed identity,
#: rejected by ``idx_earnings_fiscal_identity``.  Sharing the fragment keeps the
#: two paths from drifting apart again (the incident report notes the Longbridge
#: path carries the same pattern).
IDENTITY_PROMOTION_VALUE = (
    "CASE WHEN earnings.fiscal_year IS NOT DISTINCT FROM EXCLUDED.fiscal_year"
    " AND earnings.fiscal_quarter IS NOT DISTINCT FROM EXCLUDED.fiscal_quarter"
    " THEN FALSE ELSE earnings.is_predicted END"
)

CONFIRM_IDENTITY_PROMOTION = f"is_predicted = {IDENTITY_PROMOTION_VALUE}"


def revision_predicate(assignments: dict[str, str], columns, alias: str = "earnings") -> str:
    """SQL predicate: "the incoming row's effective values differ from the stored ones".

    Issue #103: ``earnings.updated_at`` is a *revision counter*, not a write
    clock — ``app/ical.py`` derives the event's ``SEQUENCE`` and ``LAST-MODIFIED``
    from it, ``app/routers/ical.py`` uses it as the feed ``Last-Modified`` floor,
    and #73's ``estimate_as_of``/``actual_as_of`` answer "when did this number
    last change".  A sync that re-serves an unchanged row must therefore leave
    all of them alone, which means the write path needs to say what it changed.

    ``assignments`` maps a column to the expression the upsert writes for it, so
    the comparison uses the *effective* value (``COALESCE``/``CASE``) rather than
    the raw incoming field: a re-delivery that carries no value for a column must
    not read as a change.  ``IS DISTINCT FROM`` is NULL-safe, so "nothing before,
    nothing after" is not a change either.
    """
    incoming = ", ".join(f"({assignments[column]})" for column in columns)
    stored = ", ".join(f"{alias}.{column}" for column in columns)
    return f"({incoming}) IS DISTINCT FROM ({stored})"


@dataclass
class RescheduleOutcome:
    """What one :func:`reschedule_confirmed_rows` pass changed and left alone.

    ``moves`` are the rows that were re-dated onto the provider's date (a
    ``kind='takeover'`` move additionally promotes a stored half-year/annual
    disclosure row to the period's quarterly release); ``skipped`` records the
    periods that could **not** be re-dated because another row already owns the
    target ``(symbol, market, report_date, report_type)`` key.  A skip is a data
    conflict to be logged/reconciled, not a failure: before Issue #52 the
    corresponding ``UPDATE`` raised ``UniqueViolation`` and aborted the synced
    run after ~10.8k of ~17.8k rows.

    ``rows`` are the caller's batch rows that may still be written (possibly
    re-typed by ``align_report_type``) and ``dropped`` the incoming rows this
    pass removed because their fiscal period is already represented: the caller
    must insert ``rows``, not its own list, or one period gets two rows again
    (Issue #50 follow-up).

    ``predictions_cleared`` are the periods whose own stale prediction held the
    provider's date and was removed so the period's confirmed row could move onto
    it (Issue #81) — the audit trail for the one step that deletes a row.
    """

    moves: list[dict] = field(default_factory=list)
    skipped: list[dict] = field(default_factory=list)
    rows: list = field(default_factory=list)
    dropped: list[dict] = field(default_factory=list)
    predictions_cleared: list[dict] = field(default_factory=list)


def _prediction_of_period(holder, key) -> bool:
    """True when a natural-key occupant is the period's own stale prediction.

    Both halves are required (Issue #81): the row must be a prediction *and* it
    must carry the period's identity.  A prediction of another fiscal period is
    that period's coming event — never this one's to delete (the Issue #54
    lesson: do not delete by code shape).
    """
    if not holder.get("is_predicted"):
        return False
    return (holder.get("fiscal_year"), holder.get("fiscal_quarter")) == (key[2], key[3])


def _delete_stale_prediction(cur, holder, key) -> bool:
    """Remove one superseded prediction row; ``True`` when a row was deleted.

    The ``WHERE`` clause repeats the whole identity — id *and* period *and*
    ``is_predicted`` — so a row that changed under a concurrent writer is left
    alone and the caller keeps its ``target_occupied`` skip instead of moving a
    date onto an unexpected occupant.
    """
    cur.execute(
        "DELETE FROM earnings WHERE id = %s AND is_predicted = TRUE"
        " AND symbol = %s AND market = %s AND fiscal_year = %s AND fiscal_quarter = %s",
        (holder["id"], key[0], key[1], key[2], key[3]),
    )
    return cur.rowcount > 0


def _target_holder(cur, symbol, market, new_date, report_type) -> dict | None:
    """Return the row already occupying a natural key, whoever it belongs to.

    ``earnings`` is unique on ``(symbol, market, report_date, report_type)`` —
    the *display* key — so the occupant decides whether a date move is possible
    at all.  Unlike :func:`_identity_query` this query deliberately filters
    neither by fiscal period (a row of another quarter is exactly the collision
    in Issue #52) nor by ``is_predicted`` (a prediction holds the same unique
    key and would raise just the same).
    """
    cur.execute(
        "SELECT e.id, e.fiscal_year, e.fiscal_quarter, e.is_predicted"
        " FROM earnings e"
        " WHERE e.symbol = %s AND e.market = %s AND e.report_date = %s"
        " AND e.report_type = %s"
        " LIMIT 1",
        (symbol, market, new_date, report_type),
    )
    row = cur.fetchone()
    return dict(row) if row else None


def _entry_precedes(candidate: dict, incumbent: dict) -> bool:
    """True when an incoming batch entry should represent its fiscal period.

    A quarterly release outranks a half-year/annual disclosure of the same
    period, so the annual event's later date cannot make it the period's row;
    among entries of the same kind the newest report date wins.
    """
    candidate_disclosure = is_disclosure(candidate.get("report_type"))
    incumbent_disclosure = is_disclosure(incumbent.get("report_type"))
    if candidate_disclosure != incumbent_disclosure:
        return not candidate_disclosure
    return _is_newer(candidate.get("report_date"), incumbent.get("report_date"))


def _takeover_values(entry: dict) -> tuple:
    """Bind values for :data:`_TAKEOVER_ASSIGNMENT` (report type then figures)."""
    values: list = list(entry.get("values") or ())
    while len(values) < 4:
        values.append(None)
    return (entry["report_type"], *values[:4])


#: SET clause that promotes a stored disclosure row to the period's release row.
#: Incoming figures win (`COALESCE` keeps the disclosure's number only where the
#: release event itself carried none), and the previous values stay recoverable
#: through ``earnings_estimate_snapshots``/the reconciliation backup tables.
_TAKEOVER_ASSIGNMENT = (
    "report_type = %s,"
    " eps_estimate = COALESCE(%s, eps_estimate),"
    " eps_actual = COALESCE(%s, eps_actual),"
    " revenue_estimate = COALESCE(%s, revenue_estimate),"
    " revenue_actual = COALESCE(%s, revenue_actual),"
    " updated_at = NOW()"
)


@dataclass
class SameDateOutcome:
    """What :func:`settle_same_date_rows` wrote, dropped and promoted.

    ``rows`` are the rows the caller may still insert; ``dropped`` are the
    disclosures that this announcement already had a row for (either a release in
    the same batch, or a stored release on that date); ``promoted`` are stored
    disclosure rows that this batch's release turned into the period's release row
    (the row id, so the caller can log it).
    """

    rows: list = field(default_factory=list)
    dropped: list = field(default_factory=list)
    promoted: list = field(default_factory=list)


def settle_same_date_rows(cur, rows, *, symbol=0, market=1, report_date=3,
                          report_type=4, fiscal_year=5, fiscal_quarter=6) -> SameDateOutcome:
    """Make one announcement one row, independent of its fiscal label (Issue #87).

    The provider emits the same announcement as a quarterly ``release`` and as a
    half-year/annual ``disclosure``, and the two rows need not share a fiscal
    identity: the release may still carry a pre-#75 label (``FY2026 Q4``) while the
    disclosure is the corrected ``Q2``, and for ADR symbols neither row carries an
    identity at all.  ``reschedule_confirmed_rows`` groups by *fiscal identity*, so
    it never sees those pairs — and the table's unique key is
    ``(symbol, market, report_date, report_type)``, so the second event was simply
    inserted: 85 duplicate groups in production.

    This pass is date-based instead:

    * an incoming disclosure whose date already has a release (in this batch or
      stored) is dropped — the release is the period's own event (Issue #50);
    * an incoming release whose date is held by a single stored disclosure
      *promotes* that row (``report_type`` becomes the release's, and a NULL fiscal
      identity is filled from the release) so the caller's upsert merges into it
      instead of adding a twin.  The promotion runs in a savepoint and is skipped
      if it would collide, so a data conflict costs one row, not the batch.
    """
    from psycopg2 import errors as pg_errors

    def date_key(value):
        """The report date as a ``date`` — the batch carries ISO strings, the DB rows carry dates."""
        if isinstance(value, datetime):
            return value.date()
        if isinstance(value, date):
            return value
        try:
            return date.fromisoformat(str(value)[:10])
        except (TypeError, ValueError):
            return str(value)

    release_dates = {
        (row[symbol], row[market], date_key(row[report_date]))
        for row in rows if not is_disclosure(row[report_type])
    }
    kept: list = []
    dropped: list = []
    for row in rows:
        if is_disclosure(row[report_type]) and (
            (row[symbol], row[market], date_key(row[report_date])) in release_dates
        ):
            dropped.append(row)
            continue
        kept.append(row)
    if not kept:
        return SameDateOutcome(rows=[], dropped=dropped)

    pairs = sorted({(row[symbol], row[market], date_key(row[report_date])) for row in kept})
    cur.execute(
        """SELECT id, symbol, market, report_date, report_type, is_predicted
           FROM earnings
           WHERE (symbol, market, report_date) IN %s""",
        (tuple(pairs),),
    )
    stored: dict[tuple, list[dict]] = {}
    for record in cur.fetchall() or ():
        if not isinstance(record, dict) or "symbol" not in record:
            # A cursor without a dict row factory cannot describe stored rows;
            # the pass then simply has nothing to compare against.
            continue
        entry = dict(record)
        stored.setdefault(
            (entry["symbol"], entry["market"], date_key(entry["report_date"])), []
        ).append(entry)

    promoted: list = []
    survivors: list = []
    for row in kept:
        key = (row[symbol], row[market], date_key(row[report_date]))
        group = stored.get(key, [])
        releases = [item for item in group if not is_disclosure(item["report_type"])]
        disclosures = [item for item in group if is_disclosure(item["report_type"])]

        if is_disclosure(row[report_type]) and releases:
            dropped.append(row)
            continue

        if not is_disclosure(row[report_type]) and not releases and len(disclosures) == 1:
            incumbent = disclosures[0]
            if not incumbent["is_predicted"]:
                cur.execute("SAVEPOINT earnings_same_date")
                try:
                    cur.execute(
                        """UPDATE earnings
                              SET report_type = %s,
                                  fiscal_year = CASE WHEN fiscal_year IS NULL THEN %s
                                                     ELSE fiscal_year END,
                                  fiscal_quarter = CASE WHEN fiscal_quarter IS NULL THEN %s
                                                        ELSE fiscal_quarter END,
                                  updated_at = NOW()
                            WHERE id = %s AND report_type = %s""",
                        (row[report_type] or DEFAULT_REPORT_TYPE, row[fiscal_year],
                         row[fiscal_quarter], incumbent["id"], incumbent["report_type"]),
                    )
                    cur.execute("RELEASE SAVEPOINT earnings_same_date")
                except pg_errors.UniqueViolation:
                    cur.execute("ROLLBACK TO SAVEPOINT earnings_same_date")
                    logger.warning(
                        "same-date promotion skipped %s.%s %s: row %s already owns that fiscal period",
                        row[symbol], row[market], row[report_date], incumbent["id"],
                    )
                else:
                    promoted.append({"id": incumbent["id"], "symbol": row[symbol],
                                     "market": row[market], "report_date": row[report_date],
                                     "from": incumbent["report_type"],
                                     "to": row[report_type] or DEFAULT_REPORT_TYPE})
                    incumbent["report_type"] = row[report_type] or DEFAULT_REPORT_TYPE
        survivors.append(row)
    return SameDateOutcome(rows=survivors, dropped=dropped, promoted=promoted)


def reschedule_confirmed_rows(cur, rows, *, symbol=0, market=1, report_date=3,
                              report_type=4, fiscal_year=5, fiscal_quarter=6,
                              value_fields=(7, 8, 9, 10), takeover=True,
                              align_report_type=False) -> RescheduleOutcome:
    """Move each fiscal period's confirmed row onto the provider's new date.

    ``rows`` are the raw provider tuples about to be upserted (the default
    indices match the batch layout used by ``sync_earnings`` and ``sync_futu``:
    ``symbol, market, company_name, report_date, report_type, fiscal_year,
    fiscal_quarter, ...``).

    Without this step a rescheduled event is *inserted* as a second row, because
    the table's unique key is the report date.  The row chosen to move is the one
    :func:`authority_key` already shows for that period, so the visible event
    follows the provider instead of gaining a twin.

    A move is issued only while the target natural key is free: the unique
    constraint is ``(symbol, market, report_date, report_type)``, while the
    period grouping below is ``(symbol, market, fiscal_year, fiscal_quarter)``,
    so another quarter's row (or a prediction) may already sit on the provider's
    date — updating onto it raised ``UniqueViolation`` and killed the run
    (Issue #52).  Such a period is reported in ``skipped``.

    Issue #81: that skip is only safe while the caller's ``ON CONFLICT`` merge
    cannot mint a second confirmed identity for the period, and #52 assumed more
    than holds.  A period's **own** stale prediction holding the provider's date
    is therefore no longer delegated: it is removed (``predictions_cleared``) and
    the period's confirmed row moves onto the provider's date after all, so the
    batch row merges into the confirmed row by natural key.  Delegating instead
    promoted the prediction (``is_predicted = FALSE``) next to the period's
    confirmed row and hit ``idx_earnings_fiscal_identity`` — the 2026-10-12
    Futu stage died on exactly this for ``1888.HK`` FY2026 Q2.  The provider
    upserts additionally refuse to promote a row that does not carry the incoming
    row's own identity (:data:`CONFIRM_IDENTITY_PROMOTION`).

    Every ``UPDATE`` additionally runs inside a savepoint, so a conflict that
    slips past the check (a concurrent writer) degrades to one skipped period
    instead of a failed batch.

    Report-type direction (Issue #50 follow-up): a fiscal period is one row and
    its quarterly **release** owns it, so

    * an incoming half-year/annual **disclosure** is never written for a period
      whose release row exists (stored or in this same batch) — the caller must
      insert ``outcome.rows``, which excludes it, and ``dropped`` says why;
    * a stored release row is never re-dated onto a disclosure's date;
    * an incoming release **takes over** a stored disclosure row
      (``report_type`` and the release's own figures, recorded as
      ``kind='takeover'``), so the calendar shows the quarter's figures rather
      than the disclosure's half-year/annual totals.

    Returns the :class:`RescheduleOutcome` for logging/audit.

    ``align_report_type`` is for callers whose rows carry a date and actuals but
    no period sequence (``sync_futu`` writes ``report_type='Q'``): their rows
    inherit the report type the period already stores, so the upsert updates the
    period's row instead of inserting a twin for it.  Such callers also pass
    ``takeover=False`` and ``value_fields=()``, meaning no stored row changes its
    report type or values — a date/actual provider never promotes or demotes a
    period's accounting label.
    """
    from psycopg2 import errors as pg_errors
    from psycopg2.extras import execute_values

    entries: dict[tuple, dict] = {}
    for row in rows:
        candidate = {
            "symbol": row[symbol],
            "market": row[market],
            "fiscal_year": row[fiscal_year],
            "fiscal_quarter": row[fiscal_quarter],
            "report_date": row[report_date],
            "report_type": row[report_type] or DEFAULT_REPORT_TYPE,
            "values": tuple(row[index] if index < len(row) else None for index in value_fields),
        }
        key = fiscal_key(candidate)
        if key is None or report_date_of(candidate) is None:
            continue
        current = entries.get(key)
        if current is None or _entry_precedes(candidate, current):
            entries[key] = candidate

    outcome = RescheduleOutcome(rows=list(rows))
    if not entries:
        return outcome

    # In-batch rule: a disclosure loses to the release of its own period, even
    # when no row is stored yet (Longbridge returns both events in one window).
    dropped_entries: set[tuple] = set()
    for key, entry in entries.items():
        if is_disclosure(entry["report_type"]):
            continue
        for row in rows:
            if not is_disclosure(row[report_type]):
                continue
            if fiscal_key_from_parts(row[symbol], row[market], row[fiscal_year], row[fiscal_quarter]) != key:
                continue
            mark = (key, str(row[report_date]), str(row[report_type] or "").upper())
            if mark in dropped_entries:
                continue
            dropped_entries.add(mark)
            outcome.dropped.append({
                "id": None,
                "symbol": row[symbol],
                "market": row[market],
                "fiscal_year": row[fiscal_year],
                "fiscal_quarter": row[fiscal_quarter],
                "report_type": str(row[report_type] or "").upper(),
                "report_date": str(row[report_date]),
                "reason": "release_in_same_batch",
                "holder": {"id": None, "report_type": entry["report_type"]},
            })

    # Read the periods' confirmed rows page by page.  ``execute_values`` runs one
    # statement *per page* and leaves only the last page's result in the cursor,
    # so a single call for a whole batch silently truncates the identity map to
    # its last :data:`_IDENTITY_LOOKUP_PAGE` entries — a 424-row Futu batch kept
    # only its last 24 periods, the other 4 pages looked like periods with no
    # stored row at all, no move was issued for them, and their rows were
    # *inserted* next to the confirmed row the period already had, straight into
    # ``idx_earnings_fiscal_identity`` (13 such rows in the 2026-10-14 production
    # run of Issue #81).
    existing: dict[tuple, list[dict]] = {}
    keys = [list(k) for k in entries]
    for start in range(0, len(keys), _IDENTITY_LOOKUP_PAGE):
        page = keys[start:start + _IDENTITY_LOOKUP_PAGE]
        execute_values(cur, _identity_query(), page, page_size=len(page))
        for row in cur.fetchall():
            row = dict(row)
            key = fiscal_key(row)
            if not key or row.get("report_date") is None:
                continue
            existing.setdefault(key, []).append(row)

    for key, entry in entries.items():
        group = existing.get(key) or []
        if not group:
            continue
        winner = min(group, key=authority_key)
        # A date/actual provider (Futu) has no period sequence of its own: give
        # its row the report type the period stores, so the upsert updates that
        # row instead of inserting a twin for the period.
        if align_report_type and winner.get("report_type"):
            entry["report_type"] = str(winner["report_type"]).strip().upper()
        new_date = report_date_of(entry)
        if new_date is None:
            continue
        record = {
            "id": winner["id"],
            "symbol": key[0],
            "market": key[1],
            "fiscal_year": key[2],
            "fiscal_quarter": key[3],
            "report_type": entry["report_type"],
            "from": winner["report_date"].isoformat(),
            "to": new_date.isoformat(),
        }
        if is_disclosure(entry["report_type"]) and not is_disclosure(winner.get("report_type")):
            # The period's quarterly release already owns the row, so this
            # disclosure is not a row of its own — and it must not drag the
            # release onto its own date (Longbridge dates the annual report a
            # day or two after the release).
            outcome.dropped.append({
                **record, "reason": "release_row_owns_period",
                "report_date": new_date.isoformat(),
                "holder": {"id": winner["id"], "report_type": winner.get("report_type")},
            })
            dropped_entries.add((key, str(entry["report_date"]), str(entry["report_type"] or "").upper()))
            continue
        # An incoming release takes the period over from a stored disclosure row:
        # the release's own figures replace the half-year/annual totals that the
        # disclosure had left on the row.
        takeover = takeover and not is_disclosure(entry["report_type"]) and is_disclosure(winner.get("report_type"))
        if winner["report_date"] == new_date:
            if takeover:
                cur.execute(f"SAVEPOINT {_RESCHEDULE_SAVEPOINT}")
                try:
                    cur.execute(
                        "UPDATE earnings SET " + _TAKEOVER_ASSIGNMENT + " WHERE id = %s",
                        (*_takeover_values(entry), winner["id"]),
                    )
                    if cur.rowcount:
                        outcome.moves.append({**record, "kind": "takeover"})
                except pg_errors.Error as exc:  # pragma: no cover - defensive
                    cur.execute(f"ROLLBACK TO SAVEPOINT {_RESCHEDULE_SAVEPOINT}")
                    outcome.skipped.append({**record, "reason": "takeover_failed", "holder": str(exc)})
                cur.execute(f"RELEASE SAVEPOINT {_RESCHEDULE_SAVEPOINT}")
            continue
        cur.execute(f"SAVEPOINT {_RESCHEDULE_SAVEPOINT}")
        try:
            holder = _target_holder(cur, key[0], key[1], new_date, entry["report_type"])
            if holder is not None and _prediction_of_period(holder, key):
                # Issue #81 root cause: the provider's date is held by this very
                # period's stale prediction (the predictor dates a period at the
                # season's median month, which is exactly where a provider later
                # announces it).  Removing it frees the natural key, so the row
                # below moves onto the provider's date and the batch row merges
                # into the *confirmed* row instead of the upsert promoting the
                # prediction next to it and colliding on the identity index.
                if _delete_stale_prediction(cur, holder, key):
                    outcome.predictions_cleared.append({
                        **record, "reason": "stale_prediction",
                        "holder": {"id": holder["id"], "fiscal_year": holder["fiscal_year"],
                                   "fiscal_quarter": holder["fiscal_quarter"]},
                    })
                    holder = None
            if holder is not None:
                # The provider's date belongs to another period, confirmed or
                # predicted.  Leave both rows and their fiscal labels alone; the
                # caller writes the remaining batch around this period.
                outcome.skipped.append({**record, "reason": "target_occupied", "holder": holder})
            elif takeover:
                cur.execute(
                    "UPDATE earnings SET report_date = %s, " + _TAKEOVER_ASSIGNMENT
                    + " WHERE id = %s AND report_date = %s",
                    (new_date, *_takeover_values(entry), winner["id"], winner["report_date"]),
                )
                if cur.rowcount:
                    outcome.moves.append({**record, "kind": "takeover"})
            else:
                cur.execute(
                    "UPDATE earnings SET report_date = %s, updated_at = NOW()"
                    " WHERE id = %s AND report_date = %s",
                    (new_date, winner["id"], winner["report_date"]),
                )
                if cur.rowcount:
                    outcome.moves.append(record)
        except pg_errors.UniqueViolation:
            cur.execute(f"ROLLBACK TO SAVEPOINT {_RESCHEDULE_SAVEPOINT}")
            outcome.skipped.append({**record, "reason": "unique_violation", "holder": None})
        cur.execute(f"RELEASE SAVEPOINT {_RESCHEDULE_SAVEPOINT}")

    if dropped_entries:
        outcome.rows = [
            row for row in rows
            if (fiscal_key_from_parts(row[symbol], row[market], row[fiscal_year], row[fiscal_quarter]),
                str(row[report_date]), str(row[report_type] or "").upper()) not in dropped_entries
        ]
    elif align_report_type:
        outcome.rows = _retyped_rows(rows, entries, symbol=symbol, market=market,
                                     fiscal_year=fiscal_year, fiscal_quarter=fiscal_quarter,
                                     report_type=report_type)
    for drop in outcome.dropped:
        logger.info(
            "dropped %s disclosure %s.%s FY%s Q%s (%s): %s",
            drop["report_type"], drop["symbol"], drop["market"], drop["fiscal_year"],
            drop["fiscal_quarter"], drop["report_date"], drop["reason"],
        )
    for clear in outcome.predictions_cleared:
        logger.info(
            "reschedule cleared %s.%s FY%s Q%s stale prediction %s → %s (confirmed row %s, "
            "prediction %s, Issue #81)",
            clear["symbol"], clear["market"], clear["fiscal_year"], clear["fiscal_quarter"],
            clear["from"], clear["to"], clear["id"], clear["holder"]["id"],
        )
    for skip in outcome.skipped:
        logger.warning(
            "reschedule skipped %s.%s FY%s Q%s: %s → %s (row %s, %s, held by %s)",
            skip["symbol"], skip["market"], skip["fiscal_year"], skip["fiscal_quarter"],
            skip["from"], skip["to"], skip["id"], skip["reason"], skip["holder"],
        )
    return outcome


def _retyped_rows(rows: list, entries: dict, *, symbol: int, market: int, fiscal_year: int,
                  fiscal_quarter: int, report_type: int) -> list:
    """Copy the batch rows that had their report type aligned to the stored one."""
    aligned: list = []
    for row in rows:
        entry = entries.get(
            fiscal_key_from_parts(row[symbol], row[market], row[fiscal_year], row[fiscal_quarter])
        )
        if entry is None or str(entry["report_type"] or "").upper() == str(row[report_type] or "").upper():
            aligned.append(row)
            continue
        row = list(row)
        row[report_type] = entry["report_type"]
        aligned.append(tuple(row))
    return aligned
