"""Tests for Phase 3 --test/--error matching and weighted suspect ranking."""

from __future__ import annotations

from tests.git_helpers import TempGitRepo
from whybreak.analyzer.graph import analyze_changes
from whybreak.cli import main
from whybreak.config import SignalWeights
from whybreak.git_collector import collect_changes
from whybreak.matcher import match_impacts, parse_error_query
from whybreak.ranker import (
    rank_impacts,
    score_blast_radius,
    score_fragility,
    score_recency,
    score_size,
)


def test_signal_functions_are_normalized_and_bounded() -> None:
    from datetime import datetime, timezone

    from whybreak.models import Change, ChangeImpact

    now = datetime.now(timezone.utc)
    wt = Change("WORKING", "Working tree", "Working tree", now, 0, "a.py", added=10, is_working_tree=True)
    c1 = Change("1" * 40, "c1", "A", now, 1, "a.py", added=10)
    c5 = Change("5" * 40, "c5", "A", now, 5, "a.py", added=5000)

    assert score_recency(wt, has_working_tree=True) == 1.0
    assert score_recency(c1, has_working_tree=True) > score_recency(c5, has_working_tree=True)
    assert 0.0 <= score_recency(c5, has_working_tree=True) <= 1.0

    # 5000-line change saturates at 1.0 without dominating
    assert score_size(c5) == 1.0
    assert 0.0 < score_size(c1) < 1.0

    assert score_fragility(1) == 0.0
    assert 0.0 < score_fragility(2) < score_fragility(4) <= 1.0

    imp_no_deps = ChangeImpact(change=c1)
    imp_many_deps = ChangeImpact(change=c1, all_dependents=("x.py", "y.py", "z.py"))
    assert score_blast_radius(imp_no_deps) == 0.0
    assert 0.0 < score_blast_radius(imp_many_deps) <= 1.0


def test_default_ranking_favors_recency_blast_radius_and_fragility(
    temp_repo: TempGitRepo,
) -> None:
    temp_repo.commit(
        "Initial codebase",
        files={
            "core.py": "def calc(x):\n    return x\n",
            "leaf.py": "def unused():\n    return 0\n",
            "a.py": "from core import calc\nx = calc(1)\n",
            "b.py": "from core import calc\ny = calc(2)\n",
            "c.py": "from core import calc\nz = calc(3)\n",
        },
    )
    # Touch core.py twice to increase fragility & blast radius
    temp_repo.commit("Tweak core 1", files={"core.py": "def calc(x):\n    return x + 1\n"})
    temp_repo.commit("Tweak core 2", files={"core.py": "def calc(x):\n    return x + 2\n"})
    # Latest commit only touches leaf.py (0 dependents)
    temp_repo.commit("Tweak leaf", files={"leaf.py": "def unused():\n    return 1\n"})

    repo, changes = collect_changes(temp_repo.root, commits=10, include_root=True)
    _, impacts = analyze_changes(repo, changes, use_cache=False)
    suspects = rank_impacts(impacts)

    assert suspects[0].impact.change.file_path == "core.py"
    assert suspects[0].past_commits_touching_file == 3
    assert 0.0 <= suspects[0].score <= 1.0
    assert suspects[0].signals.blast_radius > 0.0
    assert suspects[0].signals.fragility > 0.0
    assert any("3 files" in r for r in suspects[0].reasons)

    # Custom weights emphasizing recency only should rank latest leaf.py first
    recency_only = rank_impacts(
        impacts,
        weights=SignalWeights(
            recency=1.0, blast_radius=0.0, size=0.0, fragility=0.0, relevance=0.0
        ),
    )
    assert recency_only[0].impact.change.file_path == "leaf.py"


def test_test_matching_walks_one_and_two_hops_and_isolates_test_fn(
    temp_repo: TempGitRepo,
) -> None:
    temp_repo.commit(
        "Initial app",
        files={
            "tax.py": "def compute_tax(amt):\n    return amt * 0.1\n",
            "checkout.py": "from tax import compute_tax\n\ndef submit_order(amt):\n    return amt + compute_tax(amt)\n",
            "refund.py": "def refund_order(amt):\n    return amt\n",
            "unrelated.py": "def banner():\n    return 'ok'\n",
            "tests/test_flow.py": (
                "from checkout import submit_order\n"
                "from refund import refund_order\n\n"
                "def test_payment_flow():\n"
                "    assert submit_order(10) == 11\n\n"
                "def test_refund_flow():\n"
                "    assert refund_order(5) == 5\n"
            ),
        },
    )
    # Introduce changes to 2-hop (tax.py), 1-hop (checkout.py), sibling test target (refund.py), and newer unrelated.py
    c_tax = temp_repo.commit(
        "Change tax",
        files={"tax.py": "def compute_tax(amt):\n    return amt * 0.2\n"},
    )
    c_checkout = temp_repo.commit(
        "Change checkout",
        files={
            "checkout.py": "from tax import compute_tax\n\ndef submit_order(amt):\n    return amt + compute_tax(amt) + 1\n"
        },
    )
    temp_repo.commit(
        "Change refund",
        files={"refund.py": "def refund_order(amt):\n    return amt - 1\n"},
    )
    temp_repo.write("unrelated.py", "def banner():\n    return 'changed in working tree'\n")

    repo, changes = collect_changes(temp_repo.root, commits=10)
    graph, impacts = analyze_changes(repo, changes, use_cache=False)
    matches = match_impacts(
        impacts,
        graph,
        test_name="tests/test_flow.py::test_payment_flow",
        repo_root=repo.root,
    )
    suspects = rank_impacts(impacts, matches, relevance_active=True)

    # checkout.py (1-hop symbol) should rank #1 ahead of newer working-tree unrelated.py
    assert suspects[0].impact.change.commit_hash == c_checkout
    assert suspects[0].match.matched_test_hops == 1
    assert suspects[0].signals.relevance == 1.0

    # tax.py (2-hop) should outrank refund.py (referenced only by sibling test_refund_flow)
    tax_suspect = next(s for s in suspects if s.impact.change.commit_hash == c_tax)
    refund_suspect = next(
        s for s in suspects if s.impact.change.file_path == "refund.py"
    )
    assert tax_suspect.match.matched_test_hops == 2
    assert tax_suspect.signals.relevance > refund_suspect.signals.relevance
    assert refund_suspect.signals.relevance == 0.0


def test_error_matching_supports_stack_traces_and_keywords(
    temp_repo: TempGitRepo,
) -> None:
    temp_repo.commit(
        "Init",
        files={
            "billing/orders.py": (
                "class OrderService:\n"
                "    def process_order(self, qty):\n"
                "        return 100 / qty\n"
            ),
            "ui/views.py": "def home():\n    return 'hi'\n",
        },
    )
    culprit = temp_repo.commit(
        "Divide by zero bug",
        files={
            "billing/orders.py": (
                "class OrderService:\n"
                "    def process_order(self, qty):\n"
                "        qty = 0\n"
                "        return 100 / qty\n"
            ),
        },
    )
    # Newer unrelated edits should not bury the stack-trace culprit
    temp_repo.commit("Update view", files={"ui/views.py": "def home():\n    return 'hello'\n"})
    temp_repo.write("ui/views.py", "def home():\n    return 'working'\n")

    traceback_text = (
        "Traceback (most recent call last):\n"
        f'  File "{temp_repo.root / "billing" / "orders.py"}", line 4, in process_order\n'
        "    return 100 / qty\n"
        "ZeroDivisionError: division by zero"
    )

    repo, changes = collect_changes(temp_repo.root, commits=10)
    graph, impacts = analyze_changes(repo, changes, use_cache=False)
    matches = match_impacts(
        impacts, graph, error_text=traceback_text, repo_root=repo.root
    )
    suspects = rank_impacts(impacts, matches, relevance_active=True)

    assert suspects[0].impact.change.commit_hash == culprit
    assert suspects[0].signals.relevance == 1.0
    assert any("billing/orders.py:4" in f for f in suspects[0].match.matched_stack_frames)

    # Keyword-only query (no file path/line numbers)
    kw_matches = match_impacts(
        impacts,
        graph,
        error_text="Error inside OrderService.process_order",
        repo_root=repo.root,
    )
    kw_suspects = rank_impacts(impacts, kw_matches, relevance_active=True)
    assert kw_suspects[0].impact.change.commit_hash == culprit
    assert kw_suspects[0].signals.relevance > 0.5


def test_parse_error_query_extracts_js_and_java_frames() -> None:
    js_err = "TypeError: boom\n    at checkout (src/pay.ts:42:9)"
    js_q = parse_error_query(js_err)
    assert any(f.raw_path == "src/pay.ts" and f.line == 42 for f in js_q.frames)

    java_err = "NullPointerException\n\tat com.app.OrderService.process(OrderService.java:88)"
    java_q = parse_error_query(java_err)
    assert any(
        f.raw_path.endswith("OrderService.java") and f.line == 88 and f.func_name == "process"
        for f in java_q.frames
    )

    unquoted_py = "File src/pkg/mod.py, line 14, in compute"
    py_q = parse_error_query(unquoted_py)
    assert any(
        f.raw_path == "src/pkg/mod.py" and f.line == 14 and f.func_name == "compute"
        for f in py_q.frames
    )

    pytest_tb = "src/billing/orders.py:22: in process_order\nE   ZeroDivisionError: division by zero"
    pytest_q = parse_error_query(pytest_tb)
    assert any(
        f.raw_path == "src/billing/orders.py" and f.line == 22 and f.func_name == "process_order"
        for f in pytest_q.frames
    )

    win_and_ansi = (
        "\x1b[31msrc\\calc.py:2: ZeroDivisionError\x1b[0m\n"
        r'File "C:\env\Lib\site-packages\_pytest\runner.py", line 99, in runtestprotocol' "\n"
        r'File "C:\repo\.venv\lib\site-packages\pluggy\_hooks.py", line 12, in __call__' "\n"
    )
    win_q = parse_error_query(win_and_ansi)
    assert len(win_q.frames) == 1
    assert win_q.frames[0].raw_path == "src/calc.py"
    assert win_q.frames[0].line == 2
    assert all("site-packages" not in f.raw_path for f in win_q.frames)
    assert "runner" not in win_q.keywords
    assert "pluggy" not in win_q.keywords


def test_local_inner_def_in_test_does_not_match_other_tests(
    temp_repo: TempGitRepo,
) -> None:
    temp_repo.commit(
        "Init",
        files={
            "app/core.py": "def run_core():\n    return 1\n",
            "tests/test_a.py": (
                "from app.core import run_core\n\n"
                "def test_a():\n"
                "    def cli():\n"
                "        return run_core()\n"
                "    assert cli() == 1\n"
            ),
            "tests/test_b.py": (
                "def test_b():\n"
                "    def cli():\n"
                "        return 2\n"
                "    assert cli() == 2\n"
            ),
        },
    )
    temp_repo.commit("Edit core", files={"app/core.py": "def run_core():\n    return 99\n"})
    temp_repo.commit(
        "Edit test_b",
        files={"tests/test_b.py": "def test_b():\n    def cli():\n        return 3\n    assert cli() == 3\n"},
    )

    repo, changes = collect_changes(temp_repo.root, commits=10)
    graph, impacts = analyze_changes(repo, changes, use_cache=False)
    matches = match_impacts(
        impacts, graph, test_name="tests/test_a.py::test_a", repo_root=repo.root
    )
    suspects = rank_impacts(impacts, matches, relevance_active=True)

    assert suspects[0].impact.change.file_path == "app/core.py"
    test_b_suspect = next(s for s in suspects if s.impact.change.file_path == "tests/test_b.py")
    assert test_b_suspect.signals.relevance == 0.0


def test_cli_with_test_and_error_flags(temp_repo: TempGitRepo, capsys) -> None:
    temp_repo.commit(
        "Init",
        files={
            "orders.py": "def process_order(x):\n    return x\n",
            "other.py": "def noop():\n    return 1\n",
            "test_orders.py": "from orders import process_order\n\ndef test_pay():\n    assert process_order(1) == 1\n",
        },
    )
    temp_repo.commit("Break orders", files={"orders.py": "def process_order(x):\n    return x / 0\n"})
    temp_repo.write("other.py", "def noop():\n    return 2\n")

    exit_code = main(
        [
            "--repo",
            str(temp_repo.root),
            "--test",
            "test_pay",
            "--error",
            'File "orders.py", line 2, in process_order',
            "--no-color",
            "--no-cache",
        ]
    )
    captured = capsys.readouterr()

    assert exit_code == 0
    assert "whybreak" in captured.out
    assert "orders.py" in captured.out
    assert "Inspect:" in captured.out

