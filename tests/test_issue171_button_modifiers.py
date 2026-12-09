"""Issue #171: a Tailwind modifier on a .ui-btn must actually reach the button.

``index.html`` links ``tailwind.css`` first and then declares the component
classes in its own ``<style>`` block. Same specificity, later source order: every
``.ui-*`` rule wins over a utility written on the element. Three combinations
shipped dead:

* ``justify-between`` on the two search result rows — the row stayed centred
  (measured: a 1377 px button with its first span at x=620 and the badge 620 px
  from the right edge);
* ``text-red-400`` on the watchlist 移除 button — computed rgb(139,139,147);
* ``text-amber-400`` on the ☆/★ toggle — computed rgb(139,139,147).

The fix states the three used combinations explicitly inside the component block.
Reordering the sheets is the other candidate and was measured to change ~140 other
nodes' colours plus .section-title's padding — a reskin, not a fix.

The second test is the guard that matters: a modifier added to a .ui-btn later
must come with its declaration, or this file fails instead of the colour silently
doing nothing again.
"""
import re
import sys
from pathlib import Path
from unittest import TestCase

ROOT = Path(__file__).resolve().parents[1]
INDEX = ROOT / "app" / "static" / "index.html"

# Colour utilities Tailwind emits; the component block sets `color` on .ui-* too.
COLOR_UTILITY = re.compile(r"\btext-(?:amber|red|emerald|blue|pink|zinc|green|yellow|orange|violet)-\d{2,3}\b")
JS_STRING_UTILITY = re.compile(r"['\"]([a-z-]+-\d{2,3})['\"]")

DECLARED = {
    "justify-between": "justify-content: space-between",
    "text-amber-400": "color: #fbbf24",
    "text-red-400": "color: #f87171",
}


def _inline_style() -> str:
    html = INDEX.read_text(encoding="utf-8")
    match = re.search(r"<style>(.*?)</style>", html, re.S)
    assert match, "index.html must carry the component styles in one <style> block"
    return match.group(1)


def _ui_btn_tags() -> list[str]:
    html = INDEX.read_text(encoding="utf-8")
    return re.findall(r"<[a-z]+[^>]*\bui-btn\b[^>]*>", html, re.S)


class ButtonModifierCascadeTests(TestCase):
    def test_the_three_used_combinations_are_declared_with_their_utility_value(self):
        css = _inline_style()
        for utility, declaration in DECLARED.items():
            rule = re.search(
                r"\.ui-btn\." + re.escape(utility) + r"\s*\{([^}]*)\}",
                css,
            )
            self.assertIsNotNone(rule, f".ui-btn.{utility} has no rule in the <style> block")
            assert rule is not None
            self.assertIn(declaration, rule.group(1),
                          f".ui-btn.{utility} must keep Tailwind's value ({declaration})")

    def test_every_modifier_used_on_a_ui_btn_is_declared(self):
        """Guard: a new colour/justify utility on a .ui-btn needs its own rule."""
        css = _inline_style()
        used: set[str] = set()
        for tag in _ui_btn_tags():
            used.update(COLOR_UTILITY.findall(tag))
            for value in JS_STRING_UTILITY.findall(tag):
                if value.startswith("text-"):
                    used.add(value)
            if "justify-between" in tag:
                used.add("justify-between")
        self.assertTrue(used, "no ui-btn modifiers found — the scan is broken, not vacuous")
        missing = sorted(u for u in used if not re.search(r"\.ui-btn\." + re.escape(u) + r"\s*\{", css))
        self.assertEqual(
            missing, [],
            "these modifiers are written on a .ui-btn but lose to the component "
            "class by source order; declare `.ui-btn.<utility>` in index.html: " + ", ".join(missing),
        )

    def test_the_rules_sit_in_the_component_block_not_in_tailwind(self):
        """Tailwind cannot generate a `.ui-btn.x` selector from the markup alone."""
        tailwind = (ROOT / "app" / "static" / "assets" / "tailwind.css").read_text(encoding="utf-8")
        self.assertNotIn(".ui-btn.", tailwind)
