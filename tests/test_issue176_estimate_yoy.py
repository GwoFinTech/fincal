"""Issue #176: 「预期值 / 同比」 must show the provider's estimate YoY, not 「—」.

Longbridge's finance-calendar ``data_kv`` carries ``estimate_eps_yoy`` and
``estimate_revenue_yoy`` alongside the absolute estimates on every event, but
``extract_kv()`` had no branch for them and ``earnings`` had no columns — so the
detail panel's expected column printed a hard-coded 「—」 on both lines while the
actual column showed a real growth figure.  MU 2026-12-17 (estimate EPS 37.94,
YoY +879.7%) is the issue's acceptance row.

Pinned here:

* ``extract_kv()`` parses the two ratios (negative values kept, ``--`` missing);
* the batch tuple / INSERT / upsert carry both columns at the end without
  shifting any existing index, and ``COALESCE`` keeps an already stored ratio
  when a re-delivery omits it;
* ``EarningItem`` declares both fields (see also test_response_contracts);
* the panel's expected cells call ``signedPct(epsEstimateYoy / revenueEstimateYoy)``
  and EBIT / net income keep their 「—」 promise;
* the served ``useFormatters()`` renders 8.797 → +879.7% and 3.808 → +380.8%,
  negatives with a minus sign and missing values as 「—」.
"""
from __future__ import annotations

import contextlib
import importlib.util
import json
import os
import re
import shutil
import subprocess
import sys
from pathlib import Path
from unittest import TestCase, skipUnless
from unittest.mock import MagicMock, patch

TESTS_DIR = Path(__file__).resolve().parent
if str(TESTS_DIR) not in sys.path:
    sys.path.insert(0, str(TESTS_DIR))

import frontend_contract as fc  # noqa: E402

ROOT = fc.ROOT
sys.path.insert(0, str(ROOT))

from app.schemas import EarningItem  # noqa: E402

VENDOR_VUE = ROOT / "app" / "static" / "assets" / "vendor" / "vue.global.prod.js"


def _load(name: str, relative: str):
    spec = importlib.util.spec_from_file_location(name, ROOT / relative)
    module = importlib.util.module_from_spec(spec)
    assert spec.loader is not None
    spec.loader.exec_module(module)
    return module


sync_earnings = _load("sync_earnings_issue176", "scripts/sync_earnings.py")


# ── extract_kv ──────────────────────────────────────────────────────────────

class ExtractKvTests(TestCase):
    def test_the_mu_ratios_are_kept_as_ratios(self):
        kv = sync_earnings.extract_kv([
            {"type": "estimate_eps", "value_raw": "37.94"},
            {"type": "estimate_eps_yoy", "value_raw": "8.797"},
            {"type": "estimate_revenue", "value_raw": "17864000000"},
            {"type": "estimate_revenue_yoy", "value_raw": "3.808"},
        ])
        self.assertEqual(kv["estimate_eps_yoy"], 8.797)
        self.assertEqual(kv["estimate_revenue_yoy"], 3.808)

    def test_a_negative_ratio_is_a_value(self):
        kv = sync_earnings.extract_kv([
            {"type": "estimate_eps_yoy", "value_raw": "-0.521"},
            {"type": "estimate_revenue_yoy", "value_raw": "-0.0013"},
        ])
        self.assertEqual(kv["estimate_eps_yoy"], -0.521)
        self.assertEqual(kv["estimate_revenue_yoy"], -0.0013)

    def test_double_dash_is_missing(self):
        kv = sync_earnings.extract_kv([
            {"type": "estimate_eps_yoy", "value_raw": "--"},
            {"type": "estimate_revenue_yoy", "value_raw": " -- "},
        ])
        self.assertIsNone(kv["estimate_eps_yoy"])
        self.assertIsNone(kv["estimate_revenue_yoy"])

    def test_zero_growth_is_zero_not_missing(self):
        kv = sync_earnings.extract_kv([
            {"type": "estimate_eps_yoy", "value_raw": "0.000000"},
            {"type": "estimate_revenue_yoy", "value_raw": "0"},
        ])
        self.assertEqual(kv["estimate_eps_yoy"], 0.0)
        self.assertEqual(kv["estimate_revenue_yoy"], 0.0)

    def test_a_blank_or_garbage_ratio_is_missing(self):
        self.assertIsNone(sync_earnings.extract_kv(
            [{"type": "estimate_eps_yoy", "value_raw": ""}])["estimate_eps_yoy"])
        self.assertIsNone(sync_earnings.extract_kv(
            [{"type": "estimate_revenue_yoy", "value_raw": "n/a"}])["estimate_revenue_yoy"])


# ── batch / upsert contract ─────────────────────────────────────────────────

def _row(**overrides) -> tuple:
    values = dict(
        symbol="MU", market="US", company_name="Micron", report_date="2026-12-17",
        report_type="Q", fiscal_year=2027, fiscal_quarter=1,
        fiscal_identity_source="provider", eps_estimate=37.94, eps_actual=None,
        revenue_estimate=17864000000.0, revenue_actual=None, before_after="after",
        estimate_currency="USD", actual_currency=None,
        estimate_basis="unknown", actual_basis="unknown",
        estimate_eps_yoy=8.797, estimate_revenue_yoy=3.808,
    )
    values.update(overrides)
    return tuple(values[column] for column in sync_earnings._BATCH_VALUE_COLUMNS)


class _Recorder:
    def __init__(self):
        self.calls = []

    def __call__(self, cur, sql, argslist, page_size=200):
        self.calls.append({"sql": sql, "rows": list(argslist)})

    def insert(self) -> str:
        return [call["sql"] for call in self.calls if "INSERT INTO earnings " in call["sql"]][0]


class _Cursor:
    def __init__(self):
        self.executed = []
        self.rowcount = 0

    def execute(self, sql, params=None):
        self.executed.append((sql, params))

    def fetchall(self):
        return []


@contextlib.contextmanager
def _fake_db():
    ctx = MagicMock()
    ctx.__enter__.return_value = _Cursor()
    ctx.__exit__.return_value = False
    with patch.object(sync_earnings, "db_cursor", return_value=ctx):
        yield


def _insert_sql() -> tuple[str, list]:
    recorder = _Recorder()
    cursor = _Cursor()
    with patch("psycopg2.extras.execute_values", recorder), _fake_db():
        sync_earnings.flush_batch(cursor, [_row()])
    return recorder.insert(), [call["rows"] for call in recorder.calls
                               if "INSERT INTO earnings " in call["sql"]][0]


class BatchTests(TestCase):
    def test_the_two_columns_are_appended_at_the_end(self):
        self.assertEqual(
            sync_earnings._BATCH_VALUE_COLUMNS[-2:],
            ("estimate_eps_yoy", "estimate_revenue_yoy"),
        )
        # Existing positional fields used by the fiscal helpers must not move.
        self.assertEqual(sync_earnings._BATCH_VALUE_COLUMNS[:7], (
            "symbol", "market", "company_name", "report_date", "report_type",
            "fiscal_year", "fiscal_quarter"))
        self.assertEqual(sync_earnings._BATCH_VALUE_CASTS["estimate_eps_yoy"], "numeric")
        self.assertEqual(sync_earnings._BATCH_VALUE_CASTS["estimate_revenue_yoy"], "numeric")

    def test_the_insert_carries_the_values_and_the_columns(self):
        sql, rows = _insert_sql()
        alias = re.search(r"FROM \(VALUES %s\) AS v\(([^)]*)\)", sql, re.S).group(1)
        names = [name.strip() for name in alias.split(",")]
        self.assertEqual(names, list(sync_earnings._BATCH_VALUE_COLUMNS))
        self.assertEqual(len(names), len(rows[0]))
        self.assertEqual(rows[0][-2:], (8.797, 3.808))
        self.assertIn("estimate_eps_yoy", sql)
        self.assertIn("estimate_revenue_yoy", sql)

    def test_the_upsert_never_overwrites_a_stored_ratio_with_null(self):
        sql, _ = _insert_sql()
        for column in ("estimate_eps_yoy", "estimate_revenue_yoy"):
            self.assertIn(
                f"{column} = COALESCE(EXCLUDED.{column}, earnings.{column})", sql)

    def test_the_ratios_are_part_of_the_revision_contract(self):
        for column in ("estimate_eps_yoy", "estimate_revenue_yoy"):
            self.assertIn(column, sync_earnings._REVISION_COLUMNS)
            self.assertIn(column, sync_earnings._ESTIMATE_STAMP_COLUMNS)
        sql, _ = _insert_sql()
        for column in ("estimate_eps_yoy", "estimate_revenue_yoy"):
            self.assertIn(f"earnings.{column}", sql)

    def test_the_db_migration_and_response_model_declare_both_columns(self):
        db_source = (ROOT / "app" / "db.py").read_text(encoding="utf-8")
        for column in ("estimate_eps_yoy", "estimate_revenue_yoy"):
            self.assertIn(f'("{column}", "NUMERIC")', db_source)
            self.assertIn(column, EarningItem.model_fields)
            self.assertIsNone(EarningItem.model_fields[column].default)


# ── panel markup + served formatter ─────────────────────────────────────────

def _panel_table() -> str:
    html = fc.read_index()
    return html[html.index("业绩对比"):html.index("Longbridge 一致预期")]


class PanelMarkupTests(TestCase):
    def test_the_expected_cells_call_the_ratio_helpers(self):
        table = _panel_table()
        self.assertIn("signedPct(revenueEstimateYoy(selectedEarning))", table)
        self.assertIn("signedPct(epsEstimateYoy(selectedEarning))", table)
        # Only the two metrics the provider supplies; no invented EBIT/net-income
        # estimate YoY promise.
        self.assertEqual(table.count("EstimateYoy(selectedEarning)"), 2)

    def test_the_helpers_are_exposed_to_the_template(self):
        keys = fc.exposed_setup_keys(fc.read_app_js())
        for name in ("epsEstimateYoy", "revenueEstimateYoy"):
            self.assertIn(name, keys)
        self.assertEqual(fc.dangling_bindings(fc.read_index(), keys), set())


PROBE = r"""
{formatters}
const fmt = useFormatters();
const mu = {mu};
const qcom = {qcom};
const none = {none};
console.log(JSON.stringify({{
  mu_eps: fmt.signedPct(fmt.epsEstimateYoy(mu)),
  mu_revenue: fmt.signedPct(fmt.revenueEstimateYoy(mu)),
  qcom_eps: fmt.signedPct(fmt.epsEstimateYoy(qcom)),
  missing: fmt.signedPct(fmt.epsEstimateYoy(none)),
  missing_revenue: fmt.signedPct(fmt.revenueEstimateYoy(none)),
  blank: fmt.signedPct(fmt.epsEstimateYoy({{estimate_eps_yoy: ""}})),
  exported: ['epsEstimateYoy', 'revenueEstimateYoy']
    .every(k => typeof fmt[k] === 'function'),
}}));
"""


@skipUnless(shutil.which("node"), "node is required for the JS behaviour check")
class ServedFormatterTests(TestCase):
    @classmethod
    def setUpClass(cls):
        probe = PROBE.format(
            formatters=fc.function_source(fc.read_app_js(), "useFormatters"),
            mu=json.dumps({"estimate_eps": 37.94, "estimate_eps_yoy": 8.797,
                           "estimate_revenue": 17864000000.0,
                           "estimate_revenue_yoy": 3.808}),
            qcom=json.dumps({"estimate_eps": 1.32, "estimate_eps_yoy": -0.521}),
            none=json.dumps({"estimate_eps": 1.32}),
        )
        completed = subprocess.run(["node", "-e", probe], capture_output=True,
                                   text=True, timeout=30)
        assert completed.returncode == 0, completed.stderr
        cls.out = json.loads(completed.stdout.strip().splitlines()[-1])

    def test_mu_prints_the_issue_numbers(self):
        self.assertEqual(self.out["mu_eps"], "+879.7%")
        self.assertEqual(self.out["mu_revenue"], "+380.8%")

    def test_a_negative_ratio_keeps_its_minus_sign(self):
        self.assertEqual(self.out["qcom_eps"], "-52.1%")

    def test_missing_or_blank_values_still_print_a_dash(self):
        self.assertEqual(self.out["missing"], "—")
        self.assertEqual(self.out["missing_revenue"], "—")
        self.assertEqual(self.out["blank"], "—")

    def test_both_helpers_are_in_the_exposed_formatters(self):
        self.assertTrue(self.out["exported"])
