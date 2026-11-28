"""Timing machinery shared by the ReDoS specs (test_fallback_redos.py, test_document_mapping_redos.py).

Timing compares each match against a linear baseline (a plain character-class scan of the same text)
measured in the same process, so machine load slows both alike: a linear pattern stays within a constant
factor of the baseline, while a superlinear one's factor grows with the input and, at 500,000 characters,
exceeds the bound by orders of magnitude or hits the 20-second kill. Each spec runs its matching in a
killable child process, so a catastrophic pattern fails the test instead of hanging it.
"""

import multiprocessing
import re
import time
from collections.abc import Callable, Mapping
from typing import Any

import pytest

N = 500_000
KILL_AFTER_SECONDS = 20
# Linear patterns measure at most about 75 times the baseline on this machine (backtracking over a long
# [\t\n\f\r ]* run); a quadratic one measures thousands of times it already at 10,000 characters.
MAX_BASELINE_FACTOR = 500.0
# A timing is repeated until it spans this long, so sub-microsecond matches do not measure timer noise.
_MIN_SAMPLE_SECONDS = 0.002
_BASELINE = re.compile(r"[^\x00]*")


def _seconds_per_match(match: Callable[[str], object], text: str) -> float:
    repeats = 1
    while True:
        start = time.perf_counter()
        for _ in range(repeats):
            match(text)
        elapsed = time.perf_counter() - start
        if elapsed >= _MIN_SAMPLE_SECONDS:
            return elapsed / repeats
        repeats *= 2


def baseline_factor(match: Callable[[str], object], text: str) -> float:
    """Match time over baseline scan time on text, each the minimum of 3 measurements."""
    baseline = min(_seconds_per_match(_BASELINE.match, text) for _ in range(3))
    return min(_seconds_per_match(match, text) for _ in range(3)) / baseline


def measure_factors(match: Callable[[str], object], generators: Mapping[str, Callable[[int], str]]) -> dict[str, float]:
    """Each generator's baseline factor at N; a factor over the bound is measured once more (noise)."""
    factors = {}
    for name, generate in generators.items():
        text = generate(N)
        factor = baseline_factor(match, text)
        if factor >= MAX_BASELINE_FACTOR:
            factor = min(factor, baseline_factor(match, text))
        factors[name] = factor
    return factors


def assert_linear_in_child(target: Callable[..., None], args: tuple[Any, ...], label: str) -> None:
    """Run target(*args, queue) in a killable child; it must put its factors on the queue, all under the bound."""
    context = multiprocessing.get_context("forkserver")
    queue = context.Queue()
    child = context.Process(target=target, args=(*args, queue))
    child.start()
    child.join(KILL_AFTER_SECONDS)
    if child.is_alive():
        child.kill()
        child.join()
        pytest.fail(f"{label} did not finish all generators within {KILL_AFTER_SECONDS} s")
    assert child.exitcode == 0, f"timing child exited with {child.exitcode}"
    factors = queue.get(timeout=1)
    slow = {name: round(f) for name, f in factors.items() if f >= MAX_BASELINE_FACTOR}
    assert not slow, f"{label} at {N} characters, times the linear baseline: {slow}"
