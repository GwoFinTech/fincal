"""Issue #169: the fiscal identity's provenance must be declared, never guessed.

The four writers used to infer ``(fiscal_year, fiscal_quarter)`` by four different
rules, and both upserts resolved a conflict with ``CASE WHEN earnings.fiscal_year IS
NULL THEN EXCLUDED.fiscal_year ELSE earnings.fiscal_year END`` — first writer wins,
the rest can only fill a blank.  Nothing on the row said whether the identity was the
provider's own statement or a calendar-month guess that is only correct for a
December year-end, so a weak identity was indistinguishable from a strong one.

These tests pin the declaration itself: which values are legal, that a write with an
identity must name its rule (and one without an identity is ``undeclared``, never a
silent ``provider``), and that an upsert may upgrade provenance but never downgrade it.
"""
from __future__ import annotations

import pytest

from app import fiscal


class TestTheDeclaredSources:
    def test_the_four_sources_are_the_ones_the_writers_can_produce(self):
        # Anything else would mean a writer invented a fifth rule without a rank.
        assert fiscal.IDENTITY_SOURCES == (
            "provider", "derived_from_closings", "calendar_heuristic", "undeclared",
        )

    def test_evidence_ranks_provider_highest_and_undeclared_lowest(self):
        rank = fiscal.IDENTITY_RANK
        assert rank[fiscal.IDENTITY_PROVIDER] > rank[fiscal.IDENTITY_FROM_CLOSINGS]
        assert rank[fiscal.IDENTITY_FROM_CLOSINGS] > rank[fiscal.IDENTITY_CALENDAR]
        assert rank[fiscal.IDENTITY_CALENDAR] > rank[fiscal.IDENTITY_UNDECLARED]

    def test_every_source_has_a_rank_and_no_other_value_does(self):
        assert set(fiscal.IDENTITY_RANK) == set(fiscal.IDENTITY_SOURCES)


class TestDeclaringAWrite:
    def test_a_write_without_an_identity_is_undeclared(self):
        # This is what the identity-less rows are labelled with.
        assert fiscal.identity_source_for(None, has_identity=False) == "undeclared"
        assert fiscal.identity_source_for("provider", has_identity=False) == "undeclared"

    def test_a_write_with_an_identity_names_its_rule(self):
        for source in ("provider", "derived_from_closings", "calendar_heuristic"):
            assert fiscal.identity_source_for(source, has_identity=True) == source

    def test_an_identity_with_no_declared_source_is_rejected(self):
        # Defaulting a silent writer to ``provider`` would re-create the exact
        # failure this column exists to expose, in the one place meant to stop it.
        with pytest.raises(ValueError, match="must declare where it came from"):
            fiscal.identity_source_for(None, has_identity=True)

    def test_an_unknown_source_is_rejected_rather_than_ranked(self):
        with pytest.raises(ValueError, match="must declare where it came from"):
            fiscal.identity_source_for("looks_about_right", has_identity=True)

    def test_undeclared_cannot_be_claimed_for_a_real_identity(self):
        # ``undeclared`` means 「never had one」; a row that has one must say how.
        with pytest.raises(ValueError):
            fiscal.identity_source_for("undeclared", has_identity=True)


class TestTheUpgradeExpression:
    def test_it_reads_the_stored_and_incoming_columns(self):
        sql = fiscal.identity_upgrade_expression()
        assert "earnings.fiscal_identity_source" in sql
        assert "EXCLUDED.fiscal_identity_source" in sql

    def test_it_accepts_a_different_column_name(self):
        sql = fiscal.identity_upgrade_expression("other_col")
        assert "earnings.other_col" in sql
        assert "EXCLUDED.other_col" in sql
        assert "fiscal_identity_source" not in sql

    def test_the_rank_sql_names_every_source_with_its_rank(self):
        sql = fiscal.identity_rank_sql("earnings.fiscal_identity_source")
        for name, rank in fiscal.IDENTITY_RANK.items():
            assert f"('{name}', {rank})" in sql

    def test_an_unknown_stored_value_ranks_below_every_declaration(self):
        # -1 puts a value this build does not know below ``undeclared``, so any
        # known declaration replaces it instead of being blocked by it.
        assert "-1" in fiscal.identity_rank_sql("earnings.fiscal_identity_source")


class TestTheWritersDeclareTheirSource:
    def test_the_longbridge_writer_records_the_rule_it_actually_ran(self):
        """``_raw_fiscal_period`` must report provenance, not just a year.

        A year with no provenance would leave the column unable to tell a provider
        statement from the month heuristic, which is the whole point of the column.
        """
        import importlib.util
        import pathlib

        root = pathlib.Path(__file__).resolve().parents[1]
        spec = importlib.util.spec_from_file_location(
            "sync_earnings_169", root / "scripts" / "sync_earnings.py")
        module = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(module)

        # Longbridge stated the year -> provider.
        assert module._raw_fiscal_period(
            {"period_type": "qf", "period": "2", "fiscal_year": "2026"},
            "2026-08-15", "HK",
        ) == (2026, 2, "qf", "provider")

        # No year from the provider -> the month heuristic ran, and says so.
        year, quarter, _ptype, source = module._raw_fiscal_period(
            {"period_type": "qf", "period": "2"}, "2026-08-15", "HK")
        assert (year, quarter) == (2026, 2)
        assert source == "calendar_heuristic"

        # Nothing derivable -> no identity, so no source to declare.
        assert module._raw_fiscal_period({}, "2026-08-15", "HK") == (None, None, "", None)

    def test_the_closing_history_outranks_the_month_rule_and_says_so(self):
        import importlib.util
        import pathlib

        root = pathlib.Path(__file__).resolve().parents[1]
        spec = importlib.util.spec_from_file_location(
            "sync_earnings_169b", root / "scripts" / "sync_earnings.py")
        module = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(module)

        closings = {("0700.HK", "HK"): [{"fiscal_year": 2025,
                                         "report_date": "2026-03-20"}]}
        _year, _quarter, _ptype, source = module._raw_fiscal_period(
            {"period_type": "qf", "period": "1"}, "2026-05-15", "HK",
            symbol="0700.HK", closings=closings)
        assert source == "derived_from_closings"

    def test_both_upserts_use_the_shared_ranking(self):
        """The ranking must come from ``fiscal`` so the two stages cannot drift.

        A Longbridge calendar guess must not be able to relabel a Futu declaration,
        which only holds if both writers compare against the same ranks.
        """
        import pathlib

        root = pathlib.Path(__file__).resolve().parents[1]
        for name in ("sync_earnings.py", "sync_futu.py"):
            source = (root / "scripts" / name).read_text(encoding="utf-8")
            assert "fiscal.identity_upgrade_expression()" in source, name
            # A hand-written rank comparison here would silently disagree with
            # ``IDENTITY_RANK`` the next time a source is added.
            assert "IDENTITY_RANK[" not in source, name


class TestTheColumnIsDeclared:
    def test_the_migration_adds_the_column_and_its_constraint(self):
        import pathlib

        root = pathlib.Path(__file__).resolve().parents[1]
        db = (root / "app" / "db.py").read_text(encoding="utf-8")
        assert '("fiscal_identity_source", "TEXT")' in db
        # The constraint is what keeps a typo in a writer from landing a fifth
        # value the read path would have to guess about.
        assert "chk_fiscal_identity_source" in db

    def test_the_constraint_is_built_from_the_enum_not_hard_coded(self):
        import pathlib

        root = pathlib.Path(__file__).resolve().parents[1]
        db = (root / "app" / "db.py").read_text(encoding="utf-8")
        assert "_fiscal.IDENTITY_SOURCES" in db

    def test_the_identity_less_backfill_only_touches_rows_without_an_identity(self):
        import pathlib

        root = pathlib.Path(__file__).resolve().parents[1]
        db = (root / "app" / "db.py").read_text(encoding="utf-8")
        assert ("WHERE fiscal_year IS NULL AND fiscal_quarter IS NULL"
                in db)
        # A row that already declared its source must keep it.
        assert "AND fiscal_identity_source IS NULL" in db

    def test_the_response_model_names_the_field(self):
        """``response_model`` drops anything it does not declare."""
        from app.schemas import EarningItem

        assert "fiscal_identity_source" in EarningItem.model_fields
        assert EarningItem.model_fields["fiscal_identity_source"].default is None
