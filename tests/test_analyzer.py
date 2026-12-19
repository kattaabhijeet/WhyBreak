"""Tests for Phase 2 static analysis, caching, dependency graph, and impact mapping."""

from __future__ import annotations

import json
from pathlib import Path

from tests.git_helpers import TempGitRepo
from whybreak.analyzer import cache as cache_mod
from whybreak.analyzer import map_ranges_to_symbols
from whybreak.analyzer.cache import ANALYZER_VERSION, FactCache, git_blob_hash
from whybreak.analyzer.generic import analyze_generic
from whybreak.analyzer.graph import analyze_changes, build_dependency_graph
from whybreak.analyzer.python_ast import analyze_python
from whybreak.cli import main
from whybreak.git_collector import collect_changes, discover_repo
from whybreak.models import LineRange


def test_python_ast_extracts_imports_nested_defs_and_refs() -> None:
    source = """\
import os
from pkg.sub import helper
from . import local_mod

@decorator_fn
class OrderService:
    rate = 0.1

    async def process_order(self, order_id: int) -> int:
        def inner_check(val):
            return helper(val)

        return inner_check(self.compute(order_id))
"""
    facts = analyze_python("billing/orders.py", source)
    assert facts.parse_ok is True
    assert facts.language == "python"
    assert len(facts.imports) == 3
    assert facts.imports[1].module == "pkg.sub"
    assert facts.imports[1].names == ("helper",)
    assert facts.imports[2].level == 1

    by_qual = {s.qualname: s for s in facts.symbols}
    assert set(by_qual) == {
        "OrderService",
        "OrderService.process_order",
        "OrderService.process_order.inner_check",
    }
    assert by_qual["OrderService"].kind == "class"
    assert by_qual["OrderService"].start_line == 5  # includes @decorator_fn
    assert by_qual["OrderService.process_order"].kind == "method"
    assert by_qual["OrderService.process_order.inner_check"].kind == "function"

    for expected_ref in ("decorator_fn", "helper", "inner_check", "compute", "order_id"):
        assert expected_ref in facts.references


def test_python_syntax_error_marks_parse_ok_false() -> None:
    facts = analyze_python("broken.py", "def bad(:\n    pass\n")
    assert facts.parse_ok is False
    assert facts.symbols == ()


def test_map_ranges_prefers_innermost_symbol() -> None:
    source = """\
class Service:
    tax = 1

    def run(self):
        return self.tax + 1
"""
    facts = analyze_python("svc.py", source)
    # Line 5 is inside Service.run -> only Service.run should be reported
    inside_method = map_ranges_to_symbols(facts.symbols, (LineRange(5, 1),))
    assert [s.qualname for s in inside_method] == ["Service.run"]

    # Line 2 is class-level attribute outside any method -> Service
    class_attr = map_ranges_to_symbols(facts.symbols, (LineRange(2, 1),))
    assert [s.qualname for s in class_attr] == ["Service"]

    # Pure deletion inside run
    deletion_inside = map_ranges_to_symbols(facts.symbols, (LineRange(5, 0),))
    assert [s.qualname for s in deletion_inside] == ["Service.run"]


def test_python_import_resolution_and_reverse_graph(temp_repo: TempGitRepo) -> None:
    temp_repo.commit(
        "Initial package",
        files={
            "app/__init__.py": "",
            "app/core.py": "def process_order():\n    return 1\n",
            "app/sub/__init__.py": "",
            "app/sub/caller.py": "from ..core import process_order\n\ndef handle():\n    return process_order()\n",
            "app/other.py": "import app.core\n",
            "tests/test_core.py": "from app import core\n\ndef test_ok():\n    assert core.process_order() == 1\n",
        },
    )

    repo = discover_repo(temp_repo.root)
    graph = build_dependency_graph(repo)

    assert graph.dependents_for_file("app/core.py") == (
        "app/other.py",
        "app/sub/caller.py",
        "tests/test_core.py",
    )
    assert graph.dependents_for_symbol("process_order", exclude_file="app/core.py") == (
        "app/sub/caller.py",
        "tests/test_core.py",
    )


def test_historical_blob_mapping_with_shifted_lines_and_removed_symbol(
    temp_repo: TempGitRepo,
) -> None:
    temp_repo.commit(
        "Initial",
        files={
            "calc.py": (
                "def keep_fn(x):\n"
                "    return x + 1\n\n"
                "def old_fn(x):\n"
                "    return x * 2\n"
            ),
            "consumer.py": "from calc import keep_fn\n\ndef run():\n    return keep_fn(3)\n",
        },
    )
    # Commit 2 modifies keep_fn at lines 1-2
    c2 = temp_repo.commit(
        "Modify keep_fn",
        files={
            "calc.py": (
                "def keep_fn(x):\n"
                "    return x + 10\n\n"
                "def old_fn(x):\n"
                "    return x * 2\n"
            ),
        },
    )
    # Commit 3 shifts keep_fn down by 6 lines AND replaces old_fn
    c3 = temp_repo.commit(
        "Shift lines and rename old_fn",
        files={
            "calc.py": (
                "# banner 1\n# banner 2\n# banner 3\n# banner 4\n# banner 5\n# banner 6\n"
                "def keep_fn(x):\n"
                "    return x + 10\n\n"
                "def new_fn(x):\n"
                "    return x * 3\n"
            ),
        },
    )
    # Commit 4 modifies old_fn in an earlier branch? Actually let's test old_fn edit before removal:
    # Let's make an edit to old_fn BEFORE commit 3 by testing a clean sequence:
    repo, changes = collect_changes(temp_repo.root, commits=5)
    _, impacts = analyze_changes(repo, changes)

    c2_calc = next(
        imp for imp in impacts if imp.change.commit_hash == c2 and imp.change.file_path == "calc.py"
    )
    # Even though keep_fn shifted to line 7 in HEAD, commit c2 edited line 2 in c2's blob -> keep_fn!
    assert [cs.symbol.name for cs in c2_calc.changed_symbols] == ["keep_fn"]
    assert c2_calc.changed_symbols[0].exists_in_current is True
    assert "consumer.py" in c2_calc.all_dependents

    # Commit 3 was a fresh commit touching banner + new_fn; verify c3 also resolved accurately
    c3_calc = next(
        imp for imp in impacts if imp.change.commit_hash == c3 and imp.change.file_path == "calc.py"
    )
    assert [cs.symbol.name for cs in c3_calc.changed_symbols] == ["new_fn"]


def test_removed_symbol_and_unparsable_blob_fall_back_to_file_level(
    temp_repo: TempGitRepo,
) -> None:
    temp_repo.commit(
        "Init",
        files={
            "mod.py": "def legacy():\n    return 1\n",
            "caller.py": "import mod\n",
        },
    )
    c_edit_legacy = temp_repo.commit(
        "Change legacy",
        files={"mod.py": "def legacy():\n    return 2\n"},
    )
    c_syntax_err = temp_repo.commit(
        "Temporary syntax error",
        files={"mod.py": "def legacy(:\n    return 2\n"},
    )
    temp_repo.commit(
        "Rename legacy to modern",
        files={"mod.py": "def modern():\n    return 2\n"},
    )

    repo, changes = collect_changes(temp_repo.root, commits=5)
    _, impacts = analyze_changes(repo, changes)

    imp_legacy = next(
        i for i in impacts if i.change.commit_hash == c_edit_legacy and i.change.file_path == "mod.py"
    )
    assert len(imp_legacy.changed_symbols) == 1
    assert imp_legacy.changed_symbols[0].symbol.name == "legacy"
    assert imp_legacy.changed_symbols[0].exists_in_current is False
    assert imp_legacy.changed_symbols[0].note == "since removed/renamed"
    assert imp_legacy.used_file_fallback is True
    assert imp_legacy.file_dependents == ("caller.py",)
    assert "caller.py" in imp_legacy.all_dependents

    imp_broken = next(
        i for i in impacts if i.change.commit_hash == c_syntax_err and i.change.file_path == "mod.py"
    )
    assert imp_broken.changed_symbols == ()
    assert imp_broken.used_file_fallback is True
    assert imp_broken.all_dependents == ("caller.py",)


def test_generic_js_ts_and_java_analysis(temp_repo: TempGitRepo) -> None:
    temp_repo.commit(
        "JS and Java files",
        files={
            "src/tax.ts": "export function calcTax(amount: number): number {\n  return amount * 0.1;\n}\n",
            "src/checkout.ts": "import { calcTax } from './tax';\n\nexport const pay = (x: number) => {\n  return calcTax(x);\n};\n",
            "src/main/java/com/app/Billing.java": "package com.app;\npublic class Billing {\n    public int charge() { return 1; }\n}\n",
            "src/main/java/com/app/Api.java": "package com.app;\nimport com.app.Billing;\npublic class Api {\n    public void handle() { new Billing().charge(); }\n}\n",
        },
    )
    temp_repo.write(
        "src/tax.ts",
        "export function calcTax(amount: number): number {\n  return amount * 0.2;\n}\n",
    )

    js_facts = analyze_generic("src/tax.ts", "export function calcTax(x) {\n return x;\n}\n")
    assert js_facts.symbols[0].name == "calcTax"

    repo, changes = collect_changes(temp_repo.root, include_root=True)
    _, impacts = analyze_changes(repo, changes)
    wt_tax = next(
        i for i in impacts if i.change.is_working_tree and i.change.file_path == "src/tax.ts"
    )
    assert [cs.symbol.name for cs in wt_tax.changed_symbols] == ["calcTax"]
    assert "src/checkout.ts" in wt_tax.all_dependents

    billing_commit = next(
        i
        for i in impacts
        if not i.change.is_working_tree and i.change.file_path.endswith("Billing.java")
    )
    assert "src/main/java/com/app/Api.java" in billing_commit.all_dependents


def test_fact_cache_hits_corruption_version_and_xdg_fallback(
    temp_repo: TempGitRepo,
    tmp_path: Path,
    monkeypatch,
) -> None:
    temp_repo.commit("Init", files={"a.py": "def fn():\n    return 1\n"})
    repo = discover_repo(temp_repo.root)
    raw = (temp_repo.root / "a.py").read_bytes()
    oid = git_blob_hash(raw)

    # Primary cache under .git/whybreak/
    cache = FactCache(repo.git_dir, enabled=True)
    assert cache.cache_dir == repo.git_dir / "whybreak"
    facts = analyze_python("a.py", raw.decode("utf-8"))
    cache.put(oid, facts)

    cache_file = cache.cache_dir / f"{ANALYZER_VERSION}_{oid}.json"
    assert cache_file.is_file()
    payload = json.loads(cache_file.read_text(encoding="utf-8"))
    assert payload["version"] == ANALYZER_VERSION
    assert payload["blob_hash"] == oid
    assert cache.get(oid, file_path="a.py", expected_language="python") is not None

    # Version mismatch invalidates cache
    monkeypatch.setattr(cache_mod, "ANALYZER_VERSION", "999")
    assert cache.get(oid, file_path="a.py", expected_language="python") is None
    monkeypatch.setattr(cache_mod, "ANALYZER_VERSION", ANALYZER_VERSION)

    # Corrupt JSON is silently ignored and re-parsed cleanly by analyze_changes
    cache_file.write_text("{not valid json", encoding="utf-8")
    assert cache.get(oid, file_path="a.py", expected_language="python") is None

    _, changes = collect_changes(temp_repo.root)
    _, impacts = analyze_changes(repo, changes, use_cache=True)
    assert len(impacts) == 1
    # Cache should have been healed on re-parse
    assert cache.get(oid, file_path="a.py", expected_language="python") is not None

    # --no-cache writes nothing
    no_cache_dir = tmp_path / "should_not_exist"
    disabled = FactCache(cache_dir=no_cache_dir, enabled=False)
    disabled.put(oid, facts)
    assert not no_cache_dir.exists()

    # Fallback to XDG_CACHE_HOME when git_dir is not writable
    xdg_dir = tmp_path / "xdg_cache"
    monkeypatch.setenv("XDG_CACHE_HOME", str(xdg_dir))
    monkeypatch.setattr(
        cache_mod,
        "_is_writable_dir",
        lambda p: p == xdg_dir / "whybreak",
    )
    fallback_cache = FactCache(repo.git_dir, enabled=True)
    assert fallback_cache.cache_dir == xdg_dir / "whybreak"


def test_cli_phase2_shows_changed_function_and_dependents(
    temp_repo: TempGitRepo,
    capsys,
) -> None:
    temp_repo.commit(
        "Init",
        files={
            "orders.py": "def process_order(x):\n    return x\n",
            "api.py": "from orders import process_order\n\ndef endpoint():\n    return process_order(1)\n",
        },
    )
    temp_repo.write("orders.py", "def process_order(x):\n    return x + 1\n")

    exit_code = main(["--repo", str(temp_repo.root), "--no-color", "--no-cache"])
    captured = capsys.readouterr()

    assert exit_code == 0
    assert "process_order" in captured.out
    assert "api.py" in captured.out

