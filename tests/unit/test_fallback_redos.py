"""The fallback structurer's regexes run in linear time on adversarial document text.

Go's RE2 is linear by construction; Python's backtracking engine is not, so each pattern is checked
statically (no nested quantifier) and by timing (see redos_helpers.py for the method). The generators drive
each pattern through a long partial match that fails or backtracks at the end, not just a first-character
mismatch.
"""

import re
import re._parser as sre_parse  # the stdlib's own regex parser: a static scan that understands escapes and classes
from collections.abc import Callable
from typing import TYPE_CHECKING

import pytest

from crosscodex_ingestion.fallback import REGEXES
from tests.unit.redos_helpers import MAX_BASELINE_FACTOR, assert_linear_in_child, baseline_factor, measure_factors

if TYPE_CHECKING:
    import multiprocessing

GENERATORS: dict[str, Callable[[int], str]] = {
    "blank-lines": lambda n: "\n" * n,
    "space-tab-run": lambda n: " \t" * (n // 2),
    "digit-run": lambda n: "1" * n,
    "ivx-run": lambda n: "ivx" * (n // 3),
    "paren-a-repetition": lambda n: "(a) " * (n // 4),
    "spaces-then-clause": lambda n: " " * n + "(a) x",
    "paren-label-then-spaces": lambda n: "(a)" + " " * n,
    "number-dot-then-spaces": lambda n: "1." + " " * n,
    "roman-dot-then-spaces": lambda n: "iv." + " " * n,
    "letter-dot-then-spaces": lambda n: "a." + " " * n,
    "capital-dot-then-spaces": lambda n: "A." + " " * n,
    "article-then-spaces": lambda n: "Article" + " " * n + "x",
    "section-then-spaces": lambda n: "Section" + " " * n + "x",
    "rule-then-spaces": lambda n: "Rule" + " " * n + "x",
    "section-sign-then-spaces": lambda n: "§" + " " * n + "x",
    "digits-then-x": lambda n: "1" * n + "x",
    "dashes-then-x": lambda n: ":" + "-" * n + "x",
}

_REPEATS = (sre_parse.MAX_REPEAT, sre_parse.MIN_REPEAT, sre_parse.POSSESSIVE_REPEAT)


def _has_nested_quantifier(parsed: sre_parse.SubPattern, inside_repeat: bool = False) -> bool:
    for op, av in parsed:
        if op in _REPEATS:
            _, max_count, sub = av
            unbounded_or_multi = max_count is sre_parse.MAXREPEAT or max_count > 1
            if inside_repeat and unbounded_or_multi:
                return True
            if _has_nested_quantifier(sub, inside_repeat or unbounded_or_multi):
                return True
        elif op is sre_parse.SUBPATTERN:
            if _has_nested_quantifier(av[3], inside_repeat):
                return True
        elif op is sre_parse.BRANCH:
            if any(_has_nested_quantifier(branch, inside_repeat) for branch in av[1]):
                return True
    return False


@pytest.mark.parametrize("pattern", REGEXES, ids=lambda p: p.pattern)
def test_pattern_has_no_nested_quantifier(pattern: re.Pattern[str]) -> None:
    assert not _has_nested_quantifier(sre_parse.parse(pattern.pattern, pattern.flags))


def test_the_nested_quantifier_scan_finds_one() -> None:
    assert _has_nested_quantifier(sre_parse.parse(r"^(a+)+$"))
    assert _has_nested_quantifier(sre_parse.parse(r"^(?:\s*x|y)*$"))
    assert not _has_nested_quantifier(sre_parse.parse(r"^(xiii|xii|i)\.[ ]+(.+)\Z"))


def _factors(pattern: str, flags: int, queue: "multiprocessing.Queue[dict[str, float]]") -> None:
    queue.put(measure_factors(re.compile(pattern, flags).match, GENERATORS))


@pytest.mark.parametrize(
    ("pattern", "text"),
    [(r"^a*a*b", "a" * 10_000), (r"^(a|aa)+$", "a" * 24 + "b")],
    ids=["quadratic", "exponential"],
)
def test_the_baseline_check_flags_a_superlinear_pattern(pattern: str, text: str) -> None:
    assert baseline_factor(re.compile(pattern).match, text) >= MAX_BASELINE_FACTOR


def test_the_baseline_check_passes_a_linear_pattern_on_the_same_input() -> None:
    assert baseline_factor(re.compile(r"^a*b").match, "a" * 10_000) < MAX_BASELINE_FACTOR


@pytest.mark.parametrize("pattern", REGEXES, ids=lambda p: p.pattern)
def test_pattern_time_is_linear_on_adversarial_text(pattern: re.Pattern[str]) -> None:
    assert_linear_in_child(_factors, (pattern.pattern, pattern.flags), repr(pattern.pattern))
