"""Pydantic response models for FinCal API (OpenAPI schema).

All endpoints return typed response models so /openapi.json has full
schema coverage. Frontend TypeScript types are auto-generated from this.
"""
from __future__ import annotations

from datetime import date, datetime
from decimal import Decimal
from pydantic import BaseModel


# ── Common ─────────────────────────────────────────────────────────

class ErrorResponse(BaseModel):
    error: ErrorDetail

class ErrorDetail(BaseModel):
    code: str
    details: str = ""


# ── User & Config ──────────────────────────────────────────────────

class AppConfig(BaseModel):
    auth_login_url: str = ""

class UserResponse(BaseModel):
    id: int
    portal_user_id: int
    email: str
    name: str
    role: str
    is_admin: bool
    ical_token: str
    ical_url: str


# ── Watchlist ──────────────────────────────────────────────────────

class WatchlistItem(BaseModel):
    symbol: str
    market: str

class WatchlistAddResult(BaseModel):
    symbol: str | None = None
    market: str | None = None
    status: str | None = None

class WatchlistRemoveResult(BaseModel):
    status: str

class IcalTokenRotation(BaseModel):
    """Outcome of an in-app subscription-token rotation (Issue #112).

    ``ical_url`` is the replacement address, published here for the same reason
    ``GET /api/me`` publishes it to its owner: the subscriber needs the new URL
    after the old one was revoked. Audit entries and logs carry ``fingerprint``
    only — never the credential itself.
    """
    user_id: int
    email: str
    ical_url: str
    fingerprint: str
    cache_entries_dropped: int

class SearchItem(BaseModel):
    symbol: str
    market: str
    company_name: str = ""
    # Issue #161: set only for an ``8xxxx.HK`` RMB counter whose main-board code
    # is tracked (``80700.HK`` → ``0700.HK``), so the reader can tell the second
    # listing apart from a second company.  Declared here because FastAPI drops
    # undeclared row fields silently (#73) — the front end would never see it.
    primary_symbol: str | None = None


# ── Earnings ───────────────────────────────────────────────────────

# Contract (Issue #73): this model must declare every field the read path
# returns — FastAPI drops undeclared row fields silently, which is how
# ``estimate_as_of`` / ``actual_as_of`` / ``consensus_normalized_net_income``
# went missing from ``/api/earnings`` while the read SQL, both exports and the
# CSV header list kept carrying them.  ``tests/test_response_contracts.py``
# asserts the read path and this model expose the same field set, in both
# directions, so the next drift turns red instead of shipping.
class EarningItem(BaseModel):
    """One earnings-calendar row."""
    id: int
    symbol: str
    market: str
    company_name: str = ""
    # The Latin company name an English iCal subscription shows (Issue #55). The
    # display name comes from Kurumi and is usually Chinese, so the two live in
    # separate columns; this field is how the read path, both exports and the
    # response model stay in agreement about it.
    company_name_en: str | None = None
    report_date: date
    report_type: str = "Q"
    fiscal_year: int | None = None
    fiscal_quarter: int | None = None
    #: Issue #169: which rule produced the identity above — ``provider``,
    #: ``derived_from_closings``, ``calendar_heuristic`` or ``undeclared``.
    #: ``None`` means the row predates the column, which is not the same as
    #: ``undeclared`` (never had an identity).  Declared here because the read
    #: path selects it and ``response_model`` drops anything it does not name.
    fiscal_identity_source: str | None = None
    before_after: str | None = None
    eps_estimate: float | None = None
    eps_actual: float | None = None
    revenue_estimate: float | None = None
    revenue_actual: float | None = None
    # Issue #176: the provider's own estimate YoY ratios (not percentages: 8.797
    # is +879.7%).  Declared here because ``response_model`` silently drops
    # undeclared fields; NULL keeps the panel's previous 「—」.
    estimate_eps_yoy: float | None = None
    estimate_revenue_yoy: float | None = None
    is_predicted: bool = False
    date_source: str | None = None
    date_status: str | None = None
    estimate_source: str | None = None
    # When each side of the pair was last collected (Issue #73). The writer has
    # maintained both columns since #61 and both exports have carried them, but
    # they were missing from this model — hence absent from every /api/earnings
    # response, i.e. "is this estimate a months-old snapshot?" was unanswerable.
    estimate_as_of: datetime | None = None
    # Issue #158: when the estimate was last *read* — ``MAX(captured_at)`` of the
    # row's snapshots, attached at the read boundary. ``estimate_as_of`` above is
    # when the number last *changed* (the writer only moves it on a revision), so
    # a long-unrevised far quarter looked weeks older than it was and blamed a
    # failing sync. ``None`` for rows older than the snapshots table (2026-08-02);
    # readers fall back to ``estimate_as_of`` for those.
    estimate_collected_at: datetime | None = None
    actual_source: str | None = None
    actual_as_of: datetime | None = None
    # Attribution of the estimate/actual pair (Issue #61): which currency and
    # which base each side is stated in, and — when they are not comparable — the
    # language-independent reason the UI must render "—" instead of a surplus.
    estimate_currency: str | None = None
    estimate_basis: str | None = None
    actual_currency: str | None = None
    actual_basis: str | None = None
    comparison_unavailable_reason: str | None = None
    # Issue #147: the provider's own EPS consensus/actual for this period, attached
    # only when the row's own pair is blocked by currency (a Chinese issuer quoted in
    # HKD/USD but reporting in CNY). Declared here because `response_model` silently
    # drops undeclared fields — the panel would otherwise never see the pair.
    eps_pair_estimate: float | None = None
    eps_pair_actual: float | None = None
    eps_pair_currency: str | None = None
    eps_pair_analysts: int | None = None
    eps_pair_source: str | None = None
    # Issue #148: the same for revenue. The endpoint's ``estimate_type`` parameter
    # (EPS_GAAP / REVENUE / …) had never been sent, so #147's "the provider publishes
    # no revenue consensus" was wrong; revenue carries its **own** currency (TSM:
    # revenue TWD, EPS USD), hence its own five fields rather than reusing the above.
    revenue_pair_estimate: float | None = None
    revenue_pair_actual: float | None = None
    revenue_pair_currency: str | None = None
    revenue_pair_analysts: int | None = None
    revenue_pair_source: str | None = None
    # Issue #149: EBIT and net income. The panel compares four metrics, and the extra
    # two are the same provider-native pair (``estimate_type`` = EBIT /
    # NET_INCOME_GAAP), each with its own currency.
    ebit_pair_estimate: float | None = None
    ebit_pair_actual: float | None = None
    ebit_pair_currency: str | None = None
    ebit_pair_analysts: int | None = None
    ebit_pair_source: str | None = None
    net_income_pair_estimate: float | None = None
    net_income_pair_actual: float | None = None
    net_income_pair_currency: str | None = None
    net_income_pair_analysts: int | None = None
    net_income_pair_source: str | None = None
    consensus_eps_gaap: float | None = None
    consensus_eps_adjusted: float | None = None
    consensus_revenue: float | None = None
    consensus_ebit: float | None = None
    consensus_net_income: float | None = None
    consensus_normalized_net_income: float | None = None
    consensus_currency: str | None = None
    consensus_fetched_at: datetime | None = None
    updated_at: datetime | None = None

class InstitutionRating(BaseModel):
    currency_symbol: str | None = None
    target_price: float | None = None
    strong_buy: int | None = None
    buy: int | None = None
    hold: int | None = None
    underperform: int | None = None
    sell: int | None = None
    recommendation: str | None = None
    provider_updated_at: str | None = None
    fetched_at: datetime | None = None
    source: str = ""
    status: str | None = None

class GuidanceStatus(BaseModel):
    status: str
    reason: str | None = None
    source: str = ""
    checked_at: datetime | None = None

class Provenance(BaseModel):
    revision_trend: str = ""
    institution_rating: str = ""
    actual_growth: str = ""
    price_reaction: str = ""
    # Issue #64: the streak is derived from the same rows as actual_growth, so its
    # provenance states the same comparability contract.
    beat_miss_streak: str = ""

class ActualGrowth(BaseModel):
    """Cross-period growth of a row's own actuals (Issue #63).

    Each ratio is only present when the two periods' actuals were attributed to
    the same currency and basis; otherwise it is ``None`` and ``<metric>_reason``
    carries the language-independent reason the UI renders "—" for.  A ratio and
    a reason are never both set.
    """
    eps_yoy: Decimal | None = None
    eps_yoy_reason: str | None = None
    eps_qoq: Decimal | None = None
    eps_qoq_reason: str | None = None
    revenue_yoy: Decimal | None = None
    revenue_yoy_reason: str | None = None
    revenue_qoq: Decimal | None = None
    revenue_qoq_reason: str | None = None
    # Issue #146: where the numbers above came from, and the base they were taken
    # against. Declared explicitly because FastAPI's ``response_model`` drops any
    # field it does not know — the panel asked for a source and got a KeyError.
    source: str | None = None
    provider_reason: str | None = None
    base: dict | None = None


class BeatMissPeriod(BaseModel):
    """The fiscal period a beat/miss run stopped at (Issue #64)."""
    fiscal_year: int | None = None
    fiscal_quarter: int | None = None


class BeatMissStreak(BaseModel):
    """Contiguous EPS beat/miss run of one quarter (Issue #64).

    ``kind`` is ``beat``/``miss`` only while every counted quarter's own
    estimate/actual pair passed :func:`app.fiscal.comparison_unavailable_reason`
    (and was adjacent, decidable and in the same direction); a run is counted
    backwards from the quarter the panel is open on.  When no run can be stated —
    the opened quarter's own pair is not comparable — ``kind`` is ``unavailable``,
    ``count`` is ``0`` and ``reason`` carries the language-independent code the UI
    renders "—" for.  ``break_period``/``break_reason`` name the quarter the count
    stopped at and why (a ``COMPARISON_*`` code, or ``missing_values`` /
    ``direction_changed`` / ``not_adjacent``).  A meaningful ``count`` and a
    ``reason`` are never both set.
    """
    kind: str = "unavailable"
    count: int = 0
    reason: str | None = None
    break_period: BeatMissPeriod | None = None
    break_reason: str | None = None


class DecisionResponse(BaseModel):
    status: str
    revision_trend: dict | None = None
    institution_rating: InstitutionRating | dict | None = None
    guidance: GuidanceStatus | dict | None = None
    provenance: Provenance | dict | None = None
    # Derived from two fiscal periods' actuals (Issue #63), declared here so the
    # generated TypeScript client types the ratio and its reason instead of
    # treating the whole object as opaque.
    actual_growth: ActualGrowth | None = None
    # Issue #146: up to 8 stored provider periods of revenue/EPS growth, charted
    # beside the revision trend. Declared so the client types the points.
    actual_growth_trend: dict | None = None
    # The streak was the last derived metric the client received untrusted
    # (Issue #64): it is declared here for the same reason as actual_growth.
    beat_miss_streak: BeatMissStreak | None = None
    # Additional dynamic fields from build_decision_metrics
    model_config = {"extra": "allow"}


# ── Popular ────────────────────────────────────────────────────────

class PopularStocks(BaseModel):
    US: list[str]
    HK: list[str]


# ── System universe (read-only, every user) ────────────────────────

class SystemUniverseItem(BaseModel):
    """One symbol of the range the whole system tracks."""

    symbol: str
    market: str
    company_name: str = ""
    # ``managed`` = FinCal's own managed watchlist, ``shared`` = the upstream
    # (Kurumi) watchlist; ``None`` when the origin could not be determined.
    origin: str | None = None


class SystemUniverseCounts(BaseModel):
    US: int
    HK: int
    total: int


class SystemUniverse(BaseModel):
    """The default watchlist every user's calendar is built from.

    Read-only by contract: it is the same universe ``/api/earnings`` (default
    view), ``/api/export`` and ``/api/popular`` serve, described with the
    metadata an operator would otherwise only see in the admin panel.
    """

    source: str
    configured: str
    type: str
    #: Coarse identifier of where the source stores its symbols (``shared_database``
    #: / ``local_managed`` / ``external_feed``).  This endpoint is open to every
    #: signed-in user, so it never carries a host, port or database name — the
    #: admin overview reports the exact value (Issue #93).
    location: str
    transport: str
    external_dependency: bool
    local_fallback: bool
    stale: bool
    error_code: str | None = None
    #: Last successful read from the configured source (ISO-8601, UTC).
    updated_at: datetime | None = None
    #: Last read attempt, successful or not.
    fetched_at: datetime | None = None
    counts: SystemUniverseCounts
    items: list[SystemUniverseItem]
    #: Codes the source offers that map onto no market FinCal serves (#66).
    skipped: list[str] = []


# ── Admin ──────────────────────────────────────────────────────────

class ManagedWatchlistItem(BaseModel):
    id: int
    symbol: str
    market: str
    created_at: datetime | None = None
    updated_at: datetime | None = None

class ManagedWatchlistInput(BaseModel):
    symbol: str
    market: str = "US"

class SyncRun(BaseModel):
    id: int
    stage: str
    source: str
    status: str
    symbol_count: int = 0
    record_count: int = 0
    error_code: str | None = None
    details: dict | None = None
    attempt: int = 1
    timeout_seconds: int = 3600
    phase: str | None = None
    current: int | None = None
    total: int | None = None
    idempotency_key: str | None = None
    started_at: datetime | None = None
    finished_at: datetime | None = None
    heartbeat_at: datetime | None = None

class SyncRunCancelResult(BaseModel):
    status: str
    run_id: int

class SyncRunRecoverResult(BaseModel):
    recovered: int

class SyncRunRetryResult(BaseModel):
    """Outcome of a retry request (Issues #19, #77).

    A retry is **not** started by this service: the scheduled pipeline
    (``scripts/cron_sync.sh``) is the only allowed entrypoint, so the request is
    recorded and executed by the next round that runs that stage.
    """
    status: str
    original_run_id: int
    request_id: int
    stage: str
    executed_by: str
    reason_code: str

class AuditLogEntry(BaseModel):
    id: int
    action: str
    actor_id: str | None = None
    actor_email: str | None = None
    target: str | None = None
    details: dict = {}
    created_at: datetime | None = None

class SourceCheck(BaseModel):
    status: str
    error: str | None = None

class DependencyProbe(BaseModel):
    """One external dependency probe inside ``HealthResponse.checks`` (Issue #70, #79).

    Its own shape so a probe verdict cannot be coerced into the freshness check
    (`SyncFreshnessCheck`) just because it carries an ``error_code``: a Kurumi
    outage or a missing/self-referencing `KURUMI_API_URL` reports
    ``dependency_not_configured`` / ``kurumi_unreachable`` here with no
    freshness fields attached.

    ``status`` is one of:

    * ``healthy`` / ``degraded`` / ``not_ready`` — the probe's subject was
      reached, and the verdict counts towards the aggregate
      ``HealthResponse.status``;
    * ``not_applicable`` (Issue #79) — the subject cannot exist where the probe
      runs (a host-side pipeline tool such as the Longbridge CLI, which the
      service image does not ship: ``error_code=`` ``tool_not_in_image``). The
      entry stays visible here, but it is excluded from the aggregate, because a
      tool this process never calls cannot make the service unhealthy.
    """
    status: str
    error_code: str | None = None
    error: str | None = None
    # Which transport answered and how fast. Added with the Futu WebAPI switch:
    # a 「healthy」 that says nothing about *how* the dependency was reached hides
    # the difference between a live signed call and a TCP socket that merely
    # accepted a connection (the OpenD probe could not tell them apart).
    transport: str | None = None
    latency_ms: int | None = None

class SyncFreshnessCheck(BaseModel):
    """Aggregate-only sync freshness (Issue #53).

    Returned on the unauthenticated ``/api/admin/health``: stage names and
    statuses only — never SQL, timestamps per stage or credentials.

    ``failed_stages`` (Issue #104) names the stages whose **most recent run**
    failed: the stage ran, and refreshed nothing.  It is separate from
    ``stale_stages`` because the last success may still be inside the
    threshold — that was exactly the case while the calendar was frozen.
    """
    status: str
    error_code: str | None = None
    threshold_hours: float | None = None
    stale_stages: list[str] = []
    never_run_stages: list[str] = []
    failed_stages: list[str] = []
    stale_data: list[str] = []
    checked_at: str | None = None

class FreshnessEntry(BaseModel):
    """Per-stage / per-derived-table freshness (admin diagnostics only)."""
    stage: str
    kind: str = "stage"
    last_success_at: str | None = None
    age_hours: float | None = None
    status: str
    error_code: str | None = None
    #: Most recent run of the stage, whatever its status (Issue #104).  ``status``
    #: is ``failed`` when that run failed; derived entries leave these empty.
    last_run_at: str | None = None
    last_run_status: str | None = None
    last_run_error_code: str | None = None

class FreshnessResponse(BaseModel):
    status: str
    error_code: str | None = None
    threshold_hours: float | None = None
    checked_at: str | None = None
    stale_stages: list[str] = []
    never_run_stages: list[str] = []
    failed_stages: list[str] = []
    stale_data: list[str] = []
    entries: list[FreshnessEntry] = []

class HealthResponse(BaseModel):
    status: str
    version: str = "dev"
    checks: dict[str, SourceCheck | DependencyProbe | SyncFreshnessCheck | dict] = {}

class ReadyResponse(BaseModel):
    status: str

class ProviderErrorStats(BaseModel):
    timeout: int = 0
    rate_limited: int = 0
    connection: int = 0
    invalid_response: int = 0

class ProviderStats(BaseModel):
    calls: int = 0
    success: int = 0
    success_rate: float = 0.0
    avg_ms: float = 0.0
    errors: ProviderErrorStats = ProviderErrorStats()

class CacheStats(BaseModel):
    hits: int = 0
    misses: int = 0
    hit_rate: float = 0.0
    stale_returns: int = 0
    refresh_ok: int = 0
    refresh_fail: int = 0

class SyncRunSummary(BaseModel):
    status: str
    cnt: int

class RecentSync(BaseModel):
    stage: str
    status: str
    started_at: datetime | None = None
    finished_at: datetime | None = None

class SourceDistribution(BaseModel):
    source: str | None = None
    date_source: str | None = None
    estimate_source: str | None = None
    count: int

class UniverseStatus(BaseModel):
    """State of the live default calendar/export universe (Issue #58)."""
    symbol_count: int = 0
    us_count: int = 0
    hk_count: int = 0
    # Codes the source offers that belong to no market FinCal serves
    # (000651.SZ / 600519.SH …): dropped from the universe, reported here so the
    # drop is visible (Issue #66).
    skipped_count: int = 0
    skipped_symbols: list[str] = []
    source: str = ""
    stale: bool = False
    error_code: str | None = None
    last_success_at: str | None = None
    fetched_at: str | None = None
    ttl_seconds: float = 0.0

class DiagnosticsResponse(BaseModel):
    providers: dict[str, ProviderStats | dict] = {}
    cache: CacheStats = CacheStats()
    # Issue #83: the same counters attributed to the cache that reported them
    # (`earnings`, `ical`). `cache` stays the aggregate so existing consumers
    # keep working; the label is the cache's own name, never a key, symbol,
    # token or user id.
    cache_by_name: dict[str, CacheStats] = {}
    sync_runs_24h: list[SyncRunSummary | dict] = []
    # Issue #53: the pipeline is weekly, so the 24h window above is empty most
    # days. `sync_runs_window` covers the configurable window instead (kept
    # alongside the legacy field for backward compatibility).
    sync_runs_window: list[SyncRunSummary | dict] = []
    sync_runs_window_hours: int = 24
    recent_syncs: list[RecentSync | dict] = []
    freshness: FreshnessResponse | None = None
    universe: UniverseStatus | None = None
    # Issue #111: rows that still claim to be disclosed while their report date is
    # ahead of today. The read path withholds their actuals, so this count is how
    # the stored inconsistency stays visible instead of needing a manual SQL query.
    future_reported: int = 0

class OverviewSource(BaseModel):
    configured: str = ""
    type: str = ""
    location: str = ""
    transport: str = ""
    external_dependency: bool = False
    local_fallback: bool = False
    symbol_count: int = 0
    error_code: str | None = None
    stale: bool = False
    last_success_at: str | None = None

class OverviewResponse(BaseModel):
    source: OverviewSource
    external_symbols: list[str] = []
    managed_watchlist: list[ManagedWatchlistItem] = []
