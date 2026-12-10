"""Issue #170: an ``error`` verdict is not an answer, so it must never be shelved.

Measured on the first real screening batch (487 symbols): 84 rows came back
``error`` and **80 of them were rate limits** (``code -11``).  A rate limit says
nothing about the symbol, so trusting it for the 30-day recheck window locked those
symbols out until 2027-01-08 and threw their coverage away for nothing.

The subtlety these tests pin is the *sense* of the condition.  The recheck test sits
inside a ``NOT EXISTS`` that excludes matching rows, so the retry rule has to read
``outcome <> 'error'``.  The first version read ``= 'error'`` — logically inverted,
and it excluded exactly the rows that needed retrying.
"""
from __future__ import annotations

import pathlib
import re

ROOT = pathlib.Path(__file__).resolve().parents[1]
PROBE = ROOT / "scripts" / "probe_futu_pairs.py"


def _candidate_sql() -> str:
    source = PROBE.read_text(encoding="utf-8")
    match = re.search(r'_CANDIDATES_SQL = """(.*?)"""', source, re.S)
    assert match, "probe_futu_pairs.py no longer defines _CANDIDATES_SQL"
    return match.group(1)


class TestAnErrorVerdictIsRetried:
    def test_the_recheck_window_does_not_cover_error_rows(self):
        sql = _candidate_sql()
        assert "c.outcome <> 'error'" in sql

    def test_the_condition_is_not_inverted(self):
        """``= 'error'`` inside a NOT EXISTS would exclude the rows to retry."""
        sql = _candidate_sql()
        # Strip SQL comments first: the file explains the inverted form in prose.
        bare = re.sub(r"--[^\n]*", "", sql)
        assert "c.outcome = 'error'" not in bare, (
            "the recheck test sits inside a NOT EXISTS that excludes matching rows; "
            "``= 'error'`` would shelve exactly the rows that need retrying"
        )

    def test_the_window_still_covers_answered_rows(self):
        sql = _candidate_sql()
        assert "checked_at > NOW()" in sql
        # A verdict we did receive has to stay trusted for the window, or every run
        # would re-probe the whole pool and screening would never converge.
        assert "days" in sql

    def test_the_docstring_says_why(self):
        source = PROBE.read_text(encoding="utf-8")
        assert "not an answer" in source or "says nothing about the symbol" in source


class TestTheThreeOutcomesStayDistinct:
    def test_error_and_no_pair_are_different_values(self):
        source = PROBE.read_text(encoding="utf-8")
        assert 'OUTCOME_HAS_PAIR = "has_pair"' in source
        assert 'OUTCOME_NO_PAIR = "no_pair"' in source
        assert 'OUTCOME_ERROR = "error"' in source

    def test_a_failed_call_never_becomes_no_pair(self):
        """Collapsing the two would hide a rate limit behind 「provider has nothing」."""
        import importlib.util

        spec = importlib.util.spec_from_file_location("probe_170_err", PROBE)
        module = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(module)

        class Raising:
            def get_financials_estimate(self, code, **kwargs):
                raise RuntimeError("rate limit")

        outcome, fields = module.screen_one(Raising(), "X", "US")
        assert outcome == module.OUTCOME_ERROR
        assert outcome != module.OUTCOME_NO_PAIR
        assert fields["last_error"]

    def test_a_non_zero_return_is_an_error_not_a_verdict(self):
        import importlib.util

        spec = importlib.util.spec_from_file_location("probe_170_ret", PROBE)
        module = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(module)

        class Refusing:
            def get_financials_estimate(self, code, **kwargs):
                return -11, "rate limit exceeded"

        outcome, _ = module.screen_one(Refusing(), "X", "US")
        assert outcome == module.OUTCOME_ERROR
