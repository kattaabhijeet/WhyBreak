"""Create a temporary demo Git repository for docs/demo.tape and README demos."""

from __future__ import annotations

import os
import subprocess
import sys
import tempfile
from pathlib import Path


def _git(cwd: Path, *args: str) -> None:
    env = os.environ.copy()
    env.setdefault("GIT_AUTHOR_NAME", "Alice")
    env.setdefault("GIT_AUTHOR_EMAIL", "alice@example.com")
    env.setdefault("GIT_COMMITTER_NAME", "Alice")
    env.setdefault("GIT_COMMITTER_EMAIL", "alice@example.com")
    subprocess.run(
        ["git", *args],
        cwd=cwd,
        env=env,
        check=True,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
    )


def create_demo_repo(target_dir: Path | None = None) -> Path:
    """Populate a throwaway Git repo with test_payment_flow and invoice.py bug."""
    repo_dir = (
        target_dir
        if target_dir is not None
        else Path(tempfile.mkdtemp(prefix="whybreak_demo_"))
    )
    repo_dir.mkdir(parents=True, exist_ok=True)

    _git(repo_dir, "init", "-b", "main")
    _git(repo_dir, "config", "user.name", "Alice")
    _git(repo_dir, "config", "user.email", "alice@example.com")
    _git(repo_dir, "config", "core.autocrlf", "false")

    def write_files(files: dict[str, str], message: str) -> None:
        for rel, content in files.items():
            path = repo_dir / rel
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(content, encoding="utf-8", newline="\n")
        _git(repo_dir, "add", "-A")
        _git(repo_dir, "commit", "-m", message)

    write_files(
        {
            "billing/invoice.py": (
                "def build_line_items(qty: int, total: float) -> float:\n"
                "    unit = total / qty\n"
                "    return round(unit, 2)\n"
            ),
            "billing/orders.py": (
                "from billing.invoice import build_line_items\n\n"
                "def process_order(qty: int, total: float) -> float:\n"
                "    return build_line_items(qty, total)\n"
            ),
            "billing/api.py": (
                "from billing.orders import process_order\n\n"
                "def checkout() -> float:\n"
                "    return process_order(2, 100.0)\n"
            ),
            "tests/test_orders.py": (
                "from billing.orders import process_order\n\n"
                "def test_payment_flow():\n"
                "    assert process_order(2, 100.0) == 50.0\n"
            ),
            "ui/views.py": "def banner() -> str:\n    return 'Store v1'\n",
        },
        "Initial billing service",
    )

    write_files(
        {
            "billing/invoice.py": (
                "def build_line_items(qty: int, total: float) -> float:\n"
                "    qty = 0\n"
                "    unit = total / qty\n"
                "    return round(unit, 2)\n"
            )
        },
        "Refactor invoice unit calculation",
    )

    write_files(
        {"ui/views.py": "def banner() -> str:\n    return 'Store v2'\n"},
        "Update storefront banner",
    )

    return repo_dir


if __name__ == "__main__":
    dest = Path(sys.argv[1]) if len(sys.argv) > 1 else None
    print(create_demo_repo(dest))

