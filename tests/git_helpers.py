"""Reusable helpers for creating throwaway Git repositories in tests."""

from __future__ import annotations

import os
import subprocess
from dataclasses import dataclass, field
from pathlib import Path
from typing import Mapping, Sequence


@dataclass(frozen=True)
class CommitSpec:
    """Declarative specification for a scripted commit."""

    message: str
    files: Mapping[str, str] = field(default_factory=dict)
    deletes: Sequence[str] = ()
    author: str | None = None
    date: str | None = None
    allow_empty: bool = False


class TempGitRepo:
    """Helper wrapping a temporary Git repository for fast, isolated tests."""

    def __init__(self, root: Path, *, init: bool = True) -> None:
        self.root = root
        self.root.mkdir(parents=True, exist_ok=True)
        if init:
            self._init_repo()

    def _init_repo(self) -> None:
        self.git("init", "-b", "main")
        self.git("config", "user.name", "Test User")
        self.git("config", "user.email", "test@example.com")
        # Keep line endings deterministic across Windows/POSIX so diff line numbers match.
        self.git("config", "core.autocrlf", "false")

    def git(
        self,
        *args: str,
        env: Mapping[str, str] | None = None,
        check: bool = True,
    ) -> subprocess.CompletedProcess[str]:
        """Run a Git command inside the repository."""
        merged_env = os.environ.copy()
        if env:
            merged_env.update(env)
        return subprocess.run(
            ["git", *args],
            cwd=self.root,
            env=merged_env,
            text=True,
            encoding="utf-8",
            capture_output=True,
            check=check,
        )

    def path(self, rel_path: str) -> Path:
        """Resolve a relative path inside the repository."""
        return self.root / rel_path

    def write(self, rel_path: str, content: str) -> Path:
        """Write UTF-8 text to a file inside the repository, creating parents."""
        target = self.path(rel_path)
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(content, encoding="utf-8", newline="\n")
        return target

    def write_bytes(self, rel_path: str, data: bytes) -> Path:
        """Write raw bytes (e.g., binary fixtures) to a file inside the repo."""
        target = self.path(rel_path)
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes(data)
        return target

    def delete(self, rel_path: str) -> None:
        """Delete a file from the working tree if it exists."""
        target = self.path(rel_path)
        if target.exists():
            target.unlink()

    def rename(self, old_path: str, new_path: str) -> None:
        """Move/rename a tracked file using git mv."""
        new_target = self.path(new_path)
        new_target.parent.mkdir(parents=True, exist_ok=True)
        self.git("mv", old_path, new_path)

    def stage(self, *paths: str) -> None:
        """Stage specified paths, or all changes if no paths are given."""
        if paths:
            self.git("add", "--", *paths)
        else:
            self.git("add", "-A")

    def commit(
        self,
        message: str,
        *,
        files: Mapping[str, str] | None = None,
        deletes: Sequence[str] = (),
        author: str | None = None,
        date: str | None = None,
        allow_empty: bool = False,
        stage_all: bool = True,
    ) -> str:
        """Apply optional file edits, commit, and return the resulting commit hash."""
        if files:
            for rel_path, content in files.items():
                self.write(rel_path, content)
        for rel_path in deletes:
            self.delete(rel_path)

        if stage_all:
            self.stage()

        cmd: list[str] = ["commit", "-m", message]
        if allow_empty:
            cmd.append("--allow-empty")
        if author:
            cmd.extend(["--author", author])

        env: dict[str, str] = {}
        if date:
            env["GIT_AUTHOR_DATE"] = date
            env["GIT_COMMITTER_DATE"] = date

        self.git(*cmd, env=env or None)
        return self.head()

    def script(self, specs: Sequence[CommitSpec]) -> list[str]:
        """Create a sequence of scripted commits and return their hashes in order."""
        hashes: list[str] = []
        for spec in specs:
            hashes.append(
                self.commit(
                    spec.message,
                    files=spec.files,
                    deletes=spec.deletes,
                    author=spec.author,
                    date=spec.date,
                    allow_empty=spec.allow_empty,
                )
            )
        return hashes

    def branch(self, name: str, *, checkout: bool = True) -> None:
        """Create a branch, optionally checking it out."""
        if checkout:
            self.git("checkout", "-b", name)
        else:
            self.git("branch", name)

    def checkout(self, ref: str) -> None:
        """Check out a branch or commit."""
        self.git("checkout", ref)

    def merge(
        self,
        branch_name: str,
        *,
        message: str | None = None,
        no_ff: bool = True,
    ) -> str:
        """Merge a branch into HEAD and return the resulting commit hash."""
        cmd = ["merge"]
        if no_ff:
            cmd.append("--no-ff")
        cmd.extend(["-m", message or f"Merge {branch_name}", branch_name])
        self.git(*cmd)
        return self.head()

    def head(self) -> str:
        """Return the full SHA of HEAD."""
        return self.git("rev-parse", "HEAD").stdout.strip()

