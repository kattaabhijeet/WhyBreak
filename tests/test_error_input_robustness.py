"""Regression tests: pathological --error input must stay fast (no quadratic regex)."""

from __future__ import annotations

import time

import pytest

from whybreak.matcher import parse_error_query

_BUDGET_SECS = 2.0


@pytest.mark.parametrize(
    "blob",
    [
        "x" * 300_000,  # minified/base64-like single line, lowercase
        "A" * 300_000,  # single line, uppercase
        "a/" * 150_000,  # long path-like run
    ],
    ids=["lower_300k", "upper_300k", "slashes_300k"],
)
def test_parse_error_query_is_fast_on_long_unbroken_lines(blob: str) -> None:
    t0 = time.perf_counter()
    parse_error_query(blob)
    assert time.perf_counter() - t0 < _BUDGET_SECS


def test_frames_still_found_next_to_a_huge_blob() -> None:
    text = "src/calc.py:2: ZeroDivisionError\n" + "x" * 200_000 + "\ntests/t.py:5: in test_it\n"
    q = parse_error_query(text)
    paths = {f.raw_path for f in q.frames}
    assert "src/calc.py" in paths
    assert "tests/t.py" in paths

