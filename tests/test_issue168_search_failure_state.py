"""Issue #168: a failed search is not 「没有匹配」.

Both search boxes render whatever ``apiFetch()`` returns, and ``apiFetch`` answers
``null`` for every failure (offline, 5xx, timeout). ``results = data || []`` made
that indistinguishable from an empty result:

* the watchlist box then asserted 「未找到匹配标的」 — a claim about the symbol
  catalogue made without ever reaching the server;
* the symbol page rendered nothing at all (it had no empty branch either).

The fix keeps a separate ``searchFailed`` / ``historySearchFailed`` flag, turns
only a still-current ``null`` into the failure state (an aborted request is
cancelled by a newer keystroke and the sequence guard returns first), and gives
the transport error one Chinese sentence instead of the browser's English
``Failed to fetch``.

The behaviour probes run the served ``setup()`` under node with a stubbed
``fetch``; the reverse validation replays the pre-fix shapes and must observe the
old wrong state, otherwise the probe proves nothing.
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
WATCHLIST_MAIN = re.compile(r'<main v-if="appTab === \'watchlist\'".*?</main>', re.S)
HISTORY_MAIN = re.compile(r'<main v-if="appTab === \'history\'".*?</main>', re.S)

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
function respond(status, body) {
  return {
    status,
    ok: status >= 200 && status < 300,
    json: async () => JSON.parse(JSON.stringify(body)),
    text: async () => JSON.stringify(body),
  };
}
function searchAnswer(query, signal) {
  if (plan.search === 'fail') return Promise.reject(new TypeError('Failed to fetch'));
  if (plan.search === 'empty') return Promise.resolve(respond(200, []));
  // 'abort': the first query is slow, a newer one answers immediately.
  if (decodeURIComponent(query) === '腾讯') {
    return new Promise((resolve, reject) => {
      const timer = setTimeout(() => resolve(respond(200, [{ symbol: '0700.HK', market: 'HK' }])), 500);
      if (signal) signal.addEventListener('abort', () => {
        clearTimeout(timer);
        const err = new Error('aborted');
        err.name = 'AbortError';
        reject(err);
      });
    });
  }
  return Promise.resolve(respond(200, [{ symbol: 'AAPL', market: 'US' }]));
}
sandbox.fetch = async (path, init = {}) => {
  const url = new URL('http://x' + path);
  if (url.pathname === '/api/search') {
    return searchAnswer(url.searchParams.get('q') || '', init.signal);
  }
  if (url.pathname === '/api/me') return respond(200, { id: 7, name: 'probe', ical_url: '/ical/x' });
  if (plan.read === 'fail') return Promise.reject(new TypeError('Failed to fetch'));
  return respond(200, []);
};

(async () => {
  await api.loadEarnings();
  if (plan.mode === 'watch') {
    api.searchQuery.value = '腾讯';
    api.doSearch();
    await sleep(plan.search === 'abort' ? 340 : 450);
    if (plan.search === 'abort') {
      api.searchQuery.value = 'AAPL';
      api.doSearch();
      await sleep(450);
    }
  } else if (plan.mode === 'history') {
    api.historyQuery.value = '腾讯';
    api.doHistorySearch();
    await sleep(plan.search === 'abort' ? 340 : 450);
    if (plan.search === 'abort') {
      api.historyQuery.value = 'AAPL';
      api.doHistorySearch();
      await sleep(450);
    }
  }
  console.log('RESULT ' + JSON.stringify({
    searchFailed: api.searchFailed.value,
    searchResults: api.searchResults.value,
    searchQuery: api.searchQuery.value,
    historySearchFailed: api.historySearchFailed.value,
    historyResults: api.historyResults.value,
    historyQuery: api.historyQuery.value,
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
    """The served bundle with #168's two state writes textually reverted."""
    js = fc.read_app_js()
    js, n_watch = re.subn(r"searchFailed\.value = data === null;", "searchFailed.value = false;", js)
    js, n_hist = re.subn(r"historySearchFailed\.value = data === null;",
                         "historySearchFailed.value = false;", js)
    assert (n_watch, n_hist) == (1, 1), f"expected one state write each, got {(n_watch, n_hist)}"
    js, n_msg = re.subn(r"if \(e && \(e\.name === 'TypeError' \|\| e instanceof TypeError\)\) "
                        r"return NETWORK_ERROR_TEXT;", "return (e && e.message) || String(e);", js)
    assert n_msg == 1, f"expected one network-message branch, got {n_msg}"
    return js


class TestTemplateContract(TestCase):
    def test_both_boxes_expose_a_failure_branch_and_a_no_match_branch(self):
        html = fc.read_index()
        watch = WATCHLIST_MAIN.search(html).group(0)
        history = HISTORY_MAIN.search(html).group(0)
        failure = "搜索请求失败，请检查网络后重试。"
        no_match = "未找到匹配标的，试试代码或更短的关键词。"

        self.assertIn(failure, watch)
        self.assertIn("v-else-if=\"searchFailed\"", watch)
        # The old unconditional no-match `v-else` must be preceded by the
        # failure branch, not replaced by it: an empty result is still not an
        # error.
        self.assertIn('<p v-else class="mt-3 text-[12px] text-zinc-500">' + no_match, watch)
        self.assertLess(watch.index("searchFailed"), watch.index(no_match))

        self.assertIn(failure, history)
        self.assertIn("v-else-if=\"historySearchFailed\"", history)
        self.assertIn("v-else-if=\"historyQuery\"", history)
        self.assertIn(no_match, history)
        self.assertLess(history.index("historySearchFailed"), history.index(no_match))

    def test_the_flags_are_reachable_from_the_runtime_template(self):
        keys = fc.exposed_setup_keys(fc.read_app_js())
        self.assertIn("searchFailed", keys)
        self.assertIn("historySearchFailed", keys)
        self.assertEqual(sorted(fc.dangling_bindings(fc.read_index(), keys)), [])


@skipUnless(shutil.which("node"), "node is required for the search-state probe")
class TestSearchStateInTheRealSetup(TestCase):
    def test_a_failed_watchlist_search_never_claims_no_match(self):
        result = run_probe({"mode": "watch", "search": "fail"})
        self.assertTrue(result["searchFailed"])
        self.assertEqual(result["searchResults"], [])
        self.assertIn("网络连接失败", result["error"] or "")
        self.assertIn("请求失败: 网络连接失败", result["toast"] or "")
        self.assertNotIn("Failed to fetch", (result["error"] or "") + (result["toast"] or ""))

    def test_a_failed_symbol_search_is_no_longer_silent(self):
        result = run_probe({"mode": "history", "search": "fail"})
        self.assertTrue(result["historySearchFailed"])
        self.assertEqual(result["historyResults"], [])
        self.assertIn("网络连接失败", result["error"] or "")

    def test_an_empty_answer_is_not_a_failure_on_either_box(self):
        watch = run_probe({"mode": "watch", "search": "empty"})
        self.assertFalse(watch["searchFailed"])
        self.assertEqual(watch["searchResults"], [])
        history = run_probe({"mode": "history", "search": "empty"})
        self.assertFalse(history["historySearchFailed"])
        self.assertEqual(history["historyResults"], [])

    def test_a_request_cancelled_by_the_next_keystroke_is_not_a_failure(self):
        watch = run_probe({"mode": "watch", "search": "abort"})
        self.assertFalse(watch["searchFailed"], "an aborted request must not leave red text")
        self.assertEqual([r["symbol"] for r in watch["searchResults"]], ["AAPL"])
        history = run_probe({"mode": "history", "search": "abort"})
        self.assertFalse(history["historySearchFailed"])
        self.assertEqual([r["symbol"] for r in history["historyResults"]], ["AAPL"])

    def test_the_network_failure_text_is_chinese(self):
        result = run_probe({"mode": "none", "search": "empty", "read": "fail"})
        self.assertEqual(result["error"], "网络连接失败，请检查网络后重试")
        self.assertIn("请求失败: 网络连接失败，请检查网络后重试", result["toast"])


@skipUnless(shutil.which("node"), "node is required for the reverse validation")
class TestRevertingTheFixBringsTheBugBack(TestCase):
    def _patched_copy(self):
        import tempfile
        tmp = tempfile.NamedTemporaryFile("w", suffix=".js", delete=False, encoding="utf-8")
        tmp.write(prefix_source())
        tmp.close()
        self.addCleanup(lambda: os.unlink(tmp.name))
        return tmp.name

    def test_without_the_state_writes_a_failure_looks_like_no_match(self):
        path = self._patched_copy()
        watch = run_probe({"mode": "watch", "search": "fail"}, app_path=path)
        self.assertFalse(watch["searchFailed"], "the pre-fix shape cannot tell the states apart")
        self.assertEqual(watch["searchResults"], [])
        history = run_probe({"mode": "history", "search": "fail"}, app_path=path)
        self.assertFalse(history["historySearchFailed"])
        self.assertEqual(history["historyResults"], [])

    def test_without_the_message_mapping_the_browser_english_leaks(self):
        path = self._patched_copy()
        result = run_probe({"mode": "none", "search": "empty", "read": "fail"}, app_path=path)
        self.assertEqual(result["error"], "Failed to fetch")
