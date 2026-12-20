"""Tests for Phase 4 terminal and JSON reporting."""

from __future__ import annotations

import json
import subprocess
import sys

from tests.git_helpers import TempGitRepo
from whybreak.cli import main
from whybreak.report import build_inspect_commands


def test_build_inspect_commands_handles_working_tree_commits_and_spaces() -> None:
    from datetime import datetime, timezone

    from whybreak.models import Change

    now = datetime.now(timezone.utc)
    committed = Change(
        commit_hash="abcdef1234567890" * 2 + "abcdef12",
        commit_message="Fix bug",
        author="Alice",
        timestamp=now,
        commit_index=1,
        file_path="dir with space/orders.py",
    )
    assert build_inspect_commands(committed) == (
        'git show abcdef1 -- "dir with space/orders.py"',
    )

    wt_mod = Change(
        commit_hash="WORKING",
        commit_message="Working tree",
        author="Working tree",
        timestamp=now,
        commit_index=0,
        file_path="orders.py",
        status="M",
        is_working_tree=True,
    )
    assert build_inspect_commands(wt_mod) == ("git diff HEAD -- orders.py",)

    wt_untracked = Change(
        commit_hash="WORKING",
        commit_message="Working tree",
        author="Working tree",
        timestamp=now,
        commit_index=0,
        file_path="new.py",
        status="U",
        is_working_tree=True,
    )
    assert build_inspect_commands(wt_untracked) == ("git status -- new.py",)


def test_terminal_report_shows_top_suspects_reasons_and_commands(
    temp_repo: TempGitRepo,
    capsys,
) -> None:
    temp_repo.commit(
        "Init",
        files={
            "orders.py": "def process_order(x):\n    return x\n",
            "api.py": "from orders import process_order\n\ndef handle():\n    return process_order(1)\n",
            "worker.py": "from orders import process_order\n\ndef job():\n    return process_order(2)\n",
        },
    )
    c2 = temp_repo.commit(
        "Break tax math",
        files={"orders.py": "def process_order(x):\n    return x * 2\n"},
        author="Alice <alice@example.com>",
    )
    temp_repo.write("api.py", "from orders import process_order\n\ndef handle():\n    return process_order(99)\n")

    exit_top2 = main(["--repo", str(temp_repo.root), "--top", "2", "--include-root", "--no-cache"])
    out_top2 = capsys.readouterr().out
    assert exit_top2 == 0
    assert "#1" in out_top2
    assert "#2" in out_top2
    assert "#3" not in out_top2

    exit_code = main(["--repo", str(temp_repo.root), "--top", "3", "--include-root", "--no-cache"])
    captured = capsys.readouterr()

    assert exit_code == 0
    assert "#1" in captured.out
    assert "#2" in captured.out
    assert "#3" in captured.out
    assert "Why:" in captured.out
    assert "Symbols:" in captured.out
    assert "Affects:" in captured.out
    assert "Signals:" in captured.out
    assert "files)" in captured.out
    assert "lines)" in captured.out
    assert "edits)" in captured.out
    assert f"git show {c2[:7]} -- orders.py" in captured.out
    assert "git diff HEAD -- api.py" in captured.out


def test_json_report_schema_and_empty_repo(temp_repo: TempGitRepo, capsys) -> None:
    # Empty repo still returns valid JSON
    exit_empty = main(["--repo", str(temp_repo.root), "--json"])
    out_empty = capsys.readouterr().out
    assert exit_empty == 0
    empty_payload = json.loads(out_empty)
    assert empty_payload["suspects"] == []
    assert empty_payload["total_changes_analyzed"] == 0

    temp_repo.commit(
        "Init",
        files={
            "orders.py": "def process_order(x):\n    return x\n",
            "api.py": "from orders import process_order\n\ndef call():\n    return process_order(1)\n",
        },
    )
    c2 = temp_repo.commit(
        "Modify orders",
        files={"orders.py": "def process_order(x):\n    return x + 1\n"},
    )

    exit_code = main(
        [
            "--repo",
            str(temp_repo.root),
            "--test",
            "api.py",
            "--top",
            "3",
            "--json",
            "--no-cache",
        ]
    )
    captured = capsys.readouterr()
    assert exit_code == 0

    payload = json.loads(captured.out)
    assert payload["query"]["test"] == "api.py"
    assert payload["query"]["top_n"] == 3
    assert payload["total_changes_analyzed"] == 1
    assert len(payload["suspects"]) == 1

    top = payload["suspects"][0]
    assert top["rank"] == 1
    assert 0.0 <= top["score"] <= 1.0
    assert top["commit"]["hash"] == c2
    assert top["file"]["path"] == "orders.py"
    assert top["symbols"][0]["name"] == "process_order"
    assert "api.py" in top["dependents"]["all_dependents"]
    assert "recency" in top["signals"]
    assert top["inspect_commands"] == [f"git show {c2[:7]} -- orders.py"]


def test_non_tty_subprocess_has_no_ansi_escape_codes(temp_repo: TempGitRepo) -> None:
    temp_repo.commit("Init", files={"app.py": "def run():\n    return 1\n"})
    temp_repo.write("app.py", "def run():\n    return 2\n")

    proc = subprocess.run(
        [sys.executable, "-m", "whybreak.cli", "--repo", str(temp_repo.root), "--no-cache"],
        text=True,
        capture_output=True,
        check=True,
    )
    assert "\x1b[" not in proc.stdout
    assert "app.py" in proc.stdout
    assert "git diff HEAD -- app.py" in proc.stdout


def test_invalid_top_flag_exits_with_code_2(temp_repo: TempGitRepo, capsys) -> None:
    exit_code = main(["--repo", str(temp_repo.root), "--top", "0"])
    captured = capsys.readouterr()
    assert exit_code == 2
    assert "--top must be >= 1" in captured.out


def test_no_relevance_match_note_in_terminal_and_json(
    temp_repo: TempGitRepo,
    capsys,
) -> None:
    temp_repo.commit("Init", files={"app.py": "def run():\n    return 1\n"})

    exit_term = main(
        [
            "--repo",
            str(temp_repo.root),
            "--error",
            "ZeroDivisionError: division by zero",
            "--no-cache",
        ]
    )
    term_out = capsys.readouterr().out
    assert exit_term == 0
    assert "no --test/--error matches found; showing default ranking." in term_out

    exit_json = main(
        [
            "--repo",
            str(temp_repo.root),
            "--test",
            "test_does_not_exist",
            "--json",
            "--no-cache",
        ]
    )
    payload = json.loads(capsys.readouterr().out)
    assert exit_json == 0
    assert payload["relevance_matched"] is False
    assert "no --test/--error matches found" in payload["note"]


def test_error_reads_from_stdin_and_at_file_only(
    temp_repo: TempGitRepo,
    tmp_path,
    monkeypatch,
    capsys,
) -> None:
    import io

    temp_repo.commit(
        "Init",
        files={
            "billing/orders.py": "def process_order(x):\n    return 10 / x\n",
            "runner.py": "def exec_suite():\n    return 1\n",
            "other.py": "def noop():\n    return 1\n",
        },
    )
    culprit = temp_repo.commit(
        "Break process_order",
        files={"billing/orders.py": "def process_order(x):\n    x = 0\n    return 10 / x\n"},
    )
    temp_repo.commit("Touch runner", files={"runner.py": "def exec_suite():\n    return 2\n"})
    temp_repo.write("other.py", "def noop():\n    return 2\n")

    pytest_output = (
        "\x1b[1m============================= test session starts =============================\x1b[0m\n"
        r"C:\site\Lib\site-packages\_pytest\runner.py:341: in pytest_runtest_protocol" "\n"
        "\x1b[31mbilling\\orders.py:3: ZeroDivisionError\x1b[0m\n"
        "E   ZeroDivisionError: division by zero\n"
    )

    # 1. --error - via piped stdin (non-TTY, with ANSI codes, Windows slashes, and site-packages frame)
    fake_stdin = io.StringIO(pytest_output)
    fake_stdin.isatty = lambda: False  # type: ignore[method-assign]
    monkeypatch.setattr("sys.stdin", fake_stdin)
    exit_stdin = main(
        ["--repo", str(temp_repo.root), "--error", "-", "--json", "--no-cache"]
    )
    payload_stdin = json.loads(capsys.readouterr().out)
    assert exit_stdin == 0
    assert payload_stdin["suspects"][0]["commit"]["hash"] == culprit

    # 2. --error @<file_path> reads file; bare filename matching a file on disk is treated as literal text
    err_file = tmp_path / "pytest_err.log"
    err_file.write_text(pytest_output, encoding="utf-8")
    exit_at = main(
        ["--repo", str(temp_repo.root), "--error", f"@{err_file}", "--json", "--no-cache"]
    )
    payload_at = json.loads(capsys.readouterr().out)
    assert exit_at == 0
    assert payload_at["suspects"][0]["commit"]["hash"] == culprit

    # Literal string matching an existing file path must NOT read that file
    monkeypatch.chdir(temp_repo.root)
    exit_literal = main(["--error", "other.py", "--json", "--no-cache"])
    payload_literal = json.loads(capsys.readouterr().out)
    assert exit_literal == 0
    assert payload_literal["query"]["error"] == "other.py"

    # 3. --error - on a TTY stdin prints a one-line hint instead of blocking
    tty_stdin = io.StringIO("")
    tty_stdin.isatty = lambda: True  # type: ignore[method-assign]
    monkeypatch.setattr("sys.stdin", tty_stdin)
    assert main(["--repo", str(temp_repo.root), "--error", "-"]) == 2
    assert "expects piped or redirected stdin" in capsys.readouterr().out

    # 4. Empty piped stdin and missing @file exit cleanly with code 2
    empty_pipe = io.StringIO("   \n")
    empty_pipe.isatty = lambda: False  # type: ignore[method-assign]
    monkeypatch.setattr("sys.stdin", empty_pipe)
    assert main(["--repo", str(temp_repo.root), "--error", "-"]) == 2
    assert "empty input" in capsys.readouterr().out

    assert main(["--repo", str(temp_repo.root), "--error", f"@{tmp_path / 'missing.log'}"]) == 2
    assert "file not found" in capsys.readouterr().out


def test_error_stdin_decodes_utf8_bytes_under_cp1252_locale(
    temp_repo: TempGitRepo,
    monkeypatch,
    capsys,
) -> None:
    import io

    temp_repo.commit(
        "Init",
        files={"billing/orders.py": "def process_order(x):\n    return 10 / x\n"},
    )
    culprit = temp_repo.commit(
        "Break order",
        files={"billing/orders.py": "def process_order(x):\n    return 10 / 0\n"},
    )

    # UTF-8 'Á' (0xC3 0x81) fails under cp1252 ('charmap' codec can't decode byte 0x81)
    # when sys.stdin.read() is called directly, plus a stray invalid UTF-8 byte 0xFF.
    raw_bytes = (
        "Á unicode failure — billing/orders.py:2: ZeroDivisionError\n".encode("utf-8")
        + b"bad-byte: \xff\n"
    )
    cp1252_stdin = io.TextIOWrapper(io.BytesIO(raw_bytes), encoding="cp1252")
    monkeypatch.setattr("sys.stdin", cp1252_stdin)

    exit_code = main(
        ["--repo", str(temp_repo.root), "--error", "-", "--json", "--no-cache"]
    )
    payload = json.loads(capsys.readouterr().out)
    assert exit_code == 0
    assert payload["suspects"][0]["commit"]["hash"] == culprit
    assert "Á unicode failure" in payload["query"]["error"]


def test_square_brackets_in_user_text_do_not_crash_report(
    temp_repo: TempGitRepo,
    tmp_path,
    capsys,
) -> None:
    temp_repo.commit(
        "[WIP] [/init] commit",
        files={
            "pages/[id].py": "def render():\n    return 1\n",
        },
    )
    temp_repo.commit(
        "Update [/x] handler",
        files={"pages/[id].py": "def render():\n    return 2\n"},
        author="Dev [core] <dev@example.com>",
    )

    exit_code = main(
        [
            "--repo",
            str(temp_repo.root),
            "--test",
            "test_foo[/bar]",
            "--error",
            "E   [/x] failed in pages/[id].py:2",
            "--no-cache",
        ]
    )
    out = capsys.readouterr().out
    assert exit_code == 0
    assert "[/x]" in out
    assert "pages/[id].py" in out

    # Also test Rich Console with markup enabled (TTY-style) directly
    from rich.console import Console
    from whybreak.cli import run_pipeline
    from whybreak.report import render_terminal_report

    root, total, _, _, suspects = run_pipeline(
        repo_path=temp_repo.root,
        test_name="test_foo[/bar]",
        error_text="E   [/x] failed",
        use_cache=False,
    )
    tty_console = Console(force_terminal=True, width=120, record=True)
    render_terminal_report(
        suspects,
        repo_root=root,
        total_changes=total,
        console=tty_console,
        test_name="test_foo[/bar]",
        error_text="E   [/x] failed",
        relevance_active=True,
    )
    exported = tty_console.export_text()
    assert "[/x]" in exported
    assert "pages/[id].py" in exported

    # Error path containing [bad] must not raise MarkupError either
    assert main(["--repo", str(temp_repo.root), "--error", f"@{tmp_path / '[bad].log'}"]) == 2
    assert "[bad]" in capsys.readouterr().out


def test_json_truncates_large_query_error(
    temp_repo: TempGitRepo,
    capsys,
) -> None:
    temp_repo.commit("Init", files={"app.py": "def run():\n    return 1\n"})
    huge_error = "E   " + ("x" * 3500)

    exit_code = main(
        ["--repo", str(temp_repo.root), "--error", huge_error, "--json", "--no-cache"]
    )
    payload = json.loads(capsys.readouterr().out)
    assert exit_code == 0
    assert payload["query"]["error"].endswith("... [truncated]")
    assert len(payload["query"]["error"]) <= 2020


def test_since_uses_default_commit_cap_unless_commits_passed(
    temp_repo: TempGitRepo,
) -> None:
    from whybreak.cli import DEFAULT_SINCE_COMMIT_LIMIT, run_pipeline

    h1 = temp_repo.commit("Init", files={"a.py": "x = 1\n"})
    temp_repo.commit("Second", files={"a.py": "x = 2\n"})

    _, _, commit_limit, _, _ = run_pipeline(repo_path=temp_repo.root, since=h1, use_cache=False)
    assert commit_limit == DEFAULT_SINCE_COMMIT_LIMIT

    _, _, explicit_limit, _, _ = run_pipeline(
        repo_path=temp_repo.root, since=h1, commits=5, use_cache=False
    )
    assert explicit_limit == 5

