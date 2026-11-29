"""Issue #158: 「预期值采集于」必须印真的采集时间，不是「值最后变化」。

`#153`/`#157` 把 `earnings.estimate_as_of` 翻成年龄。但写入端只在**数值变化**
时才推这个时间戳（Issue #73/#103）：

    estimate_as_of = CASE WHEN {estimate_moved} THEN NOW() ELSE earnings.estimate_as_of END

所以远季度的预期几周不被修改时，面板会说「采集于 2026/10/26（34 天前），已 34 天
未更新，每周同步近期失败」——而这条数 **11-08 刚刚被重新读过**，同步一直成功。
真正的采集时间是 `earnings_estimate_snapshots.max(captured_at)`：每次成功的
Longbridge 日历同步都会为窗口内的行追加一行快照。

这里钉住：

* 读边界用**一条** `GROUP BY` 查询给整页附上 `estimate_collected_at`
  （不是逐行 lateral；无标的过滤时一页约 4k 行）；
* 老行（快照表 2026-08-02 才有数据）没有快照 → `None`，读侧回落
  `estimate_as_of`，行为与今天一致，不制造新的空白；
* 详情面板 / 自选两张表 / 「本周财报」摘要都走同一个 `estimateStamp()`，
  21 天的采集日不会被印成 34 天；采集确实停在 8 天以前（同步真失败）时告警
  照实保留——`#153` 的阈值不动，只是终于量在「采集」上；
* iCal DESCRIPTION 里带预期的事件标出同一个采集日期（`#158` 实现范围 4）。

行为断言跑 node 里**已服务**的 `useFormatters()`（`frontend_contract.function_source`
抽出），不是在 Python 里重写一遍规则。
"""
from __future__ import annotations

import json
import shutil
import subprocess
import sys
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from typing import Any
from unittest import TestCase, skipUnless

TESTS_DIR = Path(__file__).resolve().parent
if str(TESTS_DIR) not in sys.path:
    sys.path.insert(0, str(TESTS_DIR))

import frontend_contract as fc  # noqa: E402  (needs the path above)

ROOT = fc.ROOT
sys.path.insert(0, str(ROOT))

from app import db, earnings as earnings_module  # noqa: E402
from app.ical import generate_ical  # noqa: E402
from app.schemas import EarningItem  # noqa: E402

CST = timezone(timedelta(hours=8))

#: 生产行（issue 正文的 ADBE 2026-12-09）：值 10-26 之后没动，11-08 又被采集。
AS_OF = datetime(2026, 10, 26, 9, 0, tzinfo=CST)
COLLECTED = datetime(2026, 11, 8, 20, 58, tzinfo=CST)
#: 同步正常的行：值也是 10-26 之后没动，但上周刚被读过。
FRESH = datetime(2026, 11, 27, 9, 0, tzinfo=CST)
#: 读者打开面板的那天。
NOW = "2026-11-29T09:00:00+08:00"


# ── the read boundary: one grouped query for the whole page ────────────────

def _earning_row(earning_id: int, symbol: str, quarter: int = 4) -> dict:
    return {
        "id": earning_id, "symbol": symbol, "market": "US",
        "company_name": symbol, "company_name_en": symbol,
        "report_date": date(2026, 12, 9), "report_type": "Q",
        "fiscal_year": 2026, "fiscal_quarter": quarter,
        "eps_estimate": 5.0, "revenue_estimate": 1_000.0,
        "eps_actual": None, "revenue_actual": None,
        "is_predicted": False, "date_status": "scheduled",
        "date_source": "longbridge", "estimate_source": "longbridge",
        "estimate_as_of": AS_OF, "estimate_currency": "USD",
        "estimate_basis": "consensus", "actual_source": None,
        "actual_as_of": None, "actual_currency": None, "actual_basis": None,
        "updated_at": AS_OF, "read_today": date(2026, 11, 29),
    }


class _ReadCursor:
    """Serves the earnings page first, then the snapshot aggregate."""

    def __init__(self, earning_rows, snapshot_rows):
        self.earning_rows = list(earning_rows)
        self.snapshot_rows = list(snapshot_rows)
        self.statements: list[tuple[str, object]] = []

    def execute(self, sql, params=None):
        self.statements.append((" ".join(str(sql).split()), params))

    def fetchall(self):
        if "FROM earnings_estimate_snapshots" in self.statements[-1][0]:
            return list(self.snapshot_rows)
        return list(self.earning_rows)

    def fetchone(self):  # pragma: no cover - the read path only uses fetchall
        return None


class _ReadConn:
    def __init__(self, cursor):
        self._cursor = cursor

    def __enter__(self):
        return self._cursor

    def __exit__(self, *args):
        return False

    def cursor(self, *args, **kwargs):
        return self._cursor


def _fetch(cursor, **kwargs):
    with _patch_db(cursor):
        return earnings_module.fetch_earnings_from_db(**kwargs)


class _patch_db:
    def __init__(self, cursor):
        self.cursor = cursor

    def __enter__(self):
        from unittest.mock import patch as _patch

        self._patch = _patch.object(db, "db_cursor", lambda: _ReadConn(self.cursor))
        self._patch.start()
        return self.cursor

    def __exit__(self, *args):
        self._patch.stop()
        return False


def _snapshot_queries(cursor: _ReadCursor) -> list[tuple[str, object]]:
    return [s for s in cursor.statements if "earnings_estimate_snapshots" in s[0]]


class ReadBoundaryTests(TestCase):
    def test_each_row_carries_its_newest_snapshot(self):
        """ADBE：值 10-26 没动，11-08 采过 → 采集时间必须是 11-08。"""
        cursor = _ReadCursor(
            [_earning_row(11, "ADBE"), _earning_row(7, "DPZ", quarter=3)],
            [{"earning_id": 11, "collected_at": COLLECTED}],
        )
        served = _fetch(cursor, symbols=["ADBE", "DPZ"],
                        start=date(2026, 12, 1), end=date(2026, 12, 31))

        by_symbol = {row["symbol"]: row for row in served}
        self.assertEqual(by_symbol["ADBE"]["estimate_collected_at"], COLLECTED)
        # 没有快照的老行留空，读侧回落到 estimate_as_of（不制造新的空白）。
        self.assertIsNone(by_symbol["DPZ"]["estimate_collected_at"])
        self.assertEqual(by_symbol["DPZ"]["estimate_as_of"], AS_OF)

    def test_the_page_costs_one_aggregate_not_one_lookup_per_row(self):
        """一页 4k 行也不该是 4k 次往返：一条 GROUP BY 服务整批。"""
        rows = [_earning_row(i, f"SYM{i}") for i in range(1, 31)]
        cursor = _ReadCursor(rows, [])
        _fetch(cursor, start=date(2026, 12, 1), end=date(2026, 12, 31))

        queries = _snapshot_queries(cursor)
        self.assertEqual(len(queries), 1, queries)
        sql, params = queries[0]
        self.assertIn("GROUP BY earning_id", sql)
        self.assertIn("MAX(captured_at)", sql)
        self.assertNotIn("LATERAL", sql.upper())
        self.assertEqual(sorted(params[0]), list(range(1, 31)))

    def test_an_empty_page_does_not_touch_the_snapshot_table(self):
        cursor = _ReadCursor([], [])
        self.assertEqual(_fetch(cursor, start=date(2026, 12, 1),
                                end=date(2026, 12, 31)), [])
        self.assertEqual(_snapshot_queries(cursor), [])

    def test_the_contract_exposes_the_field(self):
        """`response_model` 会静默丢掉未声明字段（Issue #73 的老坑）。"""
        self.assertIn("estimate_collected_at", EarningItem.model_fields)
        item = EarningItem.model_validate({
            "id": 11, "symbol": "ADBE", "market": "US",
            "report_date": date(2026, 12, 9),
            "estimate_as_of": AS_OF, "estimate_collected_at": COLLECTED,
        })
        self.assertEqual(item.estimate_collected_at, COLLECTED)


# ── the served formatter ──────────────────────────────────────────────────

PROBE = r"""
__FACTORY__
const fmt = useFormatters();
const now = new Date(__NOW__);
const issue = {eps_estimate: 5.0, revenue_estimate: 1000.0,
               estimate_as_of: __AS_OF__, estimate_collected_at: __COLLECTED__};
const fresh = {eps_estimate: 5.0, revenue_estimate: 1000.0,
               estimate_as_of: __AS_OF__, estimate_collected_at: __FRESH__};
const oldRow = {eps_estimate: 5.0, revenue_estimate: 1000.0,
                estimate_as_of: __AS_OF__, estimate_collected_at: null};
const unstamped = {eps_estimate: 5.0, estimate_as_of: null, estimate_collected_at: null};
const noEstimate = {eps_estimate: null, revenue_estimate: null,
                    estimate_as_of: __AS_OF__, estimate_collected_at: __COLLECTED__};
const out = {
  stamp: fmt.estimateStamp(issue),
  age: fmt.estimateAgeDays(fmt.estimateStamp(issue), now),
  note: fmt.estimateFreshnessNote(fmt.estimateStamp(issue), now),
  stale: fmt.estimateIsStale(fmt.estimateStamp(issue), now),
  tableNote: fmt.estimateSnapshotNote([issue], now),
  tableStale: fmt.estimateSnapshotIsStale([issue], now),
  freshAge: fmt.estimateAgeDays(fmt.estimateStamp(fresh), now),
  freshNote: fmt.estimateFreshnessNote(fmt.estimateStamp(fresh), now),
  freshStale: fmt.estimateIsStale(fmt.estimateStamp(fresh), now),
  freshTableNote: fmt.estimateSnapshotNote([fresh], now),
  freshTableStale: fmt.estimateSnapshotIsStale([fresh], now),
  oldNote: fmt.estimateFreshnessNote(fmt.estimateStamp(oldRow), now),
  oldStale: fmt.estimateIsStale(fmt.estimateStamp(oldRow), now),
  oldTableNote: fmt.estimateSnapshotNote([oldRow], now),
  unstampedNote: fmt.estimateFreshnessNote(fmt.estimateStamp(unstamped), now),
  noEstimateNote: fmt.estimateSnapshotNote([noEstimate], now),
  nullRow: fmt.estimateStamp(null),
};
console.log(JSON.stringify(out));
"""


def _run_probe() -> dict[str, Any]:
    source = fc.function_source(fc.read_app_js(), "useFormatters")
    probe = (PROBE
             .replace("__FACTORY__", source)
             .replace("__NOW__", json.dumps(NOW))
             .replace("__AS_OF__", json.dumps(AS_OF.isoformat()))
             .replace("__COLLECTED__", json.dumps(COLLECTED.isoformat()))
             .replace("__FRESH__", json.dumps(FRESH.isoformat())))
    completed = subprocess.run(["node", "-e", probe], capture_output=True, text=True, timeout=30)
    assert completed.returncode == 0, completed.stderr
    return json.loads(completed.stdout.strip().splitlines()[-1])


@skipUnless(shutil.which("node"), "node is required for the JS behaviour check")
class EstimateStampTests(TestCase):
    @classmethod
    def setUpClass(cls):
        cls.out = _run_probe()

    def test_the_stamp_prefers_the_snapshot_and_keeps_the_old_fallback(self):
        self.assertTrue(self.out["stamp"].startswith("2026-11-08"))
        # 老行没有 estimate_collected_at：回落 estimate_as_of，不是空白。
        self.assertTrue(self.out["oldNote"].startswith("预期值采集于 2026/10/26"))

    def test_the_panel_no_longer_blames_the_sync_for_a_quiet_provider(self):
        """同步上周刚成功、只是提供方没改数：2 天前，不能出现「每周同步近期失败」。"""
        self.assertEqual(self.out["freshAge"], 2)
        self.assertEqual(self.out["freshNote"], "预期值采集于 2026/11/27（2 天前）")
        self.assertFalse(self.out["freshStale"])
        self.assertNotIn("同步", self.out["freshNote"])

    def test_the_named_production_row_prints_21_not_34_days(self):
        """ADBE：issue 点名的 34 → 21 天；同步确实连败三周，告警照实保留。"""
        self.assertEqual(self.out["age"], 21)
        self.assertTrue(self.out["note"].startswith("预期值采集于 2026/11/8（21 天前）"))
        self.assertNotIn("34 天", self.out["note"])

    def test_a_row_without_any_snapshot_keeps_todays_behaviour(self):
        """老行（快照表 2026-08-02 之前）仍报 34 天并保留告警。"""
        self.assertEqual(
            self.out["oldNote"],
            "预期值采集于 2026/10/26（34 天前）"
            "，已 34 天未更新，每周同步近期失败，这个数可能不是最新的",
        )
        self.assertTrue(self.out["oldStale"])

    def test_no_stamp_still_means_no_text(self):
        self.assertEqual(self.out["unstampedNote"], "")
        self.assertIsNone(self.out["nullRow"])

    def test_the_table_notes_read_the_same_stamp(self):
        """自选两张表与「本周财报」摘要：同步正常时 2 天、无告警；老行仍是 34 天。"""
        self.assertEqual(
            self.out["freshTableNote"], "一致预期为 2026/11/27 的快照（2 天前）")
        self.assertFalse(self.out["freshTableStale"])
        self.assertEqual(
            self.out["tableNote"],
            "一致预期为 2026/11/8 的快照（21 天前）：每周同步近期失败，这些数可能不是最新的",
        )
        self.assertTrue(self.out["tableStale"])
        self.assertEqual(
            self.out["oldTableNote"],
            "一致预期为 2026/10/26 的快照（34 天前）：每周同步近期失败，这些数可能不是最新的",
        )
        # 没有预期的行不参与统计（#157 的规则），即便它有采集时间。
        self.assertEqual(self.out["noEstimateNote"], "")


class WiringTests(TestCase):
    """静态断言：三处表面读的是同一个 `estimateStamp()`。"""

    @classmethod
    def setUpClass(cls):
        cls.html = fc.read_index()
        cls.js = fc.read_app_js()

    def test_the_panel_ages_the_collection_stamp(self):
        self.assertIn("estimateFreshnessNote(estimateStamp(selectedEarning))", self.html)
        self.assertNotIn("estimateFreshnessNote(selectedEarning.estimate_as_of)", self.html)

    def test_the_table_notes_age_the_same_field(self):
        source = fc.function_source(self.js, "useFormatters")
        block = source[source.index("function estimateSnapshotStamps"):]
        block = block[:block.index("function estimateSnapshotNote")]
        self.assertIn("estimateStamp(e)", block)
        self.assertNotIn("e.estimate_as_of", block)

    def test_the_helper_is_exposed_to_the_template(self):
        self.assertIn("estimateStamp", fc.exposed_setup_keys(self.js))

    def test_the_read_path_selects_one_grouped_query(self):
        source = (ROOT / "app" / "earnings.py").read_text(encoding="utf-8")
        self.assertIn("MAX(captured_at) AS collected_at", source)
        self.assertIn("GROUP BY earning_id", source)
        self.assertNotIn("LATERAL", source.upper())


# ── the subscription feed ─────────────────────────────────────────────────

def _ical_row(**overrides) -> dict:
    row = {
        "symbol": "ADBE", "market": "US",
        "company_name": "奥多比", "company_name_en": "Adobe",
        "report_date": date(2026, 12, 9), "before_after": "after",
        "fiscal_year": 2026, "fiscal_quarter": 4,
        "date_status": "scheduled", "is_predicted": False,
        "date_source": "longbridge",
        "eps_estimate": 5.0, "estimate_currency": "USD",
        "estimate_as_of": AS_OF, "estimate_collected_at": COLLECTED,
        "revenue_estimate": 1_000.0, "revenue_estimate_currency": "USD",
    }
    row.update(overrides)
    return row


def _description(ics: str) -> str:
    unfolded = ics.replace("\r\n ", "")
    raw = next(line for line in unfolded.split("\r\n") if line.startswith("DESCRIPTION:"))
    return raw[len("DESCRIPTION:"):].replace("\\n", "\n").replace("\\;", ";").replace("\\,", ",")


class SubscriptionFeedTests(TestCase):
    def test_the_estimate_line_names_the_real_collection_day(self):
        body = _description(generate_ical([_ical_row()], title_lang="zh"))
        self.assertIn("预期采集日期：2026/11/8", body)
        self.assertNotIn("2026/10/26", body)

    def test_the_english_body_uses_the_english_label(self):
        body = _description(generate_ical([_ical_row()], title_lang="en"))
        self.assertIn("Estimate collected: 2026/11/8", body)

    def test_the_line_sits_with_the_figures_not_with_the_comparison(self):
        body = _description(generate_ical([_ical_row()], title_lang="zh"))
        self.assertLess(body.index("EPS 预期："), body.index("预期采集日期："))

    def test_a_row_without_snapshots_falls_back_to_the_revision_stamp(self):
        body = _description(generate_ical(
            [_ical_row(estimate_collected_at=None)], title_lang="zh"))
        self.assertIn("预期采集日期：2026/10/26", body)

    def test_no_stamp_means_no_line(self):
        body = _description(generate_ical(
            [_ical_row(estimate_as_of=None, estimate_collected_at=None)], title_lang="zh"))
        self.assertNotIn("预期采集日期", body)

    def test_an_event_without_an_estimate_gets_no_line(self):
        body = _description(generate_ical(
            [_ical_row(eps_estimate=None, revenue_estimate=None,
                       eps_estimate_currency=None)],
            title_lang="zh"))
        self.assertNotIn("预期采集日期", body)
