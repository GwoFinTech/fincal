"""Issue #174: in 周视图 the address bar and the panel must follow the week.

`?view=week&month=&date=` (#140) names the *selected day*, but ‹ / › / 今天 only
moved the week anchor (`currentDate`). Inside one month neither `anchorMonth` nor
`selectedDay` changed, so the grid moved and the address bar did not: F5 fell back
to the previous week, 后退 had nothing to step to, and the detail panel kept
printing 「12月11日星期五」 for a day that was no longer on screen — two
contradictory 「current」 dates in one view.

Fixed at the source of the split: in 周视图 the week anchor *is* the selected day,
so every week step parks the selection on the new anchor (clearing the open row,
exactly like tapping a cell does), and the anchor's own window pushes one history
step — registered before the day watcher, whose write is a replace.

The probes run the served ``useCalendar()`` / ``useUrlState()`` under node with the
vendored Vue build, so what is asserted is the shipped code and the shipped
watcher order; the page wiring itself is pinned from the served sources.
"""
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

VENDOR_VUE = fc.ROOT / "app" / "static" / "assets" / "vendor" / "vue.global.prod.js"

HEAD = r"""
const fs = require('fs');
const vm = require('vm');

const sandbox = { console, setTimeout, clearTimeout };
sandbox.globalThis = sandbox;
sandbox.window = sandbox;
vm.createContext(sandbox);
vm.runInContext(fs.readFileSync(process.env.VUE_PATH, 'utf8'), sandbox);
const { ref, computed, watch, nextTick } = sandbox.Vue;
const pad = (n) => String(n).padStart(2, '0');
const localYmd = (d) => d.getFullYear() + '-' + pad(d.getMonth() + 1) + '-' + pad(d.getDate());
const weekStart = (d) => new Date(d.getFullYear(), d.getMonth(), d.getDate() - d.getDay());
const keysOf = (cal) => cal.calendarCells.value.map(c => localYmd(c.date));
const span = (cal) => {
  const keys = keysOf(cal);
  return [keys[0], keys[keys.length - 1]];
};
const contains = (cal, key) => keysOf(cal).includes(key);
const selectedKey = (cal) => (cal.selectedDay.value ? localYmd(cal.selectedDay.value.date) : null);
const cellFor = (cal, key) => cal.calendarCells.value.find(c => localYmd(c.date) === key) || null;
"""


# ── Probe A: the calendar's own week navigation ──────────────────────────────
CALENDAR_PROBE = HEAD + r"""
/*USE_CALENDAR*/

const earnings = ref([]);
// A deep link sets the view and the anchor straight from the URL (the page's
// order), not through `setViewMode()`.
const fresh = (anchor, view) => {
  const cal = useCalendar(earnings, null, ref(false));
  if (view) cal.viewMode.value = view;
  if (anchor) cal.currentDate.value = anchor;
  return cal;
};

// The reported path: 12/6 → 12/12 with 12-11 selected, then 「›」.
const stepper = fresh(new Date(2026, 11, 11), 'week');
stepper.selectCell(cellFor(stepper, '2026-12-11'));
const before = { span: span(stepper), selected: selectedKey(stepper) };
stepper.selectedEarning.value = { id: 7, symbol: 'NVDA' };
stepper.decision.value = { status: 'available' };
stepper.nextMonth();
const next = {
  span: span(stepper), selected: selectedKey(stepper), anchor: localYmd(stepper.currentDate.value),
  panel_in_grid: contains(stepper, selectedKey(stepper)),
  cleared_row: stepper.selectedEarning.value === null && stepper.decision.value === null,
};
stepper.prevMonth();
const back = { span: span(stepper), selected: selectedKey(stepper) };

// 「‹」 mirrors it, and crossing a month boundary keeps the weekday slot.
const backer = fresh(new Date(2026, 11, 1), 'week');       // 2026-11-29 … 12-05
backer.selectCell(cellFor(backer, '2026-12-01'));
backer.prevMonth();
const prev = { span: span(backer), selected: selectedKey(backer), anchor: localYmd(backer.currentDate.value) };

// 「今天」 from a week months away: grid and selection both come home.
const todayKey = localYmd(new Date());
const straggler = fresh(new Date(2026, 10, 11), 'week');
straggler.selectCell(cellFor(straggler, '2026-11-11'));
straggler.goToday();
const today = {
  selected: selectedKey(straggler), anchor: localYmd(straggler.currentDate.value),
  today: todayKey,
  // `span()` is the first and last cell only, so `span(...).includes(todayKey)`
  // held for exactly two weekdays: it passed on the Sunday this probe was written
  // (#174, 2026-12-13) and went red on Monday 2026-12-14 with grid and address
  // bar both correct (selected/anchor/panel_in_grid all passed). The property is
  // "the rendered week contains today", so ask the cells, and carry them so a
  // failure prints the week instead of a bare False.
  cells: keysOf(straggler), contains_today: contains(straggler, todayKey),
  panel_in_grid: contains(straggler, selectedKey(straggler)),
};

// Already looking at this week: 「今天」 must not move the reader off the day
// they opened (the risk the issue names).
const same = fresh(weekStart(new Date()), 'week');
same.selectCell(cellFor(same, localYmd(weekStart(new Date()))));
const sameBefore = selectedKey(same);
same.goToday();
const sameWeek = { before: sameBefore, after: selectedKey(same), anchor: localYmd(same.currentDate.value) };

// No selection at all: the new anchor becomes the selection instead of leaving
// the panel on a day that is no longer rendered.
const bare = fresh(new Date(2026, 10, 10), 'week');
bare.nextMonth();
const noSelection = { selected: selectedKey(bare), anchor: localYmd(bare.currentDate.value), panel_in_grid: contains(bare, selectedKey(bare)) };

// 月视图: 翻月 keeps the selected day and only moves the anchor to 当月 1 日.
const monthView = fresh(new Date(2026, 10, 1), 'month');
monthView.selectCell(cellFor(monthView, '2026-11-24'));
monthView.nextMonth();
const month = { anchor: localYmd(monthView.currentDate.value), selected: selectedKey(monthView) };
monthView.goToday();
const monthToday = { selected: selectedKey(monthView) };

// Keyboard week steps (PageUp/PageDown and arrows past the rendered row) are the
// same kind of navigation, so the panel must not stay behind there either.
const keys = fresh(new Date(2026, 10, 10), 'week');
keys.selectCell(cellFor(keys, '2026-11-10'));
keys.handleGridKey('PageDown');
const pageDown = {
  anchor: localYmd(keys.currentDate.value), selected: selectedKey(keys),
  panel_in_grid: contains(keys, selectedKey(keys)),
};
const arrow = fresh(new Date(2026, 10, 10), 'week');
arrow.selectCell(cellFor(arrow, '2026-11-10'));
arrow.handleGridKey('ArrowDown');   // 11-10 → one row down = 11-17 (still in week)
arrow.handleGridKey('ArrowDown');   // past the last row → next week
const arrowDown = {
  span: span(arrow), selected: selectedKey(arrow), panel_in_grid: contains(arrow, selectedKey(arrow)),
};
// …and 月视图 keyboard navigation is untouched.
const monthKeys = fresh(new Date(2026, 10, 1), 'month');
monthKeys.selectCell(cellFor(monthKeys, '2026-11-10'));
monthKeys.handleGridKey('PageDown');
const monthPageDown = { selected: selectedKey(monthKeys), anchor: localYmd(monthKeys.currentDate.value) };

console.log(JSON.stringify({
  before, next, back, prev, today, same_week: sameWeek, no_selection: noSelection,
  month, month_today: monthToday, page_down: pageDown, arrow_down: arrowDown, month_page_down: monthPageDown,
}));
"""


# ── Probe B: the address bar for the same clicks ─────────────────────────────
URL_PROBE = HEAD + r"""
/*USE_CALENDAR*/

/*USE_URL_STATE*/

const earnings = ref([]);

// A window whose address bar reflects every write, with a real back stack — the
// property that makes a repeated push a no-op and a back step restorable.
function makePage(initial) {
  const stack = [initial];
  const calls = [];
  const host = {
    history: {
      pushState: (s, t, url) => { calls.push(['push', url]); stack.push(url); host.location.search = url; },
      replaceState: (s, t, url) => { calls.push(['replace', url]); stack[stack.length - 1] = url; host.location.search = url; },
    },
    location: { pathname: '/cal', search: initial },
  };
  const url = useUrlState(host);
  const cal = useCalendar(earnings, null, ref(false));
  // First paint: the link names the view, the month and the day (page order).
  const state = url.parseUrlState(initial);
  if (state.view) cal.viewMode.value = state.view;
  const month0 = url.monthDate(state.month);
  if (month0) cal.currentDate.value = month0;
  const day0 = url.dayDate(state.date);
  if (day0) cal.currentDate.value = day0;
  const applyDay = (key) => {
    const cell = cal.calendarCells.value.find(c => localYmd(c.date) === key);
    if (cell) cal.selectedDay.value = cell;
    return Boolean(cell);
  };
  if (state.date) applyDay(state.date);

  const page = { cal, url, host, stack, calls, restoring: false };
  const currentUrlState = () => ({
    tab: 'calendar',
    view: cal.viewMode.value,
    month: url.monthKey(cal.currentDate.value),
    date: cal.selectedDay.value ? localYmd(cal.selectedDay.value.date) : '',
  });
  const anchorMonth = computed(() => url.monthKey(cal.currentDate.value));
  // The served definition, character for character (see the wiring tests below):
  // watch(weekWindowKey) must come *before* the selected-day watcher, because the
  // day write is a replace — it would otherwise overwrite the push and swallow
  // the history step.
  const weekWindowKey = computed(() => {
    if (cal.viewMode.value !== 'week') return '';
    const d = cal.currentDate.value;
    return localYmd(new Date(d.getFullYear(), d.getMonth(), d.getDate() - d.getDay()));
  });
  const push = () => { if (!page.restoring) url.pushUrl(currentUrlState()); };
  watch(anchorMonth, push);
  watch(() => cal.viewMode.value, push);
  watch(weekWindowKey, push);
  watch(() => (cal.selectedDay.value ? localYmd(cal.selectedDay.value.date) : ''),
    () => { if (!page.restoring) url.replaceUrl(currentUrlState()); });
  page.search = () => host.location.search;
  page.query = () => {
    const params = new URLSearchParams(page.search().replace(/^\?/, ''));
    return { month: params.get('month'), date: params.get('date'), view: params.get('view') };
  };
  page.pushes = () => calls.filter(c => c[0] === 'push').length;
  return page;
}

// 后退: read the previous entry and re-apply it the way `applyHistoryState()`
// does (view, anchor, then the day once the cells exist), without writing back.
async function back(page) {
  const previous = page.stack[page.stack.length - 2];
  page.restoring = true;
  page.host.location.search = previous;
  const state = page.url.parseUrlState(previous);
  page.cal.viewMode.value = state.view || 'month';
  const month = page.url.monthDate(state.month);
  const day = page.url.dayDate(state.date);
  if (month) page.cal.currentDate.value = month;
  if (day) page.cal.currentDate.value = day;
  page.cal.selectedDay.value = null;
  await nextTick();
  const cell = day ? page.cal.calendarCells.value.find(c => localYmd(c.date) === localYmd(day)) : null;
  if (cell) page.cal.selectedDay.value = cell;
  await nextTick();
  page.stack.pop();
  page.restoring = false;
}

(async () => {
  const out = {};

  // The reported sequence, verbatim: 12/6 → 12/12 with 12-11 selected, 「›」.
  const initial = '?tab=calendar&view=week&month=2026-12&date=2026-12-11';
  const page = makePage(initial);
  out.initial = page.search();
  const gridBefore = span(page.cal);
  page.cal.nextMonth();
  await nextTick();
  const afterNext = {
    search: page.search(), query: page.query(), selected: selectedKey(page.cal),
    span: span(page.cal), keys: keysOf(page.cal), pushes: page.pushes(), calls: page.calls.slice(),
    stack: page.stack.slice(),
    panel_in_grid: contains(page.cal, selectedKey(page.cal)),
  };
  await back(page);
  out.next_then_back = {
    next: afterNext, grid_before: gridBefore,
    after_back: { search: page.search(), span: span(page.cal), selected: selectedKey(page.cal) },
  };

  // 「‹」 writes the previous week, and one click is one history step.
  const backPage = makePage('?tab=calendar&view=week&month=2026-12&date=2026-12-11');
  backPage.cal.prevMonth();
  await nextTick();
  out.prev = {
    search: backPage.search(), query: backPage.query(), span: span(backPage.cal),
    selected: selectedKey(backPage.cal), pushes: backPage.pushes(),
  };

  // 同一月份内换周：month key 不变，date 必须变（#174 的原始症状）。
  const sameMonth = makePage('?tab=calendar&view=week&month=2026-12&date=2026-12-11');
  sameMonth.cal.nextMonth();
  await nextTick();
  out.same_month = { query: sameMonth.query(), search: sameMonth.search(), pushes: sameMonth.pushes() };

  // 跨月换周：month 与 date 一起变，仍只留一步历史。
  const cross = makePage('?tab=calendar&view=week&month=2026-11&date=2026-11-24');
  cross.cal.nextMonth();
  await nextTick();
  out.cross_month = {
    query: cross.query(), span: span(cross.cal), pushes: cross.pushes(),
    history_length: cross.stack.length,
  };

  // 「今天」: grid and address bar come home.
  const todayKey = localYmd(new Date());
  const straggler = makePage('?tab=calendar&view=week&date=2026-11-11');
  straggler.cal.goToday();
  await nextTick();
  out.today = {
    query: straggler.query(), selected: selectedKey(straggler.cal), today: todayKey,
    // Same correction as probe A: `span()` is only the first/last cell, so this
    // held for Sunday and Saturday alone. The week has to contain today.
    cells: keysOf(straggler.cal), contains_today: contains(straggler.cal, todayKey),
    pushes: straggler.pushes(),
  };

  // 已经在这一周：不跳走、也不写一次多余的历史步。
  const weekStartKey = localYmd(weekStart(new Date()));
  const same = makePage('?tab=calendar&view=week&date=' + weekStartKey);
  same.cal.selectCell(same.cal.calendarCells.value.find(c => localYmd(c.date) === weekStartKey));
  await nextTick();
  const sameCallsBefore = same.calls.length;
  same.cal.goToday();
  await nextTick();
  out.same_week = {
    selected: selectedKey(same.cal), week_start: weekStartKey,
    writes: same.calls.slice(sameCallsBefore),
  };

  // 月视图: 翻月仍然只换 month，选中日不动（行为与今天逐字一致）。
  const monthPage = makePage('?tab=calendar&month=2026-11&date=2026-11-24');
  monthPage.cal.nextMonth();
  await nextTick();
  out.month = {
    query: monthPage.query(), selected: selectedKey(monthPage.cal),
    anchor: localYmd(monthPage.cal.currentDate.value), pushes: monthPage.pushes(),
  };

  console.log(JSON.stringify(out));
})().catch(err => { console.error(err && err.stack || err); process.exit(1); });
"""


def _run_probe(probe: str, replacements: dict[str, str]) -> dict:
    for token, value in replacements.items():
        probe = probe.replace(token, value)
    completed = subprocess.run(
        ["node", "-e", probe],
        capture_output=True, text=True, timeout=120,
        env={**os.environ, "VUE_PATH": str(VENDOR_VUE)},
    )
    assert completed.returncode == 0, completed.stderr
    return json.loads(completed.stdout.strip().splitlines()[-1])


def _run_calendar_probe() -> dict:
    source = fc.function_source(fc.read_app_js(), "useCalendar")
    return _run_probe(CALENDAR_PROBE, {"/*USE_CALENDAR*/": source})


def _run_url_probe() -> dict:
    js = fc.read_app_js()
    return _run_probe(URL_PROBE, {
        "/*USE_CALENDAR*/": fc.function_source(js, "useCalendar"),
        "/*USE_URL_STATE*/": fc.function_source(js, "useUrlState"),
    })


@skipUnless(shutil.which("node"), "node is required for the JS behaviour check")
class WeekStepSelectionTests(TestCase):
    @classmethod
    def setUpClass(cls):
        cls.out = _run_calendar_probe()

    def test_next_week_takes_the_selection_with_it(self):
        out = self.out
        self.assertEqual(out["before"]["span"], ["2026-12-06", "2026-12-12"])
        self.assertEqual(out["before"]["selected"], "2026-12-11")
        self.assertEqual(out["next"]["span"], ["2026-12-13", "2026-12-19"])
        self.assertEqual(out["next"]["selected"], "2026-12-18",
                         "换周后选中日必须落在新的一周里")
        self.assertEqual(out["next"]["anchor"], "2026-12-18")
        self.assertTrue(out["next"]["panel_in_grid"],
                        "右侧面板的日期不能落在网格之外")

    def test_a_week_step_closes_the_open_row(self):
        """换周与点格子同类：面板不能继续挂着上一周的某只标的。"""
        self.assertTrue(self.out["next"]["cleared_row"])

    def test_previous_week_mirrors_it_across_a_month_boundary(self):
        prev = self.out["prev"]
        self.assertEqual(prev["span"], ["2026-11-22", "2026-11-28"])
        self.assertEqual(prev["selected"], "2026-11-24")
        self.assertEqual(prev["anchor"], "2026-11-24")
        self.assertEqual(self.out["back"], {"span": ["2026-12-06", "2026-12-12"], "selected": "2026-12-11"},
                         "‹ 回到原周，选中日也跟着回")

    def test_today_brings_the_grid_and_the_selection_home(self):
        today = self.out["today"]
        self.assertEqual(today["selected"], today["today"])
        self.assertTrue(today["contains_today"])
        self.assertEqual(len(today["cells"]), 7, "周视图渲染 7 格")
        self.assertIn(today["today"], today["cells"],
                      f"「今天」之后网格里得真的有今天：{today['cells']}")
        self.assertTrue(today["panel_in_grid"])

    def test_today_inside_the_rendered_week_keeps_the_open_day(self):
        same = self.out["same_week"]
        self.assertEqual(same["before"], same["after"],
                         "本来就在本周：点「今天」不该把人从打开的那天挪走")

    def test_a_week_step_without_a_selection_parks_the_anchor(self):
        bare = self.out["no_selection"]
        self.assertEqual(bare["selected"], bare["anchor"])
        self.assertTrue(bare["panel_in_grid"])

    def test_the_month_view_still_keeps_the_selected_day(self):
        month = self.out["month"]
        self.assertEqual(month["anchor"], "2026-12-01")
        self.assertEqual(month["selected"], "2026-11-24", "月视图翻月不得移动选中日")
        self.assertEqual(self.out["month_today"]["selected"], "2026-11-24",
                         "月视图的「今天」同样只挪锚点")

    def test_keyboard_week_steps_are_the_same_navigation(self):
        page_down = self.out["page_down"]
        self.assertEqual(page_down["selected"], page_down["anchor"])
        self.assertTrue(page_down["panel_in_grid"])
        arrow = self.out["arrow_down"]
        self.assertTrue(arrow["panel_in_grid"],
                        "方向键越过本周也是换周，面板必须跟着走")

    def test_keyboard_month_steps_are_untouched(self):
        month = self.out["month_page_down"]
        self.assertEqual(month["selected"], "2026-11-10")


@skipUnless(shutil.which("node"), "node is required for the JS behaviour check")
class WeekStepAddressBarTests(TestCase):
    @classmethod
    def setUpClass(cls):
        cls.out = _run_url_probe()

    def test_next_week_rewrites_the_day_in_the_address_bar(self):
        after = self.out["next_then_back"]["next"]
        self.assertEqual(after["query"]["view"], "week")
        self.assertEqual(after["query"]["date"], "2026-12-18",
                         "#174：同一月份内换周，date 必须跟着周锚点走")
        self.assertEqual(after["query"]["month"], "2026-12")
        self.assertEqual(after["pushes"], 1, "一次点击只留一步历史")
        self.assertTrue(after["panel_in_grid"])

    def test_refreshing_the_new_link_stays_on_the_new_week(self):
        """The pushed link *is* the week: its date renders the same span."""
        after = self.out["next_then_back"]["next"]
        self.assertEqual(after["span"], ["2026-12-13", "2026-12-19"])
        reloaded = _run_url_probe_reload(after["search"])
        self.assertEqual(reloaded, after["span"], "刷新后必须还是同一周")

    def test_back_returns_to_the_previous_week(self):
        out = self.out["next_then_back"]
        self.assertEqual(out["after_back"]["search"], out["next"]["stack"][-2],
                         "后退要回到换周前的地址")
        self.assertEqual(out["after_back"]["span"], out["grid_before"])
        self.assertEqual(out["after_back"]["selected"], "2026-12-11")

    def test_previous_week_is_written_too(self):
        prev = self.out["prev"]
        self.assertEqual(prev["query"]["date"], "2026-12-04")
        self.assertEqual(prev["span"], ["2026-11-29", "2026-12-05"])
        self.assertEqual(prev["pushes"], 1)

    def test_a_step_inside_the_same_month_is_not_a_replace(self):
        """同月换周曾因 month/date 都不变而完全静默。"""
        same = self.out["same_month"]
        self.assertEqual(same["query"]["month"], "2026-12")
        self.assertEqual(same["query"]["date"], "2026-12-18")
        self.assertIn("date=2026-12-18", same["search"])
        self.assertEqual(same["pushes"], 1)

    def test_a_cross_month_step_writes_month_and_day_once(self):
        cross = self.out["cross_month"]
        self.assertEqual(cross["query"], {"month": "2026-12", "date": "2026-12-01", "view": "week"})
        self.assertEqual(cross["span"], ["2026-11-29", "2026-12-05"])
        self.assertEqual(cross["pushes"], 1, "month 与 week 两个 watcher 不能各写一步")
        self.assertEqual(cross["history_length"], 2)

    def test_today_moves_the_address_bar_with_the_grid(self):
        today = self.out["today"]
        self.assertEqual(today["query"]["date"], today["today"])
        self.assertTrue(today["contains_today"])
        self.assertEqual(len(today["cells"]), 7, "周视图渲染 7 格")
        self.assertIn(today["today"], today["cells"],
                      f"地址栏说回到了今天，网格里也得有今天：{today['cells']}")
        self.assertEqual(today["pushes"], 1)

    def test_today_inside_this_week_writes_nothing(self):
        same = self.out["same_week"]
        self.assertEqual(same["selected"], same["week_start"])
        self.assertEqual(same["writes"], [], "同一周内挪锚点不是一次导航")

    def test_the_month_view_writes_the_same_link_as_before(self):
        month = self.out["month"]
        self.assertEqual(month["query"], {"month": "2026-12", "date": "2026-11-24", "view": None})
        self.assertEqual(month["selected"], "2026-11-24")
        self.assertEqual(month["anchor"], "2026-12-01")
        self.assertEqual(month["pushes"], 1)


def _run_url_probe_reload(search: str) -> list:
    """Load a pushed link the way a refresh does and return its week span."""
    js = fc.read_app_js()
    probe = HEAD + r"""
/*USE_CALENDAR*/
const cal = useCalendar(ref([]), null, ref(false));
const params = new URLSearchParams(process.env.FRESH_SEARCH.replace(/^\?/, ''));
if (params.get('view') === 'week') cal.viewMode.value = 'week';
const ymd = (params.get('date') || '').split('-').map(Number);
if (ymd.length === 3) cal.currentDate.value = new Date(ymd[0], ymd[1] - 1, ymd[2]);
console.log(JSON.stringify(span(cal)));
"""
    probe = probe.replace("/*USE_CALENDAR*/", fc.function_source(js, "useCalendar"))
    completed = subprocess.run(
        ["node", "-e", probe], capture_output=True, text=True, timeout=120,
        env={**os.environ, "VUE_PATH": str(VENDOR_VUE), "FRESH_SEARCH": search},
    )
    assert completed.returncode == 0, completed.stderr
    return json.loads(completed.stdout.strip().splitlines()[-1])


class WeekStepWiringTests(TestCase):
    """The template only calls the hooks; the shipped wiring must do the rest."""

    def _js(self) -> str:
        return fc.read_app_js()

    def _nav_block(self) -> str:
        js = self._js()
        start = js.index("function parkWeekSelection()")
        return js[start:js.index("async function selectEarning", start)]

    def test_every_week_step_parks_the_selection(self):
        nav = self._nav_block()
        self.assertIn("if (viewMode.value !== 'week') return;", nav,
                      "月视图不得被移动选中日")
        for name in ("prevMonth", "nextMonth", "goToday"):
            body = nav[nav.index("function " + name):]
            body = body[:body.index("\n    }") + 6]
            self.assertIn("parkWeekSelection();", body, "%s 换周后必须让选中日跟上" % name)

    def test_the_panel_stays_inside_the_rendered_week(self):
        nav = self._nav_block()
        self.assertIn("if (selectedKey && cells.some(c => localYmd(c.date) === selectedKey)) return;", nav)
        self.assertIn("selectedEarning.value = null;", nav)
        self.assertIn("decision.value = null;", nav)
        self.assertIn("focusedDate.value = cell.date;", nav)

    def test_the_week_window_watcher_pushes_before_the_day_watcher(self):
        """Order is load-bearing: the day write is a replace and would swallow
        the push (see the watcher comment)."""
        js = self._js()
        week = js.index("watch(weekWindowKey, () => {")
        day = js.index("() => { if (!restoringFromHistory) url.replaceUrl(currentUrlState()); });")
        self.assertLess(week, day, "换周的 push 必须排在选中日的 replace 之前")
        watcher = js[week:js.index("});", week)]
        self.assertIn("url.pushUrl(currentUrlState())", watcher)

    def test_the_week_window_is_the_sunday_started_week(self):
        js = self._js()
        block = js[js.index("const weekWindowKey = computed(() => {"):]
        block = block[:block.index("});") + 3]
        self.assertIn("if (cal.viewMode.value !== 'week') return '';", block)
        self.assertIn("d.getDate() - d.getDay()", block, "窗口必须与网格同源（周日为首日）")

    def test_the_old_silent_navigation_is_gone(self):
        js = self._js()
        self.assertNotIn("function goToday() { currentDate.value = new Date(); }", js,
                         "撤掉修复后这条断言变红（见 Issue 的反向验证）")
        # Keyboard week steps go through the same hook.
        self.assertEqual(js.count("parkWeekSelection();"), 5,
                         "prevMonth / nextMonth / goToday / 两个键盘跨周路径各一处")

    def test_no_template_binding_changed(self):
        exposed = fc.exposed_setup_keys(self._js())
        self.assertEqual(fc.dangling_bindings(fc.read_index(), exposed), set())
        self.assertNotIn("parkWeekSelection", exposed, "它是内部不变式，不该进模板")
