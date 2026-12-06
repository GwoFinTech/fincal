"""Issue #166: an empty 「本周财报」 digest must still name the next event.

The digest answers 「这周谁要发」; when nobody does, it used to stop at
「本周无财报」 and leave the page without an exit — the next date was only
visible on the watchlist tab. The calendar already holds the following weeks
(the default view loads the displayed month ±1), so the fix is a second view
of the same batch: the earliest loaded row *after* the seven-day horizon.

Constraints this file defends:

* the next row comes from the same batch and the same scope as the digest —
  no request of its own, and never a date the calendar did not load;
* it is only offered when the week is actually empty: a digest with events
  keeps the behaviour it had;
* an uncovered window still says 「不在当前视图」, not 「本周无」;
* predicted dates count (the grid marks those rows 「预测」), and the row is
  marked here too instead of passing a guess off as a confirmation;
* the expanded row opens the existing detail panel.

The picker runs under node against the served `weekAheadNextUp()`, so these
cases exercise the shipped function instead of a copy of its rules.
"""

import json
import os
import re
import shutil
import subprocess
import sys
from pathlib import Path
from unittest import TestCase, skipUnless

TESTS_DIR = Path(__file__).resolve().parent
if str(TESTS_DIR) not in sys.path:
    sys.path.insert(0, str(TESTS_DIR))

import frontend_contract as fc  # noqa: E402  (needs the path above)

TODAY = "2026-12-05"           # a Saturday
HORIZON_END = "2026-12-11"

ROWS = [
    # The evidence in the issue: this week is empty for an 18-symbol account.
    {"id": 1, "symbol": "ORCL", "market": "US", "company_name": "甲骨文",
     "report_date": "2026-12-14", "before_after": "after", "is_predicted": False},
    {"id": 2, "symbol": "MU", "market": "US", "company_name": "美光科技",
     "report_date": "2026-12-17", "before_after": "after", "is_predicted": False},
    # Inside the week: not 「下一场」, and a date equal to the horizon end is
    # still part of the week, not after it.
    {"id": 3, "symbol": "EARLY", "market": "US", "company_name": "Early Bird",
     "report_date": "2026-12-11", "before_after": "before", "is_predicted": False},
    # Already past: never a candidate.
    {"id": 4, "symbol": "PAST", "market": "US", "company_name": "Yesterday",
     "report_date": "2026-12-04", "before_after": "after", "is_predicted": False},
]

PROBE = r"""
const fs = require('fs');
const js = fs.readFileSync(process.env.APP_JS, 'utf8');
const pick = (re) => { const m = js.match(re); if (!m) { throw new Error('missing: ' + re); } return m[0]; };
const source = [
  pick(/^ *const WEEKDAY_LABELS = \[[^\]]*\];$/m),
  pick(/^ *const BEFORE_AFTER_RANK = \{[^}]*\};$/m),
  pick(/^ *function monthDayLabel\([\s\S]*?\n  \}$/m),
  pick(/^ *function monthDayWeekday\([\s\S]*?\n  \}$/m),
  pick(/^ *function weekAheadNextUp\([\s\S]*?\n  \}$/m),
].join('\n');
const { weekAheadNextUp } = new Function(source + '\nreturn { weekAheadNextUp };')();

const rows = JSON.parse(process.env.ROWS);
const pickFrom = (opts) => weekAheadNextUp(
  opts.rows === undefined ? rows : opts.rows,
  opts.after === undefined ? '2026-12-11' : opts.after,
  opts.isMine === undefined ? null : opts.isMine,
);

// Same date: premarket first, then the code, so the choice is stable.
const sameDay = [
  { id: 10, symbol: 'ZZ', report_date: '2026-12-14', before_after: 'after' },
  { id: 11, symbol: 'AA', report_date: '2026-12-14', before_after: 'after' },
  { id: 12, symbol: 'MM', report_date: '2026-12-14', before_after: 'before' },
];

const out = {
  rows: rows,
  next: pickFrom({}),
  shuffled: pickFrom({ rows: [rows[2], rows[1], rows[3], rows[0]] }),
  sameDay: pickFrom({ rows: sameDay }),
  mine: pickFrom({ isMine: (e) => e.symbol === 'MU' }),
  none: pickFrom({ rows: rows.filter(r => r.report_date <= '2026-12-11') }),
  empty: pickFrom({ rows: [] }),
  nullRows: pickFrom({ rows: null }),
  onHorizon: pickFrom({ rows: [{ id: 20, symbol: 'EDGE', report_date: '2026-12-11' }] }),
  predicted: pickFrom({ rows: [{ id: 21, symbol: 'GUESS', report_date: '2026-12-14', is_predicted: true }] }),
};
console.log(JSON.stringify(out));
"""


def _probe() -> dict:
    completed = subprocess.run(
        ["node", "-e", PROBE],
        capture_output=True, text=True, timeout=120,
        env={**os.environ, "APP_JS": str(fc.APP_JS), "ROWS": json.dumps(ROWS, ensure_ascii=False)},
    )
    assert completed.returncode == 0, completed.stderr
    return json.loads(completed.stdout.strip().splitlines()[-1])


@skipUnless(shutil.which("node"), "node is required for the JS behaviour check")
class NextUpPickerTests(TestCase):
    @classmethod
    def setUpClass(cls):
        cls.out = _probe()

    def test_the_earliest_row_after_the_horizon_wins(self):
        self.assertEqual(self.out["next"]["symbol"], "ORCL")
        self.assertEqual(self.out["next"]["report_date"], "2026-12-14")

    def test_load_order_does_not_change_the_pick(self):
        self.assertEqual(self.out["shuffled"]["symbol"], "ORCL")

    def test_the_horizon_end_belongs_to_the_week_not_to_next(self):
        self.assertEqual(self.out["onHorizon"], None, "12/11 is still 「本周」")

    def test_the_scope_follows_the_digest(self):
        mine = self.out["mine"]
        self.assertEqual(mine["symbol"], "MU")
        self.assertEqual(mine["report_date"], "2026-12-17")

    def test_same_date_reads_premarket_first_then_by_code(self):
        self.assertEqual(self.out["sameDay"]["symbol"], "MM")

    def test_no_later_row_invents_nothing(self):
        self.assertIsNone(self.out["none"])
        self.assertIsNone(self.out["empty"])
        self.assertIsNone(self.out["nullRows"])

    def test_a_predicted_date_is_still_a_candidate_and_stays_marked(self):
        self.assertEqual(self.out["predicted"]["symbol"], "GUESS")
        self.assertTrue(self.out["predicted"]["is_predicted"])


class NextUpWiringPins(TestCase):
    def _js(self) -> str:
        return fc.read_app_js()

    def _computed(self) -> str:
        js = self._js()
        block = js[js.index("const weekAhead = computed(() => {"):]
        return block[:block.index("      });")]

    def _template(self) -> str:
        html = fc.read_index()
        start = html.index('<section class="surface mb-2" aria-label="本周财报">')
        return html[start:html.index("<!-- Calendar grid -->")]

    def test_next_up_reads_the_loaded_batch_without_a_request(self):
        body = self._computed()
        self.assertIn("weekAheadNextUp(earnings.value, horizonEnd", body)
        self.assertIn("mineOnly ? wl.isMine : null", body)
        self.assertNotIn("apiFetch", body)
        self.assertNotIn("fetch(", body)

    def test_next_up_is_only_offered_for_an_empty_covered_week(self):
        body = self._computed()
        self.assertIn("const nextUp = covered && !groups.length", body)
        self.assertIn("nextUpLabel: nextUp ? monthDayLabel(nextUp.report_date) : ''", body)
        self.assertIn("nextUpWhen: nextUp ? monthDayWeekday(nextUp.report_date) : ''", body)

    def test_the_collapsed_state_names_the_next_date(self):
        template = self._template()
        self.assertIn("本周无 · 下一场 {{ weekAhead.nextUpLabel }}", template)
        # Ordering is the honesty bit: an uncovered window must never claim
        # 「本周无」, and a week with events keeps its count.
        self.assertLess(template.index("不在当前视图"), template.index("本周无 · 下一场"))
        self.assertLess(template.index("weekAhead.total"), template.index("本周无 · 下一场"))

    def test_the_expanded_state_opens_the_existing_detail_panel(self):
        template = self._template()
        self.assertIn("下一场：", template)
        self.assertIn('@click="selectWeekEarning(weekAhead.nextUp)"', template)
        self.assertIn("weekAhead.nextUpWhen", template)
        self.assertIn("weekAhead.nextUp.company_name || '—'", template)
        self.assertIn('v-if="weekAhead.nextUp.is_predicted"', template)

    def test_the_fallback_sentence_survives_when_nothing_is_loaded_later(self):
        template = self._template()
        self.assertIn("本周无财报", template, "acceptance 3: no later row → the old sentence")

    def test_the_link_wraps_instead_of_overflowing_a_390px_screen(self):
        html = fc.read_index()
        self.assertRegex(html, r"\.week-next \{[^}]*display: inline;")
        self.assertRegex(html, r"\.week-next \{[^}]*max-width: 100%;")
        self.assertIn(".week-next:focus-visible", html)

    def test_the_bindings_are_exposed_to_the_runtime_template(self):
        exposed = fc.exposed_setup_keys(self._js())
        self.assertIn("weekAhead", exposed)
        self.assertIn("selectWeekEarning", exposed)
        self.assertEqual(fc.dangling_bindings(fc.read_index(), exposed), set())
