"""Shared pytest fixtures for WhyBreak tests."""

from __future__ import annotations

from pathlib import Path
from typing import Callable

import pytest

from tests.git_helpers import TempGitRepo


@pytest.fixture
def make_repo(tmp_path: Path) -> Callable[..., TempGitRepo]:
    """Factory fixture that creates isolated throwaway Git repositories."""
    counter = 0

    def _factory(name: str | None = None, *, init: bool = True) -> TempGitRepo:
        nonlocal counter
        counter += 1
        repo_name = name or f"repo_{counter}"
        return TempGitRepo(tmp_path / repo_name, init=init)

    return _factory


@pytest.fixture
def temp_repo(make_repo: Callable[..., TempGitRepo]) -> TempGitRepo:
    """Create a single initialized throwaway Git repository."""
    return make_repo()

