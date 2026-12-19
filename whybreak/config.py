"""Configuration loading (.whybreak.toml), default ignore globs, and signal weights."""

from __future__ import annotations

import fnmatch
from dataclasses import dataclass, field
from pathlib import Path, PurePosixPath
from typing import Any, Sequence

try:
    import tomllib
except ModuleNotFoundError:  # pragma: no cover - Python 3.10 fallback
    import tomli as tomllib  # type: ignore[no-redef]


DEFAULT_IGNORE_GLOBS: tuple[str, ...] = (
    # Lockfiles
    "*.lock",
    "package-lock.json",
    "pnpm-lock.yaml",
    "yarn.lock",
    "poetry.lock",
    "Pipfile.lock",
    "uv.lock",
    "Cargo.lock",
    "composer.lock",
    "Gemfile.lock",
    # Minified / generated / compiled artifacts
    "*.min.js",
    "*.min.css",
    "*.map",
    "*.pyc",
    "*.pyo",
    "*.egg-info/**",
    # Vendored / build / virtualenv / cache directories
    "dist/**",
    "build/**",
    "vendor/**",
    "node_modules/**",
    "__pycache__/**",
    ".venv/**",
    "venv/**",
    ".tox/**",
    ".mypy_cache/**",
    ".pytest_cache/**",
    "target/**",
)


class ConfigError(ValueError):
    """Raised when .whybreak.toml cannot be parsed or has invalid values."""


@dataclass(frozen=True)
class SignalWeights:
    """Weights for the normalized [0, 1] suspect ranking signals."""

    recency: float = 0.35
    blast_radius: float = 0.25
    size: float = 0.10
    fragility: float = 0.10
    relevance: float = 0.65


@dataclass(frozen=True)
class WhyBreakConfig:
    """Runtime configuration for WhyBreak."""

    commits: int = 15
    top_n: int = 5
    weights: SignalWeights = field(default_factory=SignalWeights)
    ignore_globs: tuple[str, ...] = DEFAULT_IGNORE_GLOBS


def should_ignore_path(rel_path: str, ignore_globs: Sequence[str]) -> bool:
    """Return True if repo-relative POSIX path matches any ignore glob."""
    if not ignore_globs:
        return False

    norm = rel_path.replace("\\", "/").lstrip("./")
    if not norm:
        return False
    basename = PurePosixPath(norm).name

    for raw_pattern in ignore_globs:
        pattern = raw_pattern.replace("\\", "/").strip()
        if not pattern:
            continue
        if pattern.endswith("/"):
            pattern = f"{pattern}**"

        if pattern.endswith("/**"):
            dir_prefix = pattern[:-3].strip("/")
            if dir_prefix and (
                norm == dir_prefix
                or norm.startswith(f"{dir_prefix}/")
                or f"/{dir_prefix}/" in norm
            ):
                return True

        if "/" not in pattern:
            if fnmatch.fnmatch(basename, pattern) or fnmatch.fnmatch(norm, pattern):
                return True
        else:
            if fnmatch.fnmatch(norm, pattern):
                return True

    return False


def _as_non_negative_float(value: Any, field_name: str) -> float:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise ConfigError(f"Config '{field_name}' must be a number.")
    num = float(value)
    if num < 0:
        raise ConfigError(f"Config '{field_name}' must be >= 0.")
    return num


def _as_positive_int(value: Any, field_name: str) -> int:
    if isinstance(value, bool) or not isinstance(value, int):
        raise ConfigError(f"Config '{field_name}' must be an integer.")
    if value <= 0:
        raise ConfigError(f"Config '{field_name}' must be >= 1.")
    return value


def load_config(
    repo_root: Path | None = None,
    *,
    config_path: Path | None = None,
) -> WhyBreakConfig:
    """Load `.whybreak.toml` from repo_root (or explicit path) merged with defaults."""
    target = config_path
    if target is None and repo_root is not None:
        candidate = repo_root / ".whybreak.toml"
        if candidate.is_file():
            target = candidate

    if target is None:
        return WhyBreakConfig()
    if not target.is_file():
        raise ConfigError(f"Config file not found: {target}")

    try:
        raw = tomllib.loads(target.read_text(encoding="utf-8"))
    except (OSError, tomllib.TOMLDecodeError) as exc:
        raise ConfigError(f"Failed to parse {target}: {exc}") from exc

    if not isinstance(raw, dict):
        raise ConfigError(f"Invalid config root in {target}")

    defaults = WhyBreakConfig()
    commits = (
        _as_positive_int(raw["commits"], "commits")
        if "commits" in raw
        else defaults.commits
    )
    top_n = (
        _as_positive_int(raw["top_n"], "top_n")
        if "top_n" in raw
        else defaults.top_n
    )

    use_default_ignores = raw.get("use_default_ignores", True)
    if not isinstance(use_default_ignores, bool):
        raise ConfigError("Config 'use_default_ignores' must be a boolean.")

    extra_raw = raw.get("ignore", raw.get("ignore_globs", []))
    if not isinstance(extra_raw, list) or not all(isinstance(x, str) for x in extra_raw):
        raise ConfigError("Config 'ignore' must be a list of glob strings.")

    base_ignores = list(DEFAULT_IGNORE_GLOBS) if use_default_ignores else []
    merged_ignores = tuple(dict.fromkeys([*base_ignores, *extra_raw]))

    weights_raw = raw.get("weights", {})
    if not isinstance(weights_raw, dict):
        raise ConfigError("Config '[weights]' must be a table.")

    dw = defaults.weights
    weights = SignalWeights(
        recency=(
            _as_non_negative_float(weights_raw["recency"], "weights.recency")
            if "recency" in weights_raw
            else dw.recency
        ),
        blast_radius=(
            _as_non_negative_float(weights_raw["blast_radius"], "weights.blast_radius")
            if "blast_radius" in weights_raw
            else dw.blast_radius
        ),
        size=(
            _as_non_negative_float(weights_raw["size"], "weights.size")
            if "size" in weights_raw
            else dw.size
        ),
        fragility=(
            _as_non_negative_float(weights_raw["fragility"], "weights.fragility")
            if "fragility" in weights_raw
            else dw.fragility
        ),
        relevance=(
            _as_non_negative_float(weights_raw["relevance"], "weights.relevance")
            if "relevance" in weights_raw
            else dw.relevance
        ),
    )

    return WhyBreakConfig(
        commits=commits,
        top_n=top_n,
        weights=weights,
        ignore_globs=merged_ignores,
    )
