"""iCal (.ics) feed generation for user watchlist."""
import math
import re
from datetime import date, datetime, time, timedelta, timezone
from decimal import ROUND_HALF_UP, Decimal
from urllib.parse import quote
from zoneinfo import ZoneInfo

from . import config, fiscal


_MARKET_TZ = {
    "US": ZoneInfo("America/New_York"),
    "HK": ZoneInfo("Asia/Hong_Kong"),
}


def _utc_ical_timestamp(report_date: date, hhmmss: str, market: str = "US") -> str:
    """Convert a market-local wall-clock time to an explicit UTC iCal value."""
    local = datetime.combine(
        report_date,
        time(int(hhmmss[:2]), int(hhmmss[2:4]), int(hhmmss[4:6])),
        tzinfo=_MARKET_TZ.get(market, _MARKET_TZ["US"]),
    )
    return local.astimezone(timezone.utc).strftime("%Y%m%dT%H%M%SZ")


# Market-local report times are converted to UTC; Mac Calendar then renders
# them in the user's configured timezone.


def _escape_ical(value: object) -> str:
    return (str(value).replace("\\", "\\\\").replace(";", "\\;")
            .replace(",", "\\,").replace("\r\n", "\\n")
            .replace("\r", "\\n").replace("\n", "\\n"))


def _fold_ical_lines(lines: list[str]) -> list[str]:
    """Fold content lines at UTF-8 byte boundaries (RFC 5545)."""
    folded: list[str] = []
    for line in lines:
        raw = line.encode("utf-8")
        if len(raw) <= 75:
            folded.append(line)
            continue
        first = True
        while raw:
            limit = 75 if first else 74
            chunk = raw[:limit]
            while True:
                try:
                    text = chunk.decode("utf-8")
                    break
                except UnicodeDecodeError:
                    chunk = chunk[:-1]
            folded.append(("" if first else " ") + text)
            raw = raw[len(chunk):]
            first = False
    return folded


#: Every word the DESCRIPTION body and the calendar name use, one entry per
#: key and both languages side by side (Issue #97).
#:
#: Before this table the body was hard-coded English while the summary and its
#: markers already followed ``title_lang`` (Issue #55), so a ``zh`` subscription
#: — the default for ``/ical/{token}`` — read "中文标题 + English body".  The
#: ``en`` column holds the exact literals the feed emitted before the table
#: existed, so an ``en`` feed stays byte-identical; only ``zh`` gains new text.
#:
#: ``comparability`` is a format template rather than a bare label: the whole
#: line's punctuation is a language decision too, so ``{wording}`` and
#: ``{reason}`` are filled in by :func:`_comparability_note`.
_LABELS = {
    "company": {"en": "Company", "zh": "公司"},
    "fiscal": {"en": "Fiscal", "zh": "财季"},
    "timing": {"en": "Timing", "zh": "时间"},
    "date_source": {"en": "Date source", "zh": "日期来源"},
    "eps_estimate": {"en": "EPS Est", "zh": "EPS 预期"},
    "eps_actual": {"en": "EPS Actual", "zh": "EPS 实际"},
    # Issue #144: the site's comparison table prints revenue in the same row
    # group as EPS, the feed printed only EPS. Same table, same mechanism.
    "revenue_estimate": {"en": "Revenue Est", "zh": "营收预期"},
    "revenue_actual": {"en": "Revenue Actual", "zh": "营收实际"},
    # Issue #158: the estimate is a snapshot, and the feed printed it with no
    # date at all — a subscriber could not tell a number re-read last week from
    # one nobody has collected since August. Printed only for events that carry
    # an estimate *and* a collection stamp.
    "estimate_collected": {"en": "Estimate collected", "zh": "预期采集日期"},
    "predicted_warning": {"en": "⚠ Predicted date (not confirmed)",
                          "zh": "⚠ 预测日期（未经确认）"},
    "currency_unknown": {"en": "currency unknown", "zh": "币种未知"},
    "pre_market": {"en": "Pre-market", "zh": "盘前"},
    "after_hours": {"en": "After-hours", "zh": "盘后"},
    # Issue #155: an annual ('A') or interim ('H') disclosure carries the
    # full-year / half-year consensus, so the feed must not call it "Q4".
    "period_annual": {"en": "Annual", "zh": "年报"},
    "period_interim": {"en": "Interim", "zh": "中报"},
    "comparability": {"en": "Comparability: unavailable ({wording}; {reason})",
                      "zh": "对比：不可用（{wording}；{reason}）"},
    # Issue #154: once every printed figure comes from the provider's own pair the
    # 「不可用」 verdict describes the row's *columns*, not what the body shows.
    "comparability_provider_pair": {
        "en": "Comparability: estimate and actual from the same provider, one "
              "currency ({currency})",
        "zh": "对比：采用提供方同一币种的一致预期与实际（{currency}）",
    },
    "open_in_fincal": {"en": "Open in FinCal", "zh": "在 FinCal 打开"},
    "calendar_name": {"en": "FinCal Earnings", "zh": "FinCal 财报日历"},
}

#: Label/value divider per language: the English feed's ``": "`` is what every
#: subscriber already receives, the Chinese one uses the full-width colon.
_SEPARATOR = {"en": ": ", "zh": "："}

#: What a symbol may look like when it is put into a link (Issue #141): the
#: codes this feed actually emits — ``NVDA``, ``0700.HK``, ``BRK-B`` — and
#: nothing else.  Everything outside this set is dropped, never escaped into
#: the page's query string.
_SYMBOL_RE = re.compile(r"[A-Za-z0-9.\-]{1,20}")


def _label(key: str, title_lang: str = "en") -> str:
    """One label from :data:`_LABELS`; unknown languages read as ``en``."""
    entry = _LABELS.get(key) or {}
    return entry.get(title_lang) or entry.get("en") or ""


def _labelled(key: str, value: str, title_lang: str = "en") -> str:
    """``Company: Apple`` / ``公司：苹果`` — label, language divider, value."""
    return f"{_label(key, title_lang)}{_SEPARATOR.get(title_lang, _SEPARATOR['en'])}{value}"


def _status_marker(date_status: str, title_lang: str) -> str:
    """The ``[预测]`` / ``[未确认]`` suffix, in the feed's language (Issue #55).

    These two markers used to be hard-coded Chinese, so a ``lang=en`` subscription
    mixed ``Earnings`` with ``[预测]``. One table for both languages keeps the
    vocabulary in a single place — the same reason ``_comparability_note`` has
    one.
    """
    labels = {
        "predicted": {"zh": " [预测]", "en": " [Predicted]"},
        "unavailable": {"zh": " [未确认]", "en": " [Unconfirmed]"},
    }
    return labels.get(date_status, {}).get(title_lang) or labels.get(date_status, {}).get("zh") or ""


def _company_label(event: dict, title_lang: str) -> str:
    """The company name an event shows, in the feed's language (Issue #55).

    ``company_name`` is the display name (Kurumi's, usually Chinese — the read
    boundary resolves it with ``company_name.display_name``, Issue #139) and
    ``company_name_en`` the Latin one. An English feed uses the Latin name and
    falls back to the display name when the sync never resolved one — the
    documented rule: no empty titles, no double spaces, and never a fake
    placeholder. The gap itself is counted by the stock_names stage.
    """
    company = str(event.get("company_name") or "").strip()
    if title_lang == "zh":
        return company
    name_en = str(event.get("company_name_en") or "").strip()
    return name_en or company


def _comparability_note(reason: str, title_lang: str = "en") -> str:
    """One description line explaining why no surprise is shown (Issue #61).

    The event carries both figures, so a subscriber may reasonably expect a
    comparison; the line states the reason in words (the language the summary
    already follows) and keeps the machine-readable code for support.  The
    surrounding wording — ``Comparability: unavailable`` and the brackets —
    comes from :data:`_LABELS` since Issue #97, so the sentence is not half
    English, half Chinese.
    """
    labels = {
        "currency_mismatch": {"en": "different currencies", "zh": "币种不同"},
        "currency_unknown": {"en": "currency undeclared", "zh": "币种未标明"},
        "basis_mismatch": {"en": "different accounting bases", "zh": "口径不同"},
        "basis_unverified": {"en": "accounting base unverified", "zh": "口径未经同一来源确认"},
    }
    wording = labels.get(reason, {}).get(title_lang) or labels.get(reason, {}).get("en") or reason
    return _label("comparability", title_lang).format(wording=wording, reason=reason)


def _attributed_amount(label: str, value, currency: str | None,
                       title_lang: str = "en") -> str:
    """Render ``EPS Est: 3.34 (USD)`` — a figure always carries its currency.

    Issue #61: this description used to print the estimate and the actual side by
    side with no unit at all, so a TWD actual next to a USD estimate read like an
    enormous beat in every subscribed calendar. When the provider never declared
    the currency the line says so explicitly instead of falling back to the
    listing's currency — that placeholder follows ``title_lang`` (Issue #97);
    the label itself is chosen and passed by the caller.
    """
    if value in (None, ""):
        return ""
    placeholder = _label("currency_unknown", title_lang)
    separator = _SEPARATOR.get(title_lang, _SEPARATOR["en"])
    return f"{label}{separator}{value} ({currency or placeholder})"


#: The magnitude ladder the site's ``fmtBigNum`` uses (T/B two decimals, M/K one).
#: Order matters: the first scale the value reaches wins, exactly like
#: ``bigNumberScale`` in ``app-setup.js``.
_BIG_NUMBER_LADDER: tuple[tuple[float, str, int], ...] = (
    (1e12, "T", 2),
    (1e9, "B", 2),
    (1e6, "M", 1),
    (1e3, "K", 1),
)


def _display_big_amount(value) -> str:
    """Render a revenue figure the way the site does: ``108.98B``, ``3.88B``.

    Issue #144: revenue lives in the same magnitudes as market caps, so the raw
    column cannot be interpolated into the body — a live row would have printed
    ``营收预期：108976833310.0 (USD)`` beside the panel's ``108.98B``.  This is the
    Python side of the one rule ``useFormatters().fmtBigNum`` implements; the
    parity test runs the *served* JS under node and compares, so the two cannot
    drift apart silently.

    Below 1e3 the bare number is already readable (the served formatter falls
    through to ``toLocaleString()`` there), so the stored value is printed as-is
    rather than being forced into a ``K`` unit the site would never show.
    """
    if value in (None, ""):
        return ""
    try:
        amount = float(value)
    except (TypeError, ValueError):
        return ""
    if not math.isfinite(amount):
        return ""
    abs_value = abs(amount)
    for scale, suffix, decimals in _BIG_NUMBER_LADDER:
        if abs_value >= scale:
            # ``ROUND_HALF_UP`` mirrors ``toFixed``: a value that is exactly half
            # a unit away rounds away from zero instead of to the even digit.
            quantum = Decimal(1).scaleb(-decimals)
            rounded = Decimal(str(amount / scale)).quantize(quantum, rounding=ROUND_HALF_UP)
            return f"{rounded:.{decimals}f}{suffix}"
    return f"{amount:,.0f}" if amount.is_integer() else f"{amount:,}"


def _num_decimals(value: float) -> int:
    """How many decimals the site's ``numDecimals`` spends on ``value``.

    Two above 0.1, then one more per further decimal place so a sub-cent EPS keeps
    its significant digits (``-0.015096`` → ``4``), capped at six.
    """
    if value == 0 or abs(value) >= 0.1:
        return 2
    return min(6, 2 + math.ceil(-math.log10(abs(value))))


def _display_eps(value) -> str:
    """Render an EPS the way the site does: ``7.37``, ``-0.0151`` (Issue #154).

    The body used to interpolate the column, so a subscriber read ``7.371337``
    beside the panel's ``7.37`` in the same period.  This is the Python side of
    ``useFormatters().fmtNum``: two decimals, more below 0.1 (Issue #120's rule,
    which the panel needed for ``-0.00263``).  Rounding follows JavaScript's
    ``toFixed`` — half away from zero applied to the *binary* value, hence
    ``Decimal(float)`` (exact) rather than ``Decimal(str(...))``, so the parity
    test against the served formatter cannot disagree on a tie.
    """
    if value in (None, ""):
        return ""
    try:
        amount = float(value)
    except (TypeError, ValueError):
        return ""
    if not math.isfinite(amount):
        return ""
    decimals = _num_decimals(amount)
    quantum = Decimal(1).scaleb(-decimals)
    rounded = Decimal(amount).quantize(quantum, rounding=ROUND_HALF_UP)
    return f"{rounded:.{decimals}f}"


def _estimate_collected_line(event: dict, title_lang: str = "en") -> str:
    """``Estimate collected: 2026/11/8`` — only for an estimate that has a stamp (Issue #158).

    The same source the panel reads: the row's last snapshot
    (``estimate_collected_at``), falling back to the revision stamp
    (``estimate_as_of``) for rows older than the snapshots table. A row with no
    estimate, or with no stamp at all, adds no line — never a placeholder date.
    """
    if event.get("eps_estimate") is None and event.get("revenue_estimate") is None:
        return ""
    stamp = event.get("estimate_collected_at") or event.get("estimate_as_of")
    if isinstance(stamp, str):
        try:
            stamp = datetime.fromisoformat(stamp)
        except ValueError:
            return ""
    if isinstance(stamp, datetime):
        stamp = stamp.date()
    if not isinstance(stamp, date):
        return ""
    return _labelled("estimate_collected",
                     f"{stamp.year}/{stamp.month}/{stamp.day}", title_lang)


def _provider_pair_note(row, metrics: list[str], title_lang: str = "en") -> str:
    """The 「对比」 line for a row whose printed figures all come from pairs (#154).

    Says what the subscriber is looking at instead of claiming the row is
    incomparable: same provider, one currency, and which currency that is.
    """
    currencies = fiscal.paired_currencies(row, metrics)
    currency = "/".join(currencies) if currencies else _label("currency_unknown", title_lang)
    return _label("comparability_provider_pair", title_lang).format(currency=currency)


def _figure(event: dict, metric: str, side: str, unreleased: bool):
    """The number and declared currency the body prints for one side (Issue #154).

    Pair first, row column second — the panel's own order.  A row whose actual is
    withheld (#111) keeps its row columns: nothing is comparable yet, and swapping
    only the estimate's currency would leave the 「币种不同」 note contradicting the
    figure above it.
    """
    use_pair = not unreleased
    return (fiscal.metric_value(event, metric, side, use_pair=use_pair),
            fiscal.metric_currency(event, metric, side, use_pair=use_pair))


def _event_moment(event: dict) -> datetime | None:
    """Parse the row's write timestamp (``updated_at``).

    Returns ``None`` when the event carries no usable timestamp, so callers can
    pick their own deterministic fallback.  Naive timestamps are read as UTC.
    ``created_at`` used to be read as a fallback, but ``earnings`` has no such
    column (Issue #73), so it could only ever be ``None``.
    """
    value = event.get("updated_at")
    if isinstance(value, datetime):
        return value.astimezone(timezone.utc) if value.tzinfo else value.replace(tzinfo=timezone.utc)
    if isinstance(value, str):
        try:
            parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
        except ValueError:
            return None
        return parsed.astimezone(timezone.utc) if parsed.tzinfo else parsed.replace(tzinfo=timezone.utc)
    return None


def _stable_event_stamp(event: dict, report_date: date) -> str:
    """Return a stable UTC modification stamp for an event.

    Prefer the database update timestamp. The report date is a deterministic
    fallback; request time must never be used for LAST-MODIFIED.
    """
    moment = _event_moment(event) or datetime.combine(report_date, time.min, tzinfo=timezone.utc)
    return moment.astimezone(timezone.utc).strftime("%Y%m%dT%H%M%SZ")


#: Base instant for emitted ``SEQUENCE`` values.  Subtracting a fixed epoch keeps
#: the number small — RFC 5545 §3.3.8 defines ``integer`` as a signed 32-bit
#: value — while staying strictly monotone in the row's ``updated_at``.  With
#: ``_SEQUENCE_STRIDE`` = 2 the 32-bit ceiling falls around 2054.
_SEQUENCE_EPOCH = datetime(2020, 1, 1, tzinfo=timezone.utc)

#: One revision step per second, leaving the low bit to the revision rank.
_SEQUENCE_STRIDE = 2

#: Revision rank: a tentative (predicted) date is always revised *into* a
#: confirmed one, never the other way round, so the confirmed row must outrank
#: the prediction even when both were written inside the same second.
_SEQUENCE_RANK_PREDICTED = 0
_SEQUENCE_RANK_CONFIRMED = 1


def _is_tentative(event: dict) -> bool:
    """True while the row is still an unconfirmed prediction for this period.

    Mirrors the "still a prediction" signals the generator already keys off
    (``is_predicted`` and the derived ``date_status``).  It only feeds the
    revision rank; the emitted ``STATUS`` / summary markers are unchanged.
    """
    return bool(event.get("is_predicted")) or event.get("date_status") == "predicted"


def _event_sequence(event: dict, report_date: date) -> int:
    """Return the VEVENT revision number (RFC 5545 §3.8.7.4).

    ``SEQUENCE`` must *increase* whenever a component is revised: clients
    (Outlook in particular) discard an update whose sequence is not newer than
    the copy they already hold.  The previous implementation hashed the event
    content, which has nothing to do with revision order — a confirmed date
    could be emitted with a *smaller* sequence than the prediction it replaced,
    and consecutive estimate corrections went up and down at random, so
    subscribers silently kept a stale date (Issue #37).

    Revision order now comes from the row's revision stamp, ``updated_at``,
    which every earnings write path advances when — and only when — a value it
    shows actually changes (Issues #103 and #110; the sync upserts compare the
    effective values, the prediction upsert skips a converged period entirely),
    making the value monotone non-decreasing by construction:

    * seconds since :data:`_SEQUENCE_EPOCH` order the revisions themselves;
    * the low-order rank makes tentative → confirmed strictly greater even when
      both rows were written within the same second;
    * unchanged content (same timestamp) yields the same number, so a feed that
      did not change never makes clients treat it as a new revision.

    Rows without a timestamp (in-memory callers, legacy rows) fall back to their
    report date so the value stays deterministic between requests.
    """
    moment = _event_moment(event) or datetime.combine(report_date, time.min, tzinfo=timezone.utc)
    seconds = int((moment - _SEQUENCE_EPOCH).total_seconds())
    rank = _SEQUENCE_RANK_PREDICTED if _is_tentative(event) else _SEQUENCE_RANK_CONFIRMED
    return max(0, seconds * _SEQUENCE_STRIDE + rank)


def _event_uid(event: dict, report_date: date) -> str:
    """Persistent VEVENT identity for an earnings record (RFC 5545).

    RFC 5545 treats the UID as the identity of a calendar component: when the
    same logical event is revised — a predicted date confirmed, or a date
    rescheduled — it must keep the same UID so clients update the event in place
    rather than delete + recreate it.  Deriving the UID from ``report_date``
    (the previous behaviour) broke that for exactly this revision path.  The
    persistent identity is therefore the fiscal key
    (``symbol + market + fiscal_year + fiscal_quarter``); when those are missing
    we fall back to the report date (Issue #40).
    """
    symbol = event.get("symbol", "?")
    market = event.get("market", "US")
    fy = event.get("fiscal_year")
    fq = event.get("fiscal_quarter")
    if fy not in (None, "") and fq not in (None, ""):
        return f"fincal-{symbol}-{market}-FY{fy}-Q{fq}@{config.APP_NAME}"
    return f"fincal-{symbol}-{market}-{report_date.strftime('%Y%m%d')}@{config.APP_NAME}"


def _authority_key(event: dict, report_date: date) -> tuple:
    """Rank the row that should represent a fiscal period.

    One fiscal period can appear as several ``earnings`` rows — a predicted row
    next to a confirmed one, or two confirmed rows when the provider rescheduled
    the event (Issue #50).  The ranking lives in :func:`app.fiscal.authority_key`
    so iCal, the API, the export and the reconciliation script all pick the same
    row; this wrapper only keeps the ``report_date`` argument the generator
    already has at hand.
    """
    return fiscal.authority_key(event, report_date)


def _dedupe_events(earnings: list[dict]) -> tuple[list[str], dict]:
    """Collapse rows that map to the same UID so one fiscal period emits one VEVENT.

    Returns ``(uid_order, chosen)`` where ``uid_order`` preserves first-seen
    order and ``chosen`` maps each UID to its authoritative ``(event, date)``.
    Rows without a usable report date are dropped (mirrors the generator).
    """
    uid_order: list[str] = []
    chosen: dict[str, tuple[dict, date]] = {}
    for e in earnings:
        report_date = e.get("report_date")
        if isinstance(report_date, datetime):
            report_date = report_date.date()
        if not report_date:
            continue
        uid = _event_uid(e, report_date)
        if uid not in chosen:
            chosen[uid] = (e, report_date)
            uid_order.append(uid)
        elif _authority_key(e, report_date) < _authority_key(*chosen[uid]):
            chosen[uid] = (e, report_date)
    return uid_order, chosen


def _event_url(symbol: object, report_date: date) -> str:
    """The FinCal page for one event, or ``""`` when no public base is known.

    Issue #141: the feed said who/when/how-much but carried no way back to the
    site, so a subscriber reading 「NVDA 英伟达 Q3 财报」 had to reopen FinCal and
    page to that day by hand.  The link targets the view the SPA already
    restores from its address bar (#125/#140) plus the row's symbol, so the
    detail panel for *this* period opens on arrival.

    A self-hosted instance without ``ICAL_BASE_URL`` gets no link at all rather
    than a relative one: an ``.ics`` is read by the calendar app, which has no
    origin to resolve against — and the feed's bytes stay exactly as they were.

    ``symbol`` is the one user-controlled part of the query.  Symbols in this
    dataset are ASCII letters, digits, ``.`` and ``-`` (``0700.HK``); anything
    outside that set is dropped rather than carried into the site's query
    string, and the day link is still emitted.
    """
    base = str(getattr(config, "ICAL_BASE_URL", "") or "").strip().rstrip("/")
    if not base:
        return ""
    params = [
        ("tab", "calendar"),
        ("month", report_date.strftime("%Y-%m")),
        ("date", report_date.strftime("%Y-%m-%d")),
    ]
    code = str(symbol or "").strip()
    if _SYMBOL_RE.fullmatch(code):
        params.append(("symbol", code))
    query = "&".join(f"{key}={quote(value, safe='')}" for key, value in params)
    return f"{base}/?{query}"


def generate_ical(earnings: list[dict], user_email: str = "", title_lang: str = "en") -> str:
    """Generate iCal content from earnings records."""
    # The calendar's own name follows the feed's language too (Issue #97):
    # otherwise the calendar list shows "FinCal Earnings" next to Chinese event
    # titles, and two subscriptions become hard to tell apart.
    calendar_name = _label("calendar_name", title_lang)
    lines = [
        "BEGIN:VCALENDAR",
        "VERSION:2.0",
        "PRODID:-//FinCal//Earnings Calendar//EN",
        "CALSCALE:GREGORIAN",
        "METHOD:PUBLISH",
        f"NAME:{_escape_ical(calendar_name)}",
        f"X-WR-CALNAME:{_escape_ical(calendar_name)}",
        "X-WR-TIMEZONE:Asia/Shanghai",
        "REFRESH-INTERVAL;VALUE=DURATION:PT12H",
    ]

    uid_order, chosen = _dedupe_events(earnings)
    for uid in uid_order:
        e, report_date = chosen[uid]

        symbol = e.get("symbol", "?")
        market = e.get("market", "US")
        company = _company_label(e, title_lang)
        report_type = e.get("report_type", "Q")
        fq = e.get("fiscal_quarter", "")
        fy = e.get("fiscal_year", "")
        before_after = e.get("before_after", "")

        # Determine event time
        if before_after == "before":
            hour_start, hour_end = "080000", "090000"
            time_label = _label("pre_market", title_lang)
        elif before_after == "after":
            hour_start, hour_end = "160000", "170000"
            time_label = _label("after_hours", title_lang)
        else:
            # All-day event
            hour_start, hour_end = None, None
            time_label = ""

        # Issue #155: the period word follows the row's own disclosure type.  An
        # annual / interim event carries the whole-year / half-year consensus, so
        # "Q4" put a year's number in a quarter's slot; the UID keeps its fiscal
        # key (a new UID would recreate every subscriber's copy, Issue #40).
        period_key = {"A": "period_annual", "H": "period_interim"}.get(report_type)
        if period_key:
            fq_str = _label(period_key, title_lang)
        elif fq:
            fq_str = f"Q{fq}"
        else:
            fq_str = ""
        is_pred = e.get("is_predicted", False)
        # Issue #111: a row that states an actual for a report date still ahead has
        # not been disclosed, whatever its stored ``date_status`` says.  It must not
        # be published as a fact: no ``STATUS:CONFIRMED`` (which would overwrite the
        # subscriber's TENTATIVE copy) and no "EPS Actual" line.
        unreleased = fiscal.has_unreleased_actuals(e)
        # Issue #55: the status marker follows the feed's language; a reported
        # event carries none. `_status_marker` owns the wording for both.
        date_status = e.get("date_status", "")
        if unreleased and date_status == "reported":
            date_status = "predicted" if is_pred else "scheduled"
        date_source = e.get("date_source", "")
        source_tag = "" if date_status == "reported" else _status_marker(date_status, title_lang)
        if not source_tag and date_status != "reported" and is_pred:
            source_tag = _status_marker("predicted", title_lang)
        # The symbol already carries the market suffix for HK (e.g. 0700.HK).
        # Bare symbols are product-default US symbols, so do not append a
        # redundant `(US)` / `(HK)` marker. Put the company name next to code;
        # `company` is already resolved for the feed's language (Issue #55).
        summary_parts = [str(symbol)]
        if company:
            summary_parts.append(str(company))
        if fq_str:
            summary_parts.append(fq_str)
        # 「年报」 already ends in 报; the English pair still reads as
        # "Annual Earnings", so only the Chinese feed drops the extra word.
        if not (period_key and title_lang == "zh"):
            summary_parts.append("财报" if title_lang == "zh" else "Earnings")
        summary = " ".join(summary_parts) + source_tag
        # Company names use the cached canonical name; title_lang decides which of
        # the two stored spellings is shown (Issue #55).
        comparison_reason = e.get("comparison_unavailable_reason") or fiscal.comparison_unavailable_reason(e)
        # Issue #154: every figure below goes through the panel's own rule — the
        # provider's pair where it was adopted, the row's column otherwise — and the
        # 「对比」 line follows the figures actually printed, not the row's columns.
        paired_metrics = None if unreleased else fiscal.paired_figures(e)
        revenue_estimate, revenue_estimate_currency = _figure(e, fiscal.METRIC_REVENUE, "estimate", unreleased)
        revenue_actual, revenue_actual_currency = _figure(e, fiscal.METRIC_REVENUE, "actual", unreleased)
        eps_estimate, eps_estimate_currency = _figure(e, fiscal.METRIC_EPS, "estimate", unreleased)
        eps_actual, eps_actual_currency = _figure(e, fiscal.METRIC_EPS, "actual", unreleased)
        # Issue #141: where this event lives on the site. Empty when the
        # deployment never declared a public base URL.
        event_url = _event_url(symbol, report_date)
        # Issue #97: every label here comes from `_LABELS`, so the body follows
        # the same `title_lang` as the summary instead of staying English.
        desc_parts = [_labelled("company", company, title_lang) if company else "",
                      _labelled("fiscal", f"FY{fy} {fq_str}", title_lang) if fy else "",
                      _labelled("timing", time_label, title_lang) if time_label else "",
                      _label("predicted_warning", title_lang) if is_pred else "",
                      _labelled("date_source", date_source, title_lang)
                      if date_source and date_source != "unknown" else "",
                      # Issue #144: revenue sits above EPS in the site's
                      # comparison table, so the feed keeps the same row order.
                      # The magnitude ladder is the site's own (``fmtBigNum``),
                      # not the raw column: a revenue figure is a market-cap-sized
                      # number and would otherwise print 11 digits.
                      _attributed_amount(_label("revenue_estimate", title_lang),
                                         _display_big_amount(revenue_estimate),
                                         revenue_estimate_currency,
                                         title_lang),
                      # Issue #111 applies to revenue exactly as it does to EPS: a
                      # row that states an actual for a report date still ahead has
                      # not been disclosed, so the actual line is withheld (the
                      # STATUS stays TENTATIVE via ``unreleased``).
                      _attributed_amount(_label("revenue_actual", title_lang),
                                         None if unreleased
                                         else _display_big_amount(revenue_actual),
                                         revenue_actual_currency,
                                         title_lang),
                      _attributed_amount(_label("eps_estimate", title_lang),
                                         _display_eps(eps_estimate),
                                         eps_estimate_currency,
                                         title_lang),
                      _attributed_amount(_label("eps_actual", title_lang),
                                         None if unreleased else _display_eps(eps_actual),
                                         eps_actual_currency,
                                         title_lang),
                      # Issue #158: the figures above are a snapshot; say when it
                      # was collected, from the same stamp the panel ages.
                      _estimate_collected_line(e, title_lang),
                      _provider_pair_note(e, paired_metrics, title_lang)
                      if paired_metrics and comparison_reason
                      else _comparability_note(comparison_reason, title_lang) if comparison_reason
                      else "",
                      _labelled("open_in_fincal", event_url, title_lang) if event_url else ""]
        desc = "\n".join(p for p in desc_parts if p)

        dt_str = report_date.strftime("%Y%m%d")
        # UID is the persistent fiscal identity computed during dedup, so a
        # predicted -> confirmed (or rescheduled) revision keeps the same UID
        # and clients update the event in place (Issue #40).
        stamp = _stable_event_stamp(e, report_date)
        sequence = _event_sequence(e, report_date)

        lines.append("BEGIN:VEVENT")
        lines.append(f"SEQUENCE:{sequence}")
        lines.append(f"UID:{_escape_ical(uid)}")
        lines.append(f"DTSTAMP:{stamp}")
        lines.append(f"LAST-MODIFIED:{stamp}")
        lines.append(f"SUMMARY:{_escape_ical(summary)}")
        lines.append(f"DESCRIPTION:{_escape_ical(desc)}")
        # RFC 5545 §3.8.4.6. Both are written only when a public base URL is
        # configured (#141); Google Calendar ignores URL on some platforms, so
        # the same link is also the last DESCRIPTION line.
        if event_url:
            lines.append(f"URL:{event_url}")
        lines.append(f"CATEGORIES:Earnings{',Predicted' if is_pred else ''}")

        if hour_start:
            # Explicit UTC timestamps are interpreted consistently by Apple Calendar.
            lines.append(f"DTSTART:{_utc_ical_timestamp(report_date, hour_start, market)}")
            lines.append(f"DTEND:{_utc_ical_timestamp(report_date, hour_end or hour_start, market)}")
        else:
            # Date-only events are intentionally timezone-neutral in iCalendar.
            lines.append(f"DTSTART;VALUE=DATE:{dt_str}")
            lines.append(f"DTEND;VALUE=DATE:{(report_date + timedelta(days=1)).strftime('%Y%m%d')}")

        lines.append(f"STATUS:{'TENTATIVE' if (is_pred or unreleased) else 'CONFIRMED'}")
        lines.append("END:VEVENT")

    lines.append("END:VCALENDAR")
    return "\r\n".join(_fold_ical_lines(lines))
