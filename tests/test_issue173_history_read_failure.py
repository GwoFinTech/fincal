"""Issue #173: a failed history read is not 「该标的暂无财报历史」.

The symbol page's table reads ``/api/earnings?symbol=…`` through ``apiFetch()``,
which answers ``null`` for every failure (offline, 5xx, and the server's
deliberate ``422 invalid_symbol`` refusal). ``loadSymbolHistory()`` flattened
that ``null`` into ``historyRows = []`` and the template had exactly one empty
branch, so a rejected read rendered as a factual claim about the company —
「该标的暂无财报历史。」 — with the real reason only in a toast, as raw English
JSON (``invalid_symbol`` had no entry in ``API_ERROR_LABELS``).

The fix keeps a ``historyFailed`` flag next to ``historySearchFailed`` (#168),
clears stale rows so the previous company's quarters cannot sit under a new
title, maps ``invalid_symbol`` to one Chinese sentence, and gives the failure
branch a 重试 button that re-issues the same read.

Only a 200 with an empty array may say 「暂无」 — that is the load-bearing half of
the contract, so the probes run the served ``setup()`` under node with a stubbed
``fetch`` and the reverse validation replays the pre-fix shape (it must observe
the old wrong state, otherwise the probe proves nothing).
"""
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path
from unittest import TestCase, skipUnless

TESTS_DIR = Path(__file__).resolve().parent
if str(TESTS_DIR) not in sys.path:
    sys.path.insert(0, str(TESTS_DIR))

import frontend_contract as fc  # noqa: E402  (needs the path above)

VENDOR_VUE = fc.ROOT / "app" / "static" / "assets" / "vendor" / "vue.global.prod.js"
HISTORY_MAIN = re.compile(r'<main v-if="appTab === \'history\'".*?</main>', re.S)

FAILED_SENTENCE = "读取该标的的财报历史失败，可能是网络或服务暂时不可用。"
EMPTY_SENTENCE = "该标的暂无财报历史。"
NO_SYMBOL_SENTENCE = "先在上方选择一个标的。"
INVALID_SYMBOL_LABEL = "无法识别该股票代码（可能已退市或格式不支持）"

PROBE = r"""
const fs = require('fs');
const vm = require('vm');

const sandbox = {
  console, setTimeout, clearTimeout, URLSearchParams,
  JSON, Math, Date, Object, Array, String, Number, Boolean, Map, Set, Error, RegExp,
  encodeURIComponent, encodeURI, decodeURIComponent, parseInt, parseFloat, isNaN,
  AbortController,
};
vm.createContext(sandbox);
vm.runInContext(fs.readFileSync(process.env.VUE_PATH, 'utf8'), sandbox);

const realVue = sandbox.Vue;
let captured = null;
const fakeVue = Object.create(realVue);
fakeVue.createApp = options => { captured = options; return { mount: () => ({}) }; };
sandbox.Vue = fakeVue;

vm.runInContext(fs.readFileSync(process.env.APP_PATH, 'utf8'), sandbox);
const api = captured.setup();

const plan = JSON.parse(process.env.PLAN);
const sleep = ms => new Promise(r => setTimeout(r, ms));
const requested = [];
function respond(status, body) {
  return {
    status,
    ok: status >= 200 && status < 300,
    json: async () => JSON.parse(JSON.stringify(body)),
    text: async () => JSON.stringify(body),
  };
}
function row(symbol) {
  return {
    id: symbol + '-1', symbol, market: 'US', company_name: 'Probe Co',
    report_date: '2026-09-30', fiscal_year: 2026, fiscal_quarter: 3, report_type: 'Q',
    eps_estimate: 1, eps_actual: 1.1, revenue_estimate: 1e9, revenue_actual: 1.1e9,
  };
}
sandbox.fetch = async (path, init = {}) => {
  const url = new URL('http://x' + path);
  if (url.pathname === '/api/me') return respond(200, { id: 7, name: 'probe', ical_url: '/ical/x' });
  if (url.pathname === '/api/search') return respond(200, []);
  if (url.pathname !== '/api/earnings') return respond(200, []);
  const symbol = url.searchParams.get('symbol') || '';
  requested.push(symbol);
  const attempt = requested.length;
  // 'retry' / 'second-fails' need an attempt-dependent answer; everything else
  // answers the same way every time.
  let mode = plan.earnings;
  if (mode === 'retry') mode = attempt === 1 ? 'fail' : 'ok';
  if (mode === 'second-fails') mode = attempt === 1 ? 'ok' : 'fail';
  if (mode === 'fail') return Promise.reject(new TypeError('Failed to fetch'));
  if (mode === '422') {
    return respond(422, { error: { code: 'invalid_symbol', details: "unsupported symbol '" + symbol + "'" } });
  }
  if (mode === 'empty') return respond(200, []);
  return respond(200, [row(symbol)]);
};

(async () => {
  const first = plan.first || 'QQQ';
  await api.loadSymbolHistory(first);
  const afterFirst = {
    symbol: api.historySymbol.value,
    rows: api.historyPeriods.value.length,
    failed: api.historyFailed.value,
  };
  if (plan.second) {
    await api.loadSymbolHistory(plan.second);
    if (plan.retry) await api.loadSymbolHistory(api.historySymbol.value);
  }
  console.log('RESULT ' + JSON.stringify({
    afterFirst,
    requested,
    symbol: api.historySymbol.value,
    periods: api.historyPeriods.value.length,
    failed: api.historyFailed.value,
    loading: api.historyLoading.value,
    error: api.error.value,
    toast: api.toast.value,
  }));
})();
"""


def run_probe(plan: dict, app_path=None) -> dict:
    env = {
        **os.environ,
        "VUE_PATH": str(VENDOR_VUE),
        "APP_PATH": str(app_path or fc.APP_JS),
        "PLAN": json.dumps(plan),
    }
    completed = subprocess.run(
        ["node", "-e", PROBE], capture_output=True, text=True, timeout=120, env=env,
    )
    assert completed.returncode == 0, completed.stderr
    for line in completed.stdout.splitlines():
        if line.startswith("RESULT "):
            return json.loads(line[len("RESULT "):])
    raise AssertionError(f"probe printed no result:\n{completed.stdout}\n{completed.stderr}")


def prefix_source() -> str:
    """The served bundle with #173's state write textually reverted."""
    js = fc.read_app_js()
    js, n_state = re.subn(r"historyFailed\.value = data === null;", "historyFailed.value = false;", js)
    assert n_state == 1, f"expected one historyFailed state write, got {n_state}"
    return js


class TestTemplateContract(TestCase):
    def test_the_failure_branch_precedes_the_empty_branch(self):
        html = fc.read_index()
        match = HISTORY_MAIN.search(html)
        assert match is not None
        history = match.group(0)

        self.assertIn('v-else-if="historyFailed"', history)
        self.assertIn(FAILED_SENTENCE, history)
        # The reader needs a way out that is not a full page reload.
        self.assertIn('@click="loadSymbolHistory(historySymbol)"', history)
        # Both other states survive: an empty answer is still not an error.
        self.assertIn(NO_SYMBOL_SENTENCE, history)
        self.assertIn('v-else-if="!historyPeriods.length"', history)
        self.assertIn(EMPTY_SENTENCE, history)

        # Branch order is the whole fix: loading → no symbol → failed → empty.
        self.assertLess(history.index("正在读取…"), history.index("historyFailed"))
        self.assertLess(history.index(NO_SYMBOL_SENTENCE), history.index("historyFailed"))
        self.assertLess(history.index("historyFailed"), history.index(EMPTY_SENTENCE))

    def test_the_empty_sentence_only_lives_in_the_empty_branch(self):
        html = fc.read_index()
        self.assertEqual(html.count(EMPTY_SENTENCE), 1)
        history = HISTORY_MAIN.search(html).group(0)
        # No catch-all that keeps asserting 「暂无」 after a failure.
        self.assertNotIn('<div v-else class="px-4 py-6 text-[12px] text-zinc-500">' + EMPTY_SENTENCE, history)

    def test_the_new_state_and_the_retry_entry_are_exposed(self):
        keys = fc.exposed_setup_keys(fc.read_app_js())
        self.assertIn("historyFailed", keys)
        self.assertIn("loadSymbolHistory", keys)
        self.assertEqual(sorted(fc.dangling_bindings(fc.read_index(), keys)), [])


@skipUnless(shutil.which("node"), "node is required for the history read-state probe")
class TestHistoryReadStateInTheRealSetup(TestCase):
    def test_a_network_failure_is_a_failure_not_an_empty_history(self):
        result = run_probe({"earnings": "fail"})
        self.assertTrue(result["failed"])
        self.assertEqual(result["periods"], 0)
        self.assertEqual(result["symbol"], "QQQ")
        self.assertFalse(result["loading"])
        self.assertIn("网络连接失败", result["error"] or "")
        self.assertIn("请求失败: 网络连接失败", result["toast"] or "")
        self.assertNotIn("Failed to fetch", (result["error"] or "") + (result["toast"] or ""))

    def test_a_422_refusal_is_not_an_empty_history(self):
        result = run_probe({"earnings": "422", "first": "ZZZZ.ZZ"})
        self.assertTrue(result["failed"])
        self.assertEqual(result["periods"], 0)
        self.assertEqual(result["toast"], "请求失败: " + INVALID_SYMBOL_LABEL)
        self.assertNotIn('{"error"', result["toast"] or "")
        self.assertNotIn("invalid_symbol", result["toast"] or "")

    def test_an_empty_answer_is_still_an_empty_history(self):
        result = run_probe({"earnings": "empty"})
        self.assertFalse(result["failed"], "200 + [] must keep saying 「暂无财报历史」")
        self.assertEqual(result["periods"], 0)

    def test_a_successful_read_is_not_a_failure(self):
        result = run_probe({"earnings": "ok"})
        self.assertFalse(result["failed"])
        self.assertEqual(result["periods"], 1)

    def test_a_failed_read_never_leaves_the_previous_company_rows(self):
        result = run_probe({"earnings": "second-fails", "first": "QQQ", "second": "ZZZZ.ZZ"})
        self.assertEqual(result["afterFirst"]["rows"], 1)
        self.assertTrue(result["failed"])
        self.assertEqual(result["periods"], 0, "the old symbol's quarters must not stay on screen")
        self.assertEqual(result["symbol"], "ZZZZ.ZZ")

    def test_retry_reissues_the_same_read_and_clears_the_failure(self):
        result = run_probe({"earnings": "retry", "first": "QQQ", "second": "ZZZZ.ZZ", "retry": True})
        self.assertEqual(result["requested"], ["QQQ", "ZZZZ.ZZ", "ZZZZ.ZZ"])
        self.assertFalse(result["failed"])
        self.assertEqual(result["periods"], 1)

    def test_a_new_load_clears_a_previous_failure(self):
        result = run_probe({"earnings": "retry", "first": "QQQ", "second": "QQQ"})
        self.assertEqual(result["afterFirst"]["failed"], True)
        self.assertFalse(result["failed"], "the second, successful read owns the state")
        self.assertEqual(result["periods"], 1)


@skipUnless(shutil.which("node"), "node is required for the reverse validation")
class TestRevertingTheFixBringsTheBugBack(TestCase):
    def _patched_copy(self):
        tmp = tempfile.NamedTemporaryFile("w", suffix=".js", delete=False, encoding="utf-8")
        tmp.write(prefix_source())
        tmp.close()
        self.addCleanup(lambda: os.unlink(tmp.name))
        return tmp.name

    def test_without_the_state_write_a_rejected_read_looks_like_no_history(self):
        path = self._patched_copy()
        for mode in ("fail", "422"):
            result = run_probe({"earnings": mode, "first": "ZZZZ.ZZ"}, app_path=path)
            self.assertFalse(result["failed"], f"{mode}: the pre-fix shape cannot tell the states apart")
            self.assertEqual(result["periods"], 0)
