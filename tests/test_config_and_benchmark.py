"""Tests for Phase 5 config, default ignores, bug-injection benchmark, and timing."""

from __future__ import annotations

import time

import pytest

from benchmarks.bug_injection import run_benchmark
from tests.git_helpers import TempGitRepo
from whybreak.cli import main, run_pipeline
from whybreak.config import ConfigError, load_config, should_ignore_path


def test_should_ignore_path_matches_defaults_and_custom_globs() -> None:
    from whybreak.config import DEFAULT_IGNORE_GLOBS

    assert should_ignore_path("poetry.lock", DEFAULT_IGNORE_GLOBS) is True
    assert should_ignore_path("frontend/package-lock.json", DEFAULT_IGNORE_GLOBS) is True
    assert should_ignore_path("dist/bundle.js", DEFAULT_IGNORE_GLOBS) is True
    assert should_ignore_path("web/node_modules/pkg/index.js", DEFAULT_IGNORE_GLOBS) is True
    assert should_ignore_path("static/app.min.js", DEFAULT_IGNORE_GLOBS) is True
    assert should_ignore_path("whybreak/cli.py", DEFAULT_IGNORE_GLOBS) is False


def test_load_whybreak_toml_and_validation(temp_repo: TempGitRepo, capsys) -> None:
    temp_repo.write(
        ".whybreak.toml",
        """\
commits = 7
top_n = 3
ignore = ["generated/**", "*.snap"]

[weights]
recency = 0.5
blast_radius = 0.4
size = 0.05
fragility = 0.05
relevance = 0.8
""",
    )
    cfg = load_config(temp_repo.root)
    assert cfg.commits == 7
    assert cfg.top_n == 3
    assert cfg.weights.recency == 0.5
    assert cfg.weights.relevance == 0.8
    assert should_ignore_path("generated/schema.py", cfg.ignore_globs) is True
    assert should_ignore_path("tests/snap1.snap", cfg.ignore_globs) is True
    assert should_ignore_path("poetry.lock", cfg.ignore_globs) is True

    # Invalid TOML exits with code 2 via CLI
    bad_toml = temp_repo.root / "bad.toml"
    bad_toml.write_text("commits = 'not_an_int'\n", encoding="utf-8")
    with pytest.raises(ConfigError):
        load_config(config_path=bad_toml)

    exit_code = main(["--repo", str(temp_repo.root), "--config", str(bad_toml)])
    captured = capsys.readouterr()
    assert exit_code == 2
    assert "Config error:" in captured.out


def test_default_ignores_exclude_lockfiles_and_dist_in_cli(
    temp_repo: TempGitRepo,
    capsys,
) -> None:
    temp_repo.commit(
        "Init",
        files={
            "app.py": "def run():\n    return 1\n",
            "poetry.lock": "pkg = 1\n",
            "dist/out.js": "var a = 1;\n",
        },
    )
    temp_repo.commit(
        "Update code and lockfile",
        files={
            "app.py": "def run():\n    return 2\n",
            "poetry.lock": "\n".join(f"pkg-{i} = 1" for i in range(500)),
            "dist/out.js": "var a = 2;\n",
        },
    )

    exit_code = main(["--repo", str(temp_repo.root), "--no-cache"])
    out = capsys.readouterr().out
    assert exit_code == 0
    assert "app.py" in out
    assert "poetry.lock" not in out
    assert "dist/out.js" not in out


def test_bug_injection_benchmark_meets_top3_criterion() -> None:
    results = run_benchmark()
    assert len(results) == 12
    top1_count = sum(1 for r in results if r.top_1)
    top3_count = sum(1 for r in results if r.top_3)
    assert top3_count >= 10, f"Expected >=10/12 in top 3, got {top3_count}/12: {results}"
    assert top1_count >= 8, f"Expected >=8/12 at #1, got {top1_count}/12: {results}"


def test_timing_check_on_100_file_repo(temp_repo: TempGitRepo) -> None:
    files: dict[str, str] = {"pkg/__init__.py": ""}
    for i in range(100):
        dep = f"from pkg.mod_{(i - 1) % 100} import fn_{(i - 1) % 100}\n" if i > 0 else ""
        call = f"fn_{(i - 1) % 100}(x)" if i > 0 else "x"
        files[f"pkg/mod_{i}.py"] = f"{dep}def fn_{i}(x):\n    return {call} + {i}\n"
    temp_repo.commit("Initial 100-file repo", files=files)

    for j in range(10):
        temp_repo.commit(
            f"Edit module {j}",
            files={f"pkg/mod_{j}.py": f"def fn_{j}(x):\n    return x + {j + 100}\n"},
        )
    temp_repo.write("pkg/mod_0.py", "def fn_0(x):\n    return x + 999\n")

    t0 = time.perf_counter()
    _, total, _, _, suspects_cold = run_pipeline(
        repo_path=temp_repo.root, use_cache=True
    )
    cold_secs = time.perf_counter() - t0

    t1 = time.perf_counter()
    _, _, _, _, suspects_warm = run_pipeline(
        repo_path=temp_repo.root, use_cache=True
    )
    warm_secs = time.perf_counter() - t1

    assert total > 0
    assert len(suspects_cold) > 0
    assert [s.impact.change.file_path for s in suspects_cold] == [
        s.impact.change.file_path for s in suspects_warm
    ]
    # Well within the 5-10 second MVP target
    assert cold_secs < 5.0
    assert warm_secs < 5.0

