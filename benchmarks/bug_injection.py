"""Self-contained 12-case bug-injection benchmark for evaluating WhyBreak ranking."""

from __future__ import annotations

import tempfile
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Callable

from tests.git_helpers import TempGitRepo
from whybreak.cli import run_pipeline
from whybreak.config import WhyBreakConfig
from whybreak.models import WORKING_TREE_HASH


@dataclass(frozen=True)
class BenchmarkResult:
    """Evaluation outcome for a single bug-injection case."""

    name: str
    mode: str
    culprit_rank: int | None
    top_1: bool
    top_3: bool
    elapsed_ms: float


def _build_base_python_app(repo: TempGitRepo) -> None:
    repo.commit(
        "Initial app skeleton",
        files={
            "app/__init__.py": "",
            "app/tax.py": "def calculate_tax(amount: float) -> float:\n    return round(amount * 0.08, 2)\n",
            "app/currency.py": "def convert_usd(amount: float, rate: float = 1.0) -> float:\n    return round(amount * rate, 2)\n",
            "app/pricing.py": (
                "from app.currency import convert_usd\n"
                "from app.tax import calculate_tax\n\n"
                "def apply_discount(total: float, pct: float) -> float:\n"
                "    return total * (1.0 - pct)\n\n"
                "def final_price(amount: float, pct: float = 0.0) -> float:\n"
                "    base = convert_usd(amount)\n"
                "    discounted = apply_discount(base, pct)\n"
                "    return discounted + calculate_tax(discounted)\n"
            ),
            "app/auth.py": "def verify_token(token: str) -> bool:\n    return token.startswith('tok_')\n",
            "app/cache_store.py": "STORE: dict[str, str] = {}\n\ndef put_item(k: str, v: str) -> None:\n    STORE[k] = v\n",
            "app/billing/invoice.py": (
                "from app.tax import calculate_tax\n\n"
                "def build_line_items(qty: int, total: float) -> float:\n"
                "    unit = total / qty\n"
                "    return unit + calculate_tax(unit)\n"
            ),
            "app/coupon.py": (
                "class CouponService:\n"
                "    def apply_coupon(self, payload: dict) -> float:\n"
                "        return float(payload.get('discount', 0.0))\n"
            ),
            "app/validator.py": (
                "def validate_email(email: str) -> bool:\n"
                "    return '@' in email and '.' in email\n"
            ),
            "app/user_sync.py": (
                "class UserSync:\n"
                "    def push_profile(self, user: dict) -> str:\n"
                "        return user['email'].lower()\n"
            ),
            "app/config_loader.py": "def load_settings() -> dict:\n    return {'retries': 3}\n",
            "app/api.py": (
                "from app.auth import verify_token\n"
                "from app.pricing import final_price\n"
                "from app.tax import calculate_tax\n\n"
                "def checkout_endpoint(token: str, amt: float) -> float:\n"
                "    if not verify_token(token):\n"
                "        raise PermissionError('bad token')\n"
                "    return final_price(amt) + calculate_tax(amt)\n"
            ),
            "app/worker.py": (
                "from app.pricing import final_price\n"
                "from app.tax import calculate_tax\n\n"
                "def nightly_job() -> float:\n"
                "    return final_price(100.0) + calculate_tax(10.0)\n"
            ),
            "app/reporting.py": (
                "from app.tax import calculate_tax\n\n"
                "def daily_tax_sum(vals: list[float]) -> float:\n"
                "    return sum(calculate_tax(v) for v in vals)\n"
            ),
            "app/cli_view.py": "def banner() -> str:\n    return 'App v1'\n",
            "app/notes.py": "def help_text() -> str:\n    return 'Help'\n",
            "tests/test_app.py": (
                "from app.auth import verify_token\n"
                "from app.pricing import apply_discount, final_price\n"
                "from app.user_sync import UserSync\n\n"
                "def test_checkout_total():\n"
                "    assert apply_discount(100.0, 0.1) == 90.0\n\n"
                "def test_order_pipeline():\n"
                "    assert final_price(100.0) > 0\n\n"
                "def test_sync_user():\n"
                "    assert UserSync().push_profile({'email': 'A@B.COM'}) == 'a@b.com'\n"
            ),
            "tests/test_auth.py": (
                "from app.auth import verify_token\n\n"
                "def test_auth_check():\n"
                "    assert verify_token('tok_123') is True\n"
            ),
        },
    )


def _find_rank(suspects, culprit_commit: str, culprit_file: str) -> int | None:
    for idx, suspect in enumerate(suspects, start=1):
        ch = suspect.impact.change
        if ch.commit_hash == culprit_commit and ch.file_path == culprit_file:
            return idx
    return None


def _case_default_high_blast_core(root: Path) -> tuple[str, str, str, dict]:
    repo = TempGitRepo(root)
    _build_base_python_app(repo)
    culprit = repo.commit(
        "Update tax rate calculation",
        files={"app/tax.py": "def calculate_tax(amount: float) -> float:\n    return round(amount * 0.18, 2)\n"},
    )
    repo.commit("Tweak cli banner", files={"app/cli_view.py": "def banner() -> str:\n    return 'App v2'\n"})
    return "core_high_blast_default", "default", culprit, {"file": "app/tax.py"}


def _case_default_working_tree(root: Path) -> tuple[str, str, str, dict]:
    repo = TempGitRepo(root)
    _build_base_python_app(repo)
    repo.commit("Edit notes", files={"app/notes.py": "def help_text() -> str:\n    return 'Help v2'\n"})
    repo.commit("Edit banner", files={"app/cli_view.py": "def banner() -> str:\n    return 'App v3'\n"})
    repo.write("app/auth.py", "def verify_token(token: str) -> bool:\n    return False\n")
    return "working_tree_auth_break", "default", WORKING_TREE_HASH, {"file": "app/auth.py"}


def _case_default_fragile_vs_lockfile(root: Path) -> tuple[str, str, str, dict]:
    repo = TempGitRepo(root)
    _build_base_python_app(repo)
    # Add consumer of cache_store + repeated edits to cache_store
    repo.commit(
        "Wire cache_store into api",
        files={
            "app/api.py": (
                "from app.auth import verify_token\n"
                "from app.cache_store import put_item\n"
                "from app.pricing import final_price\n\n"
                "def checkout_endpoint(token: str, amt: float) -> float:\n"
                "    put_item('last', token)\n"
                "    return final_price(amt)\n"
            ),
            "app/worker.py": (
                "from app.cache_store import put_item\n\n"
                "def nightly_job() -> None:\n"
                "    put_item('job', 'ok')\n"
            ),
        },
    )
    repo.commit("Cache tweak 1", files={"app/cache_store.py": "STORE = {}\n\ndef put_item(k, v):\n    STORE[k] = str(v)\n"})
    repo.commit("Cache tweak 2", files={"app/cache_store.py": "STORE = {}\n\ndef put_item(k, v):\n    STORE[k] = v.strip()\n"})
    culprit = repo.commit(
        "Cache tweak 3 (breaks non-str)",
        files={"app/cache_store.py": "STORE = {}\n\ndef put_item(k, v):\n    STORE[k] = v.upper()\n"},
    )
    # Big lockfile + dist noise should be ignored by default ignores!
    big_lock = "\n".join(f"pkg-{i} = 1.0.{i}" for i in range(400))
    repo.commit("Update lockfile and dist", files={"poetry.lock": big_lock, "dist/bundle.js": "console.log(1)\n"})
    return "fragile_hotspot_ignores_lockfile", "default", culprit, {"file": "app/cache_store.py"}


def _case_test_1hop_buried(root: Path) -> tuple[str, str, str, dict]:
    repo = TempGitRepo(root)
    _build_base_python_app(repo)
    culprit = repo.commit(
        "Break discount sign",
        files={
            "app/pricing.py": (
                "from app.currency import convert_usd\n"
                "from app.tax import calculate_tax\n\n"
                "def apply_discount(total: float, pct: float) -> float:\n"
                "    return total * (1.0 + pct)\n\n"
                "def final_price(amount: float, pct: float = 0.0) -> float:\n"
                "    return convert_usd(amount) + calculate_tax(amount)\n"
            )
        },
    )
    for i in range(4):
        repo.commit(f"Unrelated notes {i}", files={"app/notes.py": f"def help_text() -> str:\n    return 'Help {i}'\n"})
    return "test_1hop_buried", "--test", culprit, {"file": "app/pricing.py", "test": "test_checkout_total"}


def _case_test_2hop_transitive(root: Path) -> tuple[str, str, str, dict]:
    repo = TempGitRepo(root)
    _build_base_python_app(repo)
    culprit = repo.commit(
        "Break currency conversion",
        files={"app/currency.py": "def convert_usd(amount: float, rate: float = 1.0) -> float:\n    return -amount\n"},
    )
    for i in range(3):
        repo.commit(f"Noise {i}", files={"app/cli_view.py": f"def banner() -> str:\n    return 'v{i}'\n"})
    return "test_2hop_currency", "--test", culprit, {"file": "app/currency.py", "test": "test_order_pipeline"}


def _case_test_file_modified(root: Path) -> tuple[str, str, str, dict]:
    repo = TempGitRepo(root)
    _build_base_python_app(repo)
    culprit = repo.commit(
        "Broken test expectation",
        files={"tests/test_auth.py": "from app.auth import verify_token\n\ndef test_auth_check():\n    assert verify_token('tok_123') is False\n"},
    )
    repo.commit("Noise notes", files={"app/notes.py": "def help_text() -> str:\n    return 'x'\n"})
    return "test_file_broken", "--test", culprit, {"file": "tests/test_auth.py", "test": "test_auth_check"}


def _case_error_python_traceback(root: Path) -> tuple[str, str, str, dict]:
    repo = TempGitRepo(root)
    _build_base_python_app(repo)
    culprit = repo.commit(
        "Force zero qty",
        files={
            "app/billing/invoice.py": (
                "from app.tax import calculate_tax\n\n"
                "def build_line_items(qty: int, total: float) -> float:\n"
                "    qty = 0\n"
                "    unit = total / qty\n"
                "    return unit + calculate_tax(unit)\n"
            )
        },
    )
    for i in range(5):
        repo.commit(f"Unrelated banner {i}", files={"app/cli_view.py": f"def banner() -> str:\n    return 'B{i}'\n"})
    err = (
        "Traceback (most recent call last):\n"
        f'  File "{repo.root / "app" / "billing" / "invoice.py"}", line 5, in build_line_items\n'
        "    unit = total / qty\n"
        "ZeroDivisionError: division by zero"
    )
    return "error_python_traceback", "--error", culprit, {"file": "app/billing/invoice.py", "error": err}


def _case_error_shifted_lines(root: Path) -> tuple[str, str, str, dict]:
    repo = TempGitRepo(root)
    _build_base_python_app(repo)
    culprit = repo.commit(
        "Break email check",
        files={"app/validator.py": "def validate_email(email: str) -> bool:\n    return email.split('@')[10] == 'x'\n"},
    )
    repo.commit("Noise 1", files={"app/notes.py": "def help_text():\n    return 'a'\n"})
    repo.commit("Noise 2", files={"app/cli_view.py": "def banner():\n    return 'b'\n"})
    err = 'File "app/validator.py", line 2, in validate_email\nIndexError: list index out of range'
    return "error_stack_frame_relpath", "--error", culprit, {"file": "app/validator.py", "error": err}


def _case_error_keyword_only(root: Path) -> tuple[str, str, str, dict]:
    repo = TempGitRepo(root)
    _build_base_python_app(repo)
    culprit = repo.commit(
        "Strict dict lookup in CouponService",
        files={
            "app/coupon.py": (
                "class CouponService:\n"
                "    def apply_coupon(self, payload: dict) -> float:\n"
                "        return float(payload['discount_code'])\n"
            )
        },
    )
    for i in range(4):
        repo.commit(f"Banner {i}", files={"app/cli_view.py": f"def banner():\n    return '{i}'\n"})
    err = "KeyError: 'discount_code' inside CouponService.apply_coupon"
    return "error_keyword_only", "--error", culprit, {"file": "app/coupon.py", "error": err}


def _case_error_ts_stack_trace(root: Path) -> tuple[str, str, str, dict]:
    repo = TempGitRepo(root)
    _build_base_python_app(repo)
    repo.commit(
        "Add TS shipping",
        files={
            "src/shipping.ts": "export function computeShipping(weight: number): number {\n  return weight * 2;\n}\n",
            "src/cart.ts": "import { computeShipping } from './shipping';\nexport function total(w: number) {\n  return computeShipping(w);\n}\n",
        },
    )
    culprit = repo.commit(
        "Throw on zero weight",
        files={
            "src/shipping.ts": "export function computeShipping(weight: number): number {\n  if (weight <= 0) throw new Error('invalid');\n  return weight * 2;\n}\n",
        },
    )
    repo.commit("Update notes", files={"app/notes.py": "def help_text():\n    return 'ts'\n"})
    err = "Error: invalid\n    at computeShipping (src/shipping.ts:2:26)"
    return "error_ts_stack_trace", "--error", culprit, {"file": "src/shipping.ts", "error": err}


def _case_merge_conflict_bug(root: Path) -> tuple[str, str, str, dict]:
    repo = TempGitRepo(root)
    _build_base_python_app(repo)
    repo.branch("feat_cfg")
    repo.commit("Feat cfg", files={"app/config_loader.py": "def load_settings() -> dict:\n    return {'retries': 5}\n"})
    repo.checkout("main")
    repo.commit("Main cfg", files={"app/config_loader.py": "def load_settings() -> dict:\n    return {'retries': 1}\n"})
    repo.git("merge", "--no-ff", "feat_cfg", check=False)
    repo.write("app/config_loader.py", "def load_settings() -> dict:\n    return {'retries': -1}\n")
    repo.stage("app/config_loader.py")
    repo.git("commit", "-m", "Resolve config conflict badly")
    culprit = repo.head()
    repo.commit("Update banner", files={"app/cli_view.py": "def banner():\n    return 'after merge'\n"})
    err = 'File "app/config_loader.py", line 2, in load_settings\nValueError: retries must be >= 0'
    return "merge_conflict_resolution", "--error", culprit, {"file": "app/config_loader.py", "error": err}


def _case_combined_test_and_error(root: Path) -> tuple[str, str, str, dict]:
    repo = TempGitRepo(root)
    _build_base_python_app(repo)
    culprit = repo.commit(
        "Break UserSync.push_profile",
        files={
            "app/user_sync.py": (
                "class UserSync:\n"
                "    def push_profile(self, user: dict) -> str:\n"
                "        return user['email'].strip_bad()\n"
            )
        },
    )
    for i in range(6):
        repo.commit(f"Unrelated notes {i}", files={"app/notes.py": f"def help_text():\n    return '{i}'\n"})
    return (
        "combined_test_and_error",
        "--test+--error",
        culprit,
        {
            "file": "app/user_sync.py",
            "test": "test_sync_user",
            "error": "AttributeError in UserSync.push_profile: 'str' object has no attribute 'strip_bad'",
        },
    )


_CASES: tuple[Callable[[Path], tuple[str, str, str, dict]], ...] = (
    _case_default_high_blast_core,
    _case_default_working_tree,
    _case_default_fragile_vs_lockfile,
    _case_test_1hop_buried,
    _case_test_2hop_transitive,
    _case_test_file_modified,
    _case_error_python_traceback,
    _case_error_shifted_lines,
    _case_error_keyword_only,
    _case_error_ts_stack_trace,
    _case_merge_conflict_bug,
    _case_combined_test_and_error,
)


def run_benchmark(config: WhyBreakConfig | None = None) -> list[BenchmarkResult]:
    """Run all 12 self-contained bug-injection cases and return their rankings."""
    results: list[BenchmarkResult] = []
    with tempfile.TemporaryDirectory() as tmp:
        base = Path(tmp)
        for idx, builder in enumerate(_CASES):
            case_dir = base / f"case_{idx}"
            name, mode, culprit_hash, opts = builder(case_dir)
            t0 = time.perf_counter()
            _, _, _, _, suspects = run_pipeline(
                repo_path=case_dir,
                test_name=opts.get("test"),
                error_text=opts.get("error"),
                top_n=20,
                use_cache=False,
                config=config,
            )
            elapsed_ms = (time.perf_counter() - t0) * 1000.0
            rank = _find_rank(suspects, culprit_hash, opts["file"])
            results.append(
                BenchmarkResult(
                    name=name,
                    mode=mode,
                    culprit_rank=rank,
                    top_1=(rank == 1),
                    top_3=(rank is not None and rank <= 3),
                    elapsed_ms=elapsed_ms,
                )
            )
    return results


def main() -> int:
    results = run_benchmark()
    top1 = sum(1 for r in results if r.top_1)
    top3 = sum(1 for r in results if r.top_3)
    mrr = sum((1.0 / r.culprit_rank) for r in results if r.culprit_rank) / len(results)
    print(f"{'Case':<34} {'Mode':<14} {'Rank':>4} {'Time(ms)':>9}")
    print("-" * 65)
    for r in results:
        rank_str = str(r.culprit_rank) if r.culprit_rank is not None else "miss"
        print(f"{r.name:<34} {r.mode:<14} {rank_str:>4} {r.elapsed_ms:>9.1f}")
    print("-" * 65)
    print(f"Top-1: {top1}/{len(results)} | Top-3: {top3}/{len(results)} | MRR: {mrr:.3f}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

