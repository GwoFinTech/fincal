"""Issue #170: screening decides what is worth a full sync, and must not change
what a deploy syncs.

A full sync costs 13.5s per symbol and the candidate pool is 9,791 symbols — 36.7
hours, against a 2100s stage budget.  Screening costs 0.46s per symbol, so probing
first and syncing only the hits is what makes widening coverage affordable.

The risk this file guards is the opposite one: a flag that silently changes the
synced universe would drop calendar data on deploy.  So the default has to stay
「watchlist only」, and only a positive ``has_pair`` verdict may add a symbol.
"""
from __future__ import annotations

import importlib.util
import pathlib

import pytest

ROOT = pathlib.Path(__file__).resolve().parents[1]


def _load_sync_futu():
    spec = importlib.util.spec_from_file_location(
        "sync_futu_170", ROOT / "scripts" / "sync_futu.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


class TestTheScreeningTable:
    def test_the_migration_creates_the_table_with_all_three_outcomes(self):
        db = (ROOT / "app" / "db.py").read_text(encoding="utf-8")
        assert "CREATE TABLE IF NOT EXISTS futu_pair_coverage" in db
        # Recording only successes would make the table read as 「everything has a
        # pair」 while the failures blow up again in the real sync.
        for outcome in ("has_pair", "no_pair", "error"):
            assert f"'{outcome}'" in db, outcome

    def test_the_outcome_is_constrained_not_free_text(self):
        db = (ROOT / "app" / "db.py").read_text(encoding="utf-8")
        assert "chk_futu_pair_coverage_outcome" in db

    def test_it_is_keyed_by_symbol_and_market(self):
        # ``earnings`` keys on the pair; a symbol-only key would collide across
        # markets that share a ticker.
        db = (ROOT / "app" / "db.py").read_text(encoding="utf-8")
        assert "PRIMARY KEY (symbol, market)" in db

    def test_there_is_an_index_for_resuming_a_screening_run(self):
        # Screening picks the least-recently-checked rows, so without this index
        # 「resume where the last run stopped」 is a sort over the whole table.
        db = (ROOT / "app" / "db.py").read_text(encoding="utf-8")
        assert "idx_futu_pair_coverage_checked" in db


class TestTheScreeningScript:
    def test_it_never_writes_earnings(self):
        source = (ROOT / "scripts" / "probe_futu_pairs.py").read_text(encoding="utf-8")
        # Screening may only inform a later sync. Touching ``earnings`` here would
        # let a probe change what the calendar shows.
        assert "INSERT INTO earnings" not in source
        assert "UPDATE earnings" not in source
        assert "INSERT INTO futu_pair_coverage" in source

    def test_it_only_uses_the_cheap_call(self):
        source = (ROOT / "scripts" / "probe_futu_pairs.py").read_text(encoding="utf-8")
        assert "get_financials_estimate" in source
        # 13.5s vs 0.46s is the whole premise; fetching statements or dates here
        # would make screening as expensive as the sync it is meant to cheapen.
        assert "get_financials_statements" not in source
        assert "get_financials_earnings_price_history" not in source

    def test_it_paces_itself_because_the_quota_is_shared(self):
        source = (ROOT / "scripts" / "probe_futu_pairs.py").read_text(encoding="utf-8")
        assert "--pause" in source
        assert "time.sleep" in source

    def test_the_futu_code_join_does_not_double_the_hk_suffix(self):
        """HK rows already read ``0810.HK``; US rows are bare ``CLMT``.

        Appending unconditionally produced ``HK.6888.HK`` and every HK probe came
        back 「invalid symbol」 — a probe bug that looked exactly like 「Futu has no
        HK data」 and would have justified dropping HK from the plan.
        """
        module = _load_probe()
        assert module.futu_code_for("0810.HK", "HK") == "HK.00810"
        assert module.futu_code_for("CLMT", "US") == "US.CLMT"
        # The bug: this used to be ``HK.6888.HK``.
        assert module.futu_code_for("6888.HK", "HK") == "HK.06888"
        assert ".HK.HK" not in module.futu_code_for("6888.HK", "HK")

    def test_a_pair_without_a_usable_currency_is_not_a_hit(self):
        """``unknown`` is not a currency (Issue #148)."""
        module = _load_probe()

        class FakeClient:
            def __init__(self, payload):
                self._payload = payload

            def get_financials_estimate(self, code, **kwargs):
                return 0, self._payload

        pair = {"fiscal_year": 2026, "fiscal_quarter": 1,
                "consensus": 1.0, "actual": 1.1}
        outcome, fields = module.screen_one(
            FakeClient({"currency": "unknown", "history": [pair]}), "X", "US")
        assert outcome == module.OUTCOME_NO_PAIR
        assert "currency" in (fields.get("last_error") or "")

        outcome, _ = module.screen_one(
            FakeClient({"currency": "USD", "history": [pair]}), "X", "US")
        assert outcome == module.OUTCOME_HAS_PAIR

    def test_half_a_pair_is_not_a_hit(self):
        module = _load_probe()

        class FakeClient:
            def get_financials_estimate(self, code, **kwargs):
                return 0, {"currency": "USD",
                           "history": [{"fiscal_year": 2026, "fiscal_quarter": 1,
                                        "consensus": 1.0, "actual": None}]}

        outcome, _ = module.screen_one(FakeClient(), "X", "US")
        assert outcome == module.OUTCOME_NO_PAIR

    def test_a_failed_call_is_recorded_as_an_error_not_as_no_pair(self):
        module = _load_probe()

        class FakeClient:
            def get_financials_estimate(self, code, **kwargs):
                raise RuntimeError("transport blew up")

        outcome, fields = module.screen_one(FakeClient(), "X", "US")
        assert outcome == module.OUTCOME_ERROR
        assert "transport blew up" in fields["last_error"]


class TestSyncFutuReadsTheScreen:
    def test_only_a_positive_verdict_adds_a_symbol(self):
        source = (ROOT / "scripts" / "sync_futu.py").read_text(encoding="utf-8")
        assert "WHERE outcome = 'has_pair'" in source
        # Syncing a ``no_pair`` or ``error`` symbol would spend 13.5s re-learning
        # what the screen already said.
        assert "outcome IN" not in source

    def test_the_flag_defaults_to_off(self):
        source = (ROOT / "scripts" / "sync_futu.py").read_text(encoding="utf-8")
        assert "include_screened: bool = False" in source
        # Opt-in only: with the flag unset the stage must cover exactly the
        # watchlist it always did, or a deploy could drop calendar data.
        assert "--include-screened" in source
        assert 'action="store_true"' in source

    def test_the_default_path_does_not_query_the_screen(self):
        module = _load_sync_futu()
        source = (ROOT / "scripts" / "sync_futu.py").read_text(encoding="utf-8")
        # The screen is only read inside the flag branch.
        body = source.split("if include_screened:")[1].split("run_id = start_run")[0]
        assert "screened_pair_symbols()" in body

    def test_screened_symbols_come_back_in_the_internal_form(self):
        module = _load_sync_futu()
        # The stages consume ``AAPL.US`` / ``0700.HK``; a bare ticker would become
        # an unroutable Futu code, which is the #49 failure mode.
        import inspect
        src = inspect.getsource(module.screened_pair_symbols)
        assert 'f"{symbol}.{market}"' in src

    def test_the_existing_same_provider_pair_protection_is_untouched(self):
        """Issue #91 must survive: Futu fills gaps, it does not overwrite a pair."""
        source = (ROOT / "scripts" / "sync_futu.py").read_text(encoding="utf-8")
        assert "_KEEP_SAME_PROVIDER_PAIR_SQL" in source
        assert "AND NOT (" in source


def _load_probe():
    spec = importlib.util.spec_from_file_location(
        "probe_futu_pairs_170", ROOT / "scripts" / "probe_futu_pairs.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module
