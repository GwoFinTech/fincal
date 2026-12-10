"""Issue #172 (part): the 标的 page's disclosure must state the rule, not an example.

The paragraph under the history table exists to teach the reader how to read the
per-row currency label — 「同一家公司的相邻季度可能不是同一种货币」. It used to
prove that with a live example: 「0700.HK 的 26Q3 以人民币报表，其余季度按港币
列示」. Production data then turned the example upside down (26Q3 is HKD on both
sides; 25Q3/25Q2/25Q1/24Q4 are the CNY quarters), so the sentence that was
supposed to explain the table now contradicted it, on the exact spot a reader
goes to learn the rule.

A concrete ticker + quarter in prose is a snapshot of the data, not a rule: it
rots on the next provider revision and there is no test that can catch it as
long as it is allowed to exist.  Both candidate fixes in #172 (show the revenue
surplus in the column, or retitle the column to EPS-only) keep this paragraph,
so the guard lives here: no ticker, no quarter.

The rest of #172 — whether 「较预期」 shows revenue too (option A) or the heading
drops to （EPS）(option B) — needs the scope decision and is not pinned here.
"""
import re
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
INDEX_HTML = ROOT / "app" / "static" / "index.html"
APP_JS = ROOT / "app" / "static" / "assets" / "app-setup.js"

#: The opening words of the history page's disclosure paragraph.
ANCHOR = "「较预期」只在预期与实际都标明币种且相同时计算"

#: A ticker (`0700.HK`, `0981.HK`) or a fiscal quarter (`26Q3`). Either one
#: dates the sentence to a data snapshot.
TICKER = re.compile(r"\d{4}\.HK")
QUARTER = re.compile(r"\d{2}Q\d")


def _footnote():
    html = INDEX_HTML.read_text(encoding="utf-8")
    start = html.index("标的财报历史")
    body = html[html.index(ANCHOR, start):]
    return body[:body.index("</p>")]


def test_the_disclosure_carries_no_ticker_example():
    footnote = _footnote()
    assert "相邻季度可能不是同一种货币" in footnote  # still the currency rule
    match = TICKER.search(footnote)
    assert match is None, "disclosure names a ticker: " + match.group(0) if match else ""


def test_the_disclosure_carries_no_quarter_example():
    footnote = _footnote()
    match = QUARTER.search(footnote)
    assert match is None, "disclosure names a quarter: " + match.group(0) if match else ""


def test_the_disclosure_says_where_the_currency_comes_from():
    """Rule-only, but still actionable: the row's own label is the authority."""
    assert "以该行" in _footnote()


def test_the_row_currency_comment_does_not_restate_the_reversed_example():
    """The code comment above `rowCurrencyLabel` illustrated the same wrong case."""
    js = APP_JS.read_text(encoding="utf-8")
    start = js.index("function rowCurrencyLabel")
    preamble = js[js.rindex("\n\n", 0, start) - 900:start]
    for pattern in (TICKER, QUARTER):
        match = pattern.search(preamble)
        assert match is None, "comment names a concrete case: " + match.group(0) if match else ""
