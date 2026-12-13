"""Issue #175: the phone calendar toolbar must meet the 44px touch standard.

The page already declares that standard once — ``@media (pointer: coarse)
{ .app-tab, .watchlist-remove { min-height: 44px } }`` — but the toolbar was
never named in it.  Measured at 390x844 with dpr2 and touch emulation, the
month arrows were 26x36 (``padding:4px`` around a 16px icon) and every other
toolbar control stayed at the 36px base height, while ``.app-tab`` in the same
session was 44px.  The arrows are the smallest tap target on the page and sit
directly next to 今天, so a near miss jumps back to today.

The fix scopes the standard to the toolbar instead of widening ``.ui-btn``:

* the container gets ``cal-toolbar``, the two arrows get ``cal-nav`` (height
  alone cannot widen an icon button);
* the rules live inside the same coarse-pointer block and are prefixed with
  ``.cal-toolbar``, which is what makes them win — the base ``.ui-btn`` /
  ``.tab-active`` / ``.tab-inactive`` rules are declared *later* in the sheet,
  so source order would otherwise hand the 36px value to the toolbar.

These tests are structural: the browser-measured evidence for the same change
was taken over CDP at 390x844 (see the Issue comment).  What they lock down is
that the rules stay scoped, stay inside the coarse block, and stay attached to
the markup they are meant to size — a later edit cannot quietly widen
``.ui-btn`` for the whole page (the 40px header row is why that was rejected).
"""
import re
import sys
from pathlib import Path
from unittest import TestCase

ROOT = Path(__file__).resolve().parents[1]
INDEX = ROOT / "app" / "static" / "index.html"


def _style_block() -> str:
    html = INDEX.read_text(encoding="utf-8")
    match = re.search(r"<style>(.*?)</style>", html, re.S)
    assert match, "index.html must carry the component styles in one <style> block"
    return match.group(1)


def _media_blocks(css: str, media: str) -> list[str]:
    """Return the bodies of every ``@media <media> { ... }`` block (brace matched)."""
    bodies: list[str] = []
    for match in re.finditer(r"@media\s*" + re.escape(media) + r"\s*\{", css):
        depth, i = 1, match.end()
        while i < len(css) and depth:
            if css[i] == "{":
                depth += 1
            elif css[i] == "}":
                depth -= 1
            i += 1
        bodies.append(css[match.end():i - 1])
    return bodies


def _coarse_css() -> str:
    return "\n".join(_media_blocks(_style_block(), "(pointer: coarse)"))


def _rules(css: str) -> list[tuple[list[str], str]]:
    """Split a css chunk into ([selector, ...], declarations) pairs."""
    out: list[tuple[list[str], str]] = []
    for match in re.finditer(r"([^{}]+)\{([^{}]*)\}", re.sub(r"/\*.*?\*/", "", css, flags=re.S)):
        selectors = [s.strip() for s in match.group(1).split(",") if s.strip()]
        out.append((selectors, match.group(2)))
    return out


def _class_count(selector: str) -> int:
    return selector.count(".")


def _toolbar_tags() -> list[str]:
    html = INDEX.read_text(encoding="utf-8")
    return re.findall(r"<[a-z]+[^>]*\bcal-toolbar\b[^>]*>", html)


def _nav_tags() -> list[str]:
    html = INDEX.read_text(encoding="utf-8")
    return re.findall(r"<button[^>]*\bcal-nav\b[^>]*>", html)


class TouchTargetRuleTests(TestCase):
    def test_the_height_rule_is_inside_the_coarse_block_and_toolbar_scoped(self):
        rules = _rules(_coarse_css())
        hits = [
            (sels, body) for sels, body in rules
            if any(s.startswith(".cal-toolbar ") and s.split()[-1] in
                   (".ui-btn", ".tab-active", ".tab-inactive") for s in sels)
            and "min-height: 44px" in body
        ]
        self.assertTrue(hits, "no 44px min-height rule for .cal-toolbar controls "
                              "inside an @media (pointer: coarse) block")
        covered = {s.split()[-1] for sels, _ in hits for s in sels if s.startswith(".cal-toolbar ")}
        self.assertEqual(covered, {".ui-btn", ".tab-active", ".tab-inactive"},
                         "the coarse rule must cover the toolbar's button classes: "
                         "the arrows and 今天 are .ui-btn, 月/周 are .tab-*")

    def test_the_arrows_get_a_min_width_inside_the_coarse_block(self):
        rules = _rules(_coarse_css())
        hits = [
            body for sels, body in rules
            if any(s.strip() == ".cal-toolbar .cal-nav" for s in sels)
        ]
        self.assertTrue(hits, ".cal-nav has no rule inside @media (pointer: coarse)")
        self.assertIn("min-width: 44px", " ".join(hits),
                      "height cannot widen an icon-only button; the arrows need min-width: 44px")

    def test_no_coarse_rule_widens_every_button_on_the_page(self):
        """The rejected fix: a global `.ui-btn { min-height: 44px }` inside coarse."""
        for selectors, body in _rules(_coarse_css()):
            for selector in selectors:
                compound = selector.split(",")[0].strip()
                if not re.search(r"\.(ui-btn|tab-active|tab-inactive|cal-nav)\b", compound):
                    continue
                if "min-height" not in body and "min-width" not in body:
                    continue
                self.assertTrue(
                    compound.startswith(".cal-toolbar "),
                    f"coarse sizing rule {selector!r} must be scoped to .cal-toolbar — "
                    "a page-wide .ui-btn height would push the 40px header row's buttons "
                    "to 44 and break that row")

    def test_the_coarse_rules_outrank_the_later_base_rules(self):
        """Specificity, not block position: the base rules are declared after this block."""
        css = _style_block()
        coarse = _coarse_css()
        for selector in (".cal-toolbar .ui-btn", ".cal-toolbar .tab-active",
                         ".cal-toolbar .tab-inactive", ".cal-toolbar .cal-nav"):
            self.assertIn(selector, re.sub(r"/\*.*?\*/", "", coarse, flags=re.S),
                          f"{selector} must be declared inside the coarse block")
            self.assertGreater(_class_count(selector), 1,
                               f"{selector} must out-specify the 0,1,0 base rules")
        # The competing base declarations still exist and still say 36px; the win
        # has to come from specificity, so re-check they really are 36px.
        base = re.sub(r"/\*.*?\*/", "", css, flags=re.S)
        self.assertRegex(base, r"\.ui-btn\s*\{[^}]*min-height:\s*36px")
        self.assertRegex(base, r"\.app-tab,\s*\.tab-active,\s*\.tab-inactive\s*\{[^}]*min-height:\s*36px")
        self.assertGreater(base.index(".ui-btn {"), base.index("@media (pointer: coarse)"),
                           "this test is only meaningful while the base rules come after "
                           "the coarse block; if they are reordered, re-derive the reasoning")


class ToolbarMarkupTests(TestCase):
    def test_exactly_one_element_is_the_calendar_toolbar(self):
        tags = _toolbar_tags()
        self.assertEqual(len(tags), 1, f"expected one .cal-toolbar element, found {len(tags)}")
        self.assertIn("appTab === 'calendar'", tags[0],
                      ".cal-toolbar must sit on the calendar tab's control row")

    def test_both_month_arrows_are_hooked(self):
        tags = _nav_tags()
        self.assertEqual(len(tags), 2, f"expected the two month arrows to carry .cal-nav, found {len(tags)}")
        clicks = sorted(re.search(r'@click="(\w+)"', t).group(1) for t in tags)  # type: ignore[union-attr]
        self.assertEqual(clicks, ["nextMonth", "prevMonth"])

    def test_the_toolbar_row_still_holds_every_control_it_had(self):
        """The hook is additive: nothing else about the row may change."""
        tag = _toolbar_tags()[0]
        for cls in ("flex", "flex-wrap", "items-center", "gap-2"):
            self.assertIn(cls, tag)
        html = INDEX.read_text(encoding="utf-8")
        start = html.index(tag)
        row = html[start:html.index("<!-- Dedicated self-selection page", start)]
        for control in ("setViewMode('month')", "setViewMode('week')", "prevMonth",
                        "nextMonth", "goToday", "downloadExport", "openIcal"):
            self.assertIn(control, row, f"{control} disappeared from the toolbar row")


if __name__ == "__main__":
    sys.exit(0)
