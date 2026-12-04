"""Issue #163: a day with four or more reports must show a visible ``+N``.

The cell badge box is a 72px scroller with a 24px row pitch, so three badges
fit and a fourth lands *below* the fold.  The old template asked for
``cell.earnings.slice(0, 4)`` and only rendered ``+N`` at ``length > 4``: the
4th badge was painted at 77–96px inside a 72px box (clipped by the cell's
``overflow: hidden``), and on an 8-report day the ``+N`` line was pushed to
98–113px — always outside the visible area.  A cell with exactly four reports
therefore showed three companies and no hint at all.

``cellBadges(cell)`` reserves the last fitting row for the hint whenever the
list overflows, so 4 → 2 + ``+2`` and 8 → 2 + ``+6`` while 3 → 3 + nothing.

The probe runs the served ``useCalendar()`` under node with the vendored Vue
build, so it exercises the real composable rather than restating its rules.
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

VENDOR_VUE = fc.ROOT / "app" / "static" / "assets" / "vendor" / "vue.global.prod.js"

PROBE = r"""
const fs = require('fs');
const vm = require('vm');

const sandbox = { console };
sandbox.globalThis = sandbox;
sandbox.window = sandbox;
vm.createContext(sandbox);
vm.runInContext(fs.readFileSync(process.env.VUE_PATH, 'utf8'), sandbox);
const { ref, computed } = sandbox.Vue;

/*USE_CALENDAR*/

const cal = useCalendar(ref([]), null, ref(false));
const badge = (n) => ({
  earnings: Array.from({ length: n }, (_, i) => ({
    id: i + 1, report_date: '2026-12-09', symbol: 'SYM' + i, market: 'US',
  })),
});

const shapeCell = (cell) => {
  const out = cal.cellBadges(cell);
  return {
    shown: out.items.length,
    hidden: out.hidden,
    symbols: out.items.map(e => e.symbol),
    // The rendered box is 72px tall and a badge row is 24px, which is exactly
    // how many badges fit before the hint row would be pushed out of view.
    rows_fit: Math.floor(72 / 24),
  };
};
const shape = (n) => shapeCell(badge(n));

console.log(JSON.stringify({
  zero: shape(0),
  one: shape(1),
  three: shape(3),
  four: shape(4),
  eight: shape(8),
  missing: shapeCell(null),
}));
"""


def _run_badge_probe() -> dict:
    source = fc.function_source(fc.read_app_js(), "useCalendar")
    probe = PROBE.replace("/*USE_CALENDAR*/", source)
    completed = subprocess.run(
        ["node", "-e", probe],
        capture_output=True, text=True, timeout=60,
        env={**os.environ, "VUE_PATH": str(VENDOR_VUE)},
    )
    assert completed.returncode == 0, completed.stderr
    return json.loads(completed.stdout.strip().splitlines()[-1])


@skipUnless(shutil.which("node"), "node is required for the JS behaviour check")
class CellBadgesTests(TestCase):
    def test_three_reports_still_fill_every_row(self):
        out = _run_badge_probe()["three"]
        self.assertEqual(out["shown"], 3)
        self.assertEqual(out["hidden"], 0, "an exactly-full day needs no hint")

    def test_four_reports_show_two_plus_a_visible_hint(self):
        out = _run_badge_probe()["four"]
        self.assertEqual(out["shown"], 2, "the last fitting row belongs to the hint")
        self.assertEqual(out["hidden"], 2)
        self.assertEqual(out["symbols"], ["SYM0", "SYM1"])

    def test_eight_reports_count_what_they_hide(self):
        out = _run_badge_probe()["eight"]
        self.assertEqual(out["shown"], 2)
        self.assertEqual(out["hidden"], 6)

    def test_the_hint_row_fits_inside_the_72px_box(self):
        out = _run_badge_probe()
        for name in ("one", "three", "four", "eight"):
            # 2 badges (2 × 24px) + the hint row (1 × 24px) must stay <= 72px.
            self.assertLessEqual(out[name]["shown"] + (1 if out[name]["hidden"] else 0), out[name]["rows_fit"])

    def test_an_empty_or_missing_cell_is_harmless(self):
        out = _run_badge_probe()
        self.assertEqual(out["zero"]["shown"], 0)
        self.assertEqual(out["zero"]["hidden"], 0)
        self.assertEqual(out["missing"]["shown"], 0)
        self.assertEqual(out["missing"]["hidden"], 0)


def test_the_cell_renders_through_cell_badges():
    html = fc.read_index()
    assert 'v-for="e in cellBadges(cell).items"' in html
    assert 'v-if="cellBadges(cell).hidden"' in html
    assert "+{{ cellBadges(cell).hidden }}" in html
    # The old rule is what put the 4th badge and the hint below the fold.
    assert "cell.earnings.slice(0, 4)" not in html
    assert "cell.earnings.length > 4" not in html


def test_the_rows_fit_the_declared_box_height():
    """The constant and the box height must be changed together, not one alone."""
    html = fc.read_index()
    js = fc.read_app_js()
    match = re.search(r'class="cal-scroll space-y-0\.5" style="max-height: (\d+)px;"', html)
    assert match, "the badge scroller must keep a declared height"
    box = int(match.group(1))
    pitch = re.search(r"CAL_CELL_BADGE_ROWS = (\d+); // (\d+)px box / (\d+)px row pitch", js)
    assert pitch, "CAL_CELL_BADGE_ROWS must document the box height and row pitch"
    rows, documented_box, row_pitch = (int(g) for g in pitch.groups())
    assert documented_box == box, "the comment must quote the template's box height"
    assert rows * row_pitch <= box, "more rows than the box can show"
    assert (rows + 1) * row_pitch > box, "the box could show another row than the constant"
