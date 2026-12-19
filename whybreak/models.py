"""Core data models for WhyBreak."""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path

WORKING_TREE_HASH = "WORKING"


@dataclass(frozen=True)
class LineRange:
    """1-based line range in a file (count=0 marks a pure deletion point)."""

    start: int
    count: int

    @property
    def end(self) -> int:
        """Inclusive 1-based end line (equals start when count is 0 or 1)."""
        if self.count <= 1:
            return self.start
        return self.start + self.count - 1

    def overlaps(self, other_start: int, other_end: int) -> bool:
        """Return True if this range touches or overlaps [other_start, other_end]."""
        if self.count == 0:
            if self.start <= 0:
                return other_start <= 1
            return other_start <= self.start <= other_end
        return self.start <= other_end and self.end >= other_start


@dataclass(frozen=True)
class Change:
    """A single (commit, file) modification or working-tree file change."""

    commit_hash: str
    commit_message: str
    author: str
    timestamp: datetime
    commit_index: int
    file_path: str
    old_path: str | None = None
    status: str = "M"
    added: int = 0
    removed: int = 0
    is_binary: bool = False
    is_merge: bool = False
    is_working_tree: bool = False
    is_root: bool = False
    changed_ranges: tuple[LineRange, ...] = ()
    added_lines: tuple[str, ...] = ()
    removed_lines: tuple[str, ...] = ()

    @property
    def short_hash(self) -> str:
        """Short display identifier for the commit or working tree."""
        if self.is_working_tree or self.commit_hash == WORKING_TREE_HASH:
            return "working"
        return self.commit_hash[:7]

    @property
    def total_churn(self) -> int:
        """Total added plus removed lines."""
        return self.added + self.removed


@dataclass(frozen=True)
class RepoInfo:
    """Resolved Git repository metadata."""

    root: Path
    git_dir: Path
    has_commits: bool


@dataclass(frozen=True)
class ImportRef:
    """Normalized import statement extracted from a source file."""

    module: str | None
    names: tuple[str, ...] = ()
    level: int = 0


@dataclass(frozen=True)
class Symbol:
    """Function, method, or class definition inside a file."""

    name: str
    qualname: str
    kind: str
    file_path: str
    start_line: int
    end_line: int


@dataclass(frozen=True)
class FileFacts:
    """Extracted static facts for a single source file or blob."""

    file_path: str
    language: str
    imports: tuple[ImportRef, ...] = ()
    symbols: tuple[Symbol, ...] = ()
    references: tuple[str, ...] = ()
    parse_ok: bool = True


@dataclass(frozen=True)
class ChangedSymbol:
    """A symbol overlapped by a diff hunk, annotated with current-tree status."""

    symbol: Symbol
    exists_in_current: bool = True
    note: str | None = None


@dataclass(frozen=True)
class ChangeImpact:
    """Static impact view for a single (commit, file) Change."""

    change: Change
    changed_symbols: tuple[ChangedSymbol, ...] = ()
    file_dependents: tuple[str, ...] = ()
    symbol_dependents: dict[str, tuple[str, ...]] = field(default_factory=dict)
    used_file_fallback: bool = False
    all_dependents: tuple[str, ...] = ()


@dataclass(frozen=True)
class MatchResult:
    """Relevance match result from --test and/or --error queries."""

    score: float = 0.0
    reasons: tuple[str, ...] = ()
    matched_test_hops: int | None = None
    matched_symbols: tuple[str, ...] = ()
    matched_stack_frames: tuple[str, ...] = ()


@dataclass(frozen=True)
class SignalBreakdown:
    """Normalized [0.0, 1.0] per-signal scores for a Suspect."""

    recency: float
    blast_radius: float
    size: float
    relevance: float
    fragility: float


@dataclass(frozen=True)
class Suspect:
    """A ranked (commit, file) suspect with transparent scoring breakdown."""

    impact: ChangeImpact
    score: float
    signals: SignalBreakdown
    match: MatchResult
    reasons: tuple[str, ...] = ()
    past_commits_touching_file: int = 1
