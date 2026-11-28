"""Every pattern of every packaged document mapping runs in linear time on adversarial text.

The patterns are discovered from the packaged registry, not listed. They must be compiled by RE2 (linear by
construction), which is asserted directly and by timing, with the method of test_fallback_redos.py (see
redos_helpers.py). Matching goes through fullmatch, as the reader does. Load-time rejection of unsafe
constructs is covered in test_mapping.py.
"""

from collections.abc import Callable
from typing import TYPE_CHECKING, Any

import pytest

from crosscodex_ingestion import mapping
from tests.unit.redos_helpers import assert_linear_in_child, measure_factors

if TYPE_CHECKING:
    import multiprocessing

GENERATORS: dict[str, Callable[[int], str]] = {
    "digit-run": lambda n: "1" * n,
    "digits-then-x": lambda n: "1" * n + "x",
    "dotted-number-run": lambda n: "1." * (n // 2),
    "dotted-number-then-x": lambda n: "1." * (n // 2) + "x",
    "v-dotted-number-run": lambda n: "V" + "1." * (n // 2),
    "v-then-digits-then-x": lambda n: "V" + "1" * n + "x",
    "section-number-then-spaces": lambda n: "3.1" + " " * n,
    "section-number-then-long-title": lambda n: "3.1 " + "x" * n,
    "section-number-title-then-near-suffix": lambda n: "3.1 " + "x " * (n // 2) + "FAMIL",
    "v-number-then-long-title": lambda n: "V1.2 " + "x" * n,
    "control-id-then-parens": lambda n: "AC-1" + "(1)" * (n // 3),
    "control-id-digits-then-x": lambda n: "AC-" + "1" * n + "x",
    "letters-then-dash-then-digits": lambda n: "A" * (n // 2) + "-" + "1" * (n // 2),
    "spaces": lambda n: " " * n,
    "newlines": lambda n: "\n" * n,
    "non-ascii": lambda n: "é" * n,
}


_REGISTRY = mapping.load_registry("")


def _mapping(mapping_id: str) -> mapping.Mapping:
    found = _REGISTRY.get(mapping_id)
    assert found is not None
    return found


PATTERNS = [(mapping_id, path) for mapping_id in _REGISTRY.ids() for path in _mapping(mapping_id).patterns]
IDS = [f"{mapping_id}:{path}" for mapping_id, path in PATTERNS]


def _compiled(mapping_id: str, path: str) -> Any:
    return _mapping(mapping_id).patterns[path]


def test_the_packaged_mappings_have_patterns_to_check() -> None:
    assert PATTERNS
    assert len({mapping_id for mapping_id, _ in PATTERNS}) > 1


@pytest.mark.parametrize(("mapping_id", "path"), PATTERNS, ids=IDS)
def test_pattern_is_an_re2_object(mapping_id: str, path: str) -> None:
    import re2  # type: ignore[import-untyped]

    assert isinstance(_compiled(mapping_id, path), type(re2.compile("a")))


def _factors(mapping_id: str, path: str, queue: "multiprocessing.Queue[dict[str, float]]") -> None:
    queue.put(measure_factors(_compiled(mapping_id, path).fullmatch, GENERATORS))


@pytest.mark.parametrize(("mapping_id", "path"), PATTERNS, ids=IDS)
def test_pattern_time_is_linear_on_adversarial_text(mapping_id: str, path: str) -> None:
    assert_linear_in_child(_factors, (mapping_id, path), f"{mapping_id} {path} {_compiled(mapping_id, path).pattern!r}")
