"""H：时区不变量的守卫 —— 在多个 TZ 下跑同一批断言。"""
import json
import os
import shutil
import subprocess
import sys
from pathlib import Path
from unittest import TestCase, skipUnless

TESTS_DIR = Path(__file__).resolve().parent
if str(TESTS_DIR) not in sys.path:
    sys.path.insert(0, str(TESTS_DIR))

import frontend_contract as fc  # noqa: E402  (needs the path above)

ROOT = fc.ROOT

#: Zones a reader can plausibly be in. The bug this guards against was invisible in
#: Asia/Shanghai (the developer's own zone) and appeared the first time CI ran the
#: suite on a UTC runner.
ZONES = ("UTC", "Asia/Shanghai", "America/New_York", "Europe/London", "Pacific/Kiritimati")

NOW = "2026-11-24T08:40:00+08:00"
CASES = {
    "exactly_threshold": "2026-11-16T00:00:00+08:00",
    "just_inside": "2026-11-17T00:00:00+08:00",
    "issue_row": "2026-11-08T21:01:00+08:00",
    "midnight_cst": "2026-11-20T00:30:00+08:00",
    "late_cst": "2026-11-19T23:30:00+08:00",
}

PROBE = r"""
{factory}
const fmt = useFormatters();
const now = new Date({now});
const out = {{}};
for (const [key, value] of Object.entries({cases})) {{
  out[key] = {{
    age: fmt.estimateAgeDays(value, now),
    note: fmt.estimateFreshnessNote(value, now),
    stale: fmt.estimateIsStale(value, now),
    ymd: fmt.estimateYmd(new Date(value)),
  }};
}}
console.log(JSON.stringify(out));
"""


def _run(zone: str) -> dict:
    source = fc.function_source(fc.read_app_js(), "useFormatters")
    probe = PROBE.format(factory=source, now=json.dumps(NOW), cases=json.dumps(CASES))
    completed = subprocess.run(["node", "-e", probe], capture_output=True, text=True,
                               timeout=30, env={**os.environ, "TZ": zone})
    assert completed.returncode == 0, completed.stderr
    return json.loads(completed.stdout.strip().splitlines()[-1])


@skipUnless(shutil.which("node"), "node is required for the JS behaviour check")
class TheEstimateAgeIsZoneIndependent(TestCase):
    """The provider stamps carry `+08:00` and the feed declares
    `X-WR-TIMEZONE:Asia/Shanghai`, so the age and the printed date must not move when
    the reader's browser is in another zone.

    CI caught this the first time it ran: on the UTC runner `2026-11-16T00:00+08:00`
    resolved to Nov 15 locally, so the age came out one day high, a row exactly on the
    8-day threshold was reported stale, and the note printed a date that contradicted
    the age printed beside it. Every assertion below fails on the pre-fix code in at
    least one zone.
    """

    @classmethod
    def setUpClass(cls):
        cls.by_zone = {zone: _run(zone) for zone in ZONES}

    def test_every_zone_agrees(self):
        reference = self.by_zone["Asia/Shanghai"]
        for zone in ZONES:
            with self.subTest(zone=zone):
                self.assertEqual(self.by_zone[zone], reference)

    def test_the_boundary_sits_where_the_threshold_says(self):
        for zone in ZONES:
            with self.subTest(zone=zone):
                out = self.by_zone[zone]
                self.assertEqual(out["exactly_threshold"]["age"], 8)
                self.assertTrue(out["exactly_threshold"]["stale"])
                self.assertEqual(out["just_inside"]["age"], 7)
                self.assertFalse(out["just_inside"]["stale"])

    def test_the_printed_date_matches_the_age(self):
        """A date and an age that disagree were counted on two calendars."""
        for zone in ZONES:
            with self.subTest(zone=zone):
                out = self.by_zone[zone]
                self.assertEqual(out["just_inside"]["ymd"], "2026/11/17")
                self.assertIn("2026/11/17（7 天前）", out["just_inside"]["note"])
                self.assertEqual(out["exactly_threshold"]["ymd"], "2026/11/16")

    def test_a_stamp_just_after_midnight_cst_stays_on_that_day(self):
        """`00:30+08:00` is the previous day in UTC — the exact case that broke."""
        for zone in ZONES:
            with self.subTest(zone=zone):
                out = self.by_zone[zone]
                self.assertEqual(out["midnight_cst"]["ymd"], "2026/11/20")
                self.assertEqual(out["late_cst"]["ymd"], "2026/11/19")

    def test_the_ymd_helper_is_exported(self):
        """The template can only call exported helpers."""
        source = fc.read_app_js()
        self.assertIn("estimateYmd", source)


class TheFormatterSource(TestCase):
    def test_the_zone_offset_is_declared_once(self):
        source = fc.read_app_js()
        self.assertIn("const ESTIMATE_ZONE_OFFSET_MS = 8 * 3600 * 1000;", source)
        # The age and the date must share one calendar constant; a second literal is
        # how the two drift apart again.
        self.assertEqual(source.count("8 * 3600 * 1000"), 1)

    def test_no_local_date_parts_remain_in_the_freshness_helpers(self):
        source = fc.read_app_js()
        start = source.index("function estimateAgeDays")
        end = source.index("function hasLongbridgeConsensus")
        block = source[start:end]
        for forbidden in ("getFullYear()", "getMonth()", "getDate()"):
            self.assertNotIn(forbidden, block, forbidden)
