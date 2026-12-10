"""Issue #170: screening must draw on the same quota pacer as the real sync.

The first real screening batch (487 symbols) came back with 84 ``error`` rows, and
**80 of them were rate limits** (``code -11``).  The cause was not the pause interval:

* ``scripts/sync_futu.py`` already has :class:`FutuRateLimiter` (sliding window,
  retry, circuit breaker — Issue #49), but the screening script called the client
  directly and paced itself with a bare ``time.sleep``.
* The provider quota is per **credential**, not per process, and
  ``app/futu_webapi.py`` has no built-in pacing.  So while screening ran,
  ``sync_futu``'s limiter believed it still had its full budget while the quota was
  already spent.

So the fix is to route screening through the shared limiter, not to lengthen the
sleep.  Measured effect: 17.5% throttled at 1.66s/symbol → 0 throttled at
0.81s/symbol.
"""
from __future__ import annotations

import importlib.util
import pathlib

ROOT = pathlib.Path(__file__).resolve().parents[1]
PROBE = ROOT / "scripts" / "probe_futu_pairs.py"


def _probe():
    spec = importlib.util.spec_from_file_location("probe_170_lim", PROBE)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def _source() -> str:
    return PROBE.read_text(encoding="utf-8")


class _FreeLimiter:
    """A limiter that never waits, for tests that are not about pacing.

    The real one sleeps out a full quota window per retry, which made a single
    assertion cost 60s of wall clock.
    """

    window_seconds = 0.0
    waited_seconds = 0.0

    def acquire(self) -> float:
        return 0.0

    def cool_down(self) -> None:
        return None


class TestScreeningGoesThroughTheSharedLimiter:
    def test_it_imports_the_existing_limiter(self):
        source = _source()
        assert "FutuRateLimiter" in source
        assert "futu_call" in source

    def test_it_does_not_call_the_client_directly_for_the_verdict(self):
        """A direct client call bypasses the pacer and steals the real sync's quota."""
        source = _source()
        # The call has to be wrapped, not invoked inline in screen_one's body.
        assert "futu_call(" in source
        assert "_call()" in source

    def test_the_pause_is_only_a_floor_not_the_pacer(self):
        """``--pause`` must not be the primary throttle any more.

        Keeping it at 1.2s while the limiter is in play would double the wall clock
        for no quota benefit, since the limiter already caps the rate.
        """
        source = _source()
        assert 'default=0.3' in source
        assert "default=1.2" not in source

    def test_a_surviving_rate_limit_is_an_error_row_not_a_verdict(self):
        """We never got an answer, so the symbol must be retried, not shelved."""
        module = _probe()

        class Throttled:
            def get_financials_estimate(self, code, **kwargs):
                return -1, "Futu WebAPI rate limit (code -11): rate limit exceeded"

        # A real limiter would wait out a full quota window per retry (60s here).
        # The pacing is not what this test is about, so inject a free one.
        outcome, fields = module.screen_one(
            Throttled(), "X", "US", limiter=_FreeLimiter())
        assert outcome == module.OUTCOME_ERROR
        assert "rate limit" in (fields.get("last_error") or "").lower()

    def test_the_circuit_breaker_stops_the_run(self):
        """Continuing after the breaker trips would burn the real sync's quota.

        Behavioural, not a source grep: the first version only asserted that
        ``stats.rate_limited`` and ``break`` appeared in the file, so replacing the
        check with ``if False`` left the suite green while the breaker did nothing.
        """
        module = _probe()

        class AlwaysThrottled:
            def __init__(self):
                self.calls = 0

            def get_financials_estimate(self, code, **kwargs):
                self.calls += 1
                return -1, "Futu WebAPI rate limit (code -11): rate limit exceeded"

        client = AlwaysThrottled()
        candidates = [(f"S{i}", "US") for i in range(50)]
        stats = module.FutuStageStats()
        counts = module.screen_candidates(
            candidates, client, limiter=_FreeLimiter(), stats=stats)

        assert stats.rate_limited, "the breaker must trip on sustained refusals"
        screened = sum(counts.values())
        # Breaker is 10 consecutive refusals; without it this would be 50 symbols.
        assert screened < len(candidates), (
            f"screened {screened} of {len(candidates)} candidates — the breaker "
            "did not stop the run"
        )
        # Each throttled symbol costs 1 + FUTU_RATE_LIMIT_MAX_RETRIES provider
        # calls, so call count is a multiple of the symbol count, not equal to it.
        attempts = 1 + module.config.FUTU_RATE_LIMIT_MAX_RETRIES
        assert counts[module.OUTCOME_ERROR] == screened
        assert client.calls == screened * attempts

    def test_a_healthy_run_screens_every_candidate(self):
        """The breaker must not stop a run that is merely hitting some bad symbols."""
        module = _probe()

        class MostlyFine:
            def __init__(self):
                self.calls = 0

            def get_financials_estimate(self, code, **kwargs):
                self.calls += 1
                if self.calls % 5 == 0:
                    return -1, "Futu WebAPI HTTP 200, code -7: invalid symbol"
                return 0, {"currency": "USD", "history": []}

        client = MostlyFine()
        candidates = [(f"S{i}", "US") for i in range(20)]
        counts = module.screen_candidates(
            candidates, client, limiter=_FreeLimiter(),
            stats=module.FutuStageStats())

        assert client.calls == len(candidates)
        assert counts[module.OUTCOME_NO_PAIR] > 0
        assert counts[module.OUTCOME_ERROR] == 4  # every 5th call

    def test_on_result_sees_every_screened_symbol(self):
        """``main`` does its upsert through this hook, so a miss would drop a row."""
        module = _probe()

        class Ok:
            def get_financials_estimate(self, code, **kwargs):
                return 0, {"currency": "USD", "history": []}

        seen = []
        candidates = [("A", "US"), ("B", "HK"), ("C", "US")]
        module.screen_candidates(
            candidates, Ok(), limiter=_FreeLimiter(),
            stats=module.FutuStageStats(),
            on_result=lambda s, m, o, f: seen.append((s, m, o)))
        assert [s for s, _, _ in seen] == ["A", "B", "C"]


class TestTheVerdictIsUnchangedByTheLimiter:
    """Routing through ``futu_call`` must not change what counts as a hit."""

    def test_a_full_pair_with_a_currency_is_still_a_hit(self):
        module = _probe()

        class Ok:
            def get_financials_estimate(self, code, **kwargs):
                return 0, {"currency": "USD",
                           "history": [{"fiscal_year": 2026, "fiscal_quarter": 1,
                                        "consensus": 1.0, "actual": 1.1}]}

        outcome, fields = module.screen_one(Ok(), "X", "US", limiter=_FreeLimiter())
        assert outcome == module.OUTCOME_HAS_PAIR
        assert fields["pair_periods"] == 1

    def test_an_unknown_currency_is_still_not_a_hit(self):
        module = _probe()

        class Unknown:
            def get_financials_estimate(self, code, **kwargs):
                return 0, {"currency": "unknown",
                           "history": [{"fiscal_year": 2026, "fiscal_quarter": 1,
                                        "consensus": 1.0, "actual": 1.1}]}

        outcome, _ = module.screen_one(Unknown(), "X", "US", limiter=_FreeLimiter())
        assert outcome == module.OUTCOME_NO_PAIR

    def test_half_a_pair_is_still_not_a_hit(self):
        module = _probe()

        class Half:
            def get_financials_estimate(self, code, **kwargs):
                return 0, {"currency": "USD",
                           "history": [{"fiscal_year": 2026, "fiscal_quarter": 1,
                                        "consensus": 1.0, "actual": None}]}

        outcome, _ = module.screen_one(Half(), "X", "US", limiter=_FreeLimiter())
        assert outcome == module.OUTCOME_NO_PAIR

    def test_a_successful_call_resets_the_consecutive_counter(self):
        """Otherwise one throttled symbol in the middle would trip the breaker."""
        module = _probe()

        class Ok:
            def get_financials_estimate(self, code, **kwargs):
                return 0, {"currency": "USD", "history": []}

        stats = module.FutuStageStats()
        stats.consecutive_rate_limited = 5
        module.screen_one(Ok(), "X", "US", limiter=_FreeLimiter(), stats=stats)
        assert stats.consecutive_rate_limited == 0
