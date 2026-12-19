"""Collect recent Git commits, unified diffs, and working-tree changes."""

from __future__ import annotations

import re
import subprocess
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path

from whybreak.models import WORKING_TREE_HASH, Change, LineRange, RepoInfo

_RECORD_SEP = "\x1e"
_FIELD_SEP = "\x1f"
_DIFF_COMMIT_PREFIX = b"\x1eWHYBREAK_COMMIT:"
_HUNK_RE = re.compile(
    rb"^@{2,}\s+(?:-\d+(?:,\d+)?\s+)+\+(\d+)(?:,(\d+))?\s+@{2,}"
)
_BINARY_SNIFF_BYTES = 8192
_MAX_DIFF_LINES_PER_FILE = 2000


class GitError(RuntimeError):
    """Base error raised when Git inspection fails."""


class NotAGitRepoError(GitError):
    """Raised when the target directory is not inside a Git repository."""


class InvalidGitRefError(GitError):
    """Raised when a user-supplied Git revision or range cannot be resolved."""


@dataclass(frozen=True)
class _NumstatEntry:
    file_path: str
    old_path: str | None
    added: int
    removed: int
    is_binary: bool


@dataclass(frozen=True)
class _ParsedCommitMeta:
    commit_hash: str
    author: str
    timestamp: datetime
    parents: tuple[str, ...]
    message: str
    entries: tuple[_NumstatEntry, ...]

    @property
    def is_merge(self) -> bool:
        return len(self.parents) > 1

    @property
    def is_root(self) -> bool:
        return len(self.parents) == 0


@dataclass
class _ParsedFileDiff:
    file_path: str
    old_path: str | None = None
    status: str = "M"
    is_binary: bool = False
    ranges: list[LineRange] | None = None
    added_lines: list[str] | None = None
    removed_lines: list[str] | None = None

    def __post_init__(self) -> None:
        if self.ranges is None:
            self.ranges = []
        if self.added_lines is None:
            self.added_lines = []
        if self.removed_lines is None:
            self.removed_lines = []


def _run_git(
    cwd: Path,
    *args: str,
    check: bool = True,
) -> subprocess.CompletedProcess[bytes]:
    """Execute a Git command and return raw byte output."""
    try:
        proc = subprocess.run(
            ["git", "-c", "core.quotepath=false", *args],
            cwd=cwd,
            capture_output=True,
            check=False,
        )
    except FileNotFoundError as exc:
        raise GitError("git executable not found on PATH.") from exc

    if check and proc.returncode != 0:
        stderr = proc.stderr.decode("utf-8", errors="replace").strip()
        raise GitError(stderr or f"git {' '.join(args)} failed with code {proc.returncode}")
    return proc


def discover_repo(start_path: Path | None = None) -> RepoInfo:
    """Resolve repository root, .git directory (worktree-safe), and HEAD state."""
    target = (start_path or Path.cwd()).resolve()
    if not target.exists():
        raise NotAGitRepoError(f"Path does not exist: {target}")
    cwd = target if target.is_dir() else target.parent

    top_proc = _run_git(cwd, "rev-parse", "--show-toplevel", check=False)
    if top_proc.returncode != 0:
        raise NotAGitRepoError(f"Not a Git repository: {cwd}")
    root = Path(top_proc.stdout.decode("utf-8", errors="replace").strip()).resolve()

    git_dir_proc = _run_git(cwd, "rev-parse", "--git-dir", check=True)
    raw_git_dir = git_dir_proc.stdout.decode("utf-8", errors="replace").strip()
    git_dir = Path(raw_git_dir)
    if not git_dir.is_absolute():
        git_dir = (cwd / git_dir).resolve()

    head_proc = _run_git(root, "rev-parse", "--verify", "HEAD", check=False)
    return RepoInfo(root=root, git_dir=git_dir, has_commits=head_proc.returncode == 0)


def _decode_path(raw: bytes) -> str:
    return raw.decode("utf-8", errors="replace")


def _parse_numstat_stream(data: bytes) -> list[_NumstatEntry]:
    """Parse NUL-delimited `git ... --numstat -z` records."""
    entries: list[_NumstatEntry] = []
    idx = 0
    length = len(data)
    while idx < length:
        if data[idx : idx + 1] in (b"\n", b"\r", b"\x00"):
            idx += 1
            continue
        nul = data.find(b"\x00", idx)
        if nul == -1:
            break
        record = data[idx:nul]
        idx = nul + 1

        parts = record.split(b"\t", 2)
        if len(parts) != 3:
            continue
        raw_add, raw_del, raw_path = parts
        is_binary = raw_add == b"-" or raw_del == b"-"
        added = 0 if is_binary else int(raw_add)
        removed = 0 if is_binary else int(raw_del)

        if raw_path == b"":
            # Rename format in -z: <add>\t<del>\t\0<old_path>\0<new_path>\0
            old_end = data.find(b"\x00", idx)
            if old_end == -1:
                break
            new_end = data.find(b"\x00", old_end + 1)
            if new_end == -1:
                break
            old_path = _decode_path(data[idx:old_end])
            file_path = _decode_path(data[old_end + 1 : new_end])
            idx = new_end + 1
            entries.append(_NumstatEntry(file_path, old_path, added, removed, is_binary))
        else:
            entries.append(
                _NumstatEntry(_decode_path(raw_path), None, added, removed, is_binary)
            )
    return entries


def _parse_numstat_commits(raw: bytes) -> list[_ParsedCommitMeta]:
    """Parse `git log -z -M --numstat --format=...` output into commit metadata."""
    commits: list[_ParsedCommitMeta] = []
    for chunk in raw.split(_RECORD_SEP.encode("ascii")):
        if not chunk:
            continue
        nul = chunk.find(b"\x00")
        if nul == -1:
            continue
        header = chunk[:nul].decode("utf-8", errors="replace")
        rest = chunk[nul + 1 :]
        fields = header.split(_FIELD_SEP)
        if len(fields) < 5:
            continue
        commit_hash, author, iso_time, parents_str, message = (
            fields[0],
            fields[1],
            fields[2],
            fields[3],
            _FIELD_SEP.join(fields[4:]),
        )
        normalized_time = (
            f"{iso_time[:-1]}+00:00" if iso_time.endswith(("Z", "z")) else iso_time
        )
        timestamp = datetime.fromisoformat(normalized_time)
        parents = tuple(p for p in parents_str.split(" ") if p)
        entries = tuple(_parse_numstat_stream(rest))
        commits.append(
            _ParsedCommitMeta(
                commit_hash=commit_hash,
                author=author,
                timestamp=timestamp,
                parents=parents,
                message=message,
                entries=entries,
            )
        )
    return commits


def _strip_diff_prefix(raw_path: bytes, prefix: bytes) -> str:
    text = raw_path.rstrip(b"\t\r\n")
    if text.startswith(prefix):
        text = text[len(prefix) :]
    return _decode_path(text)


def _fallback_paths_from_header(header_line: bytes) -> tuple[str | None, str]:
    """Best-effort extraction of paths from `diff --git a/... b/...`."""
    body = header_line[len(b"diff --git ") :]
    # Fast exact check when old and new paths are identical: "a/<p> b/<p>"
    if len(body) >= 5 and len(body) % 2 == 1:
        mid = len(body) // 2
        if body[mid : mid + 1] == b" ":
            left, right = body[:mid], body[mid + 1 :]
            if left.startswith(b"a/") and right.startswith(b"b/") and left[2:] == right[2:]:
                return None, _decode_path(right[2:])

    marker = b" b/"
    pos = body.find(marker)
    if body.startswith(b"a/") and pos != -1:
        old_p = _decode_path(body[2:pos])
        new_p = _decode_path(body[pos + len(marker) :])
        return (old_p if old_p != new_p else None), new_p
    tokens = body.split(b" ", 1)
    if len(tokens) == 2:
        new_p = _strip_diff_prefix(tokens[1], b"b/")
        return None, new_p
    return None, _decode_path(body)


def _parse_unified_diff(raw: bytes) -> dict[str, _ParsedFileDiff]:
    """Parse unified diff bytes (-U0, including --cc combined diffs) keyed by file_path."""
    results: dict[str, _ParsedFileDiff] = {}
    current: _ParsedFileDiff | None = None
    in_hunk = False
    is_combined = False

    def _flush() -> None:
        if current is not None:
            results[current.file_path] = current

    for line in raw.splitlines():
        if line.startswith(b"diff --git "):
            _flush()
            old_p, new_p = _fallback_paths_from_header(line)
            current = _ParsedFileDiff(file_path=new_p, old_path=old_p)
            in_hunk = False
            is_combined = False
            continue

        if line.startswith(b"diff --cc ") or line.startswith(b"diff --combined "):
            _flush()
            prefix_len = len(b"diff --cc ") if line.startswith(b"diff --cc ") else len(b"diff --combined ")
            path_str = _decode_path(line[prefix_len:].rstrip(b"\t\r\n"))
            current = _ParsedFileDiff(file_path=path_str)
            in_hunk = False
            is_combined = True
            continue

        if current is None:
            continue

        if not in_hunk:
            if line.startswith(b"new file mode "):
                current.status = "A"
            elif line.startswith(b"deleted file mode "):
                current.status = "D"
            elif line.startswith(b"rename from "):
                current.status = "R"
                current.old_path = _decode_path(line[len(b"rename from ") :])
            elif line.startswith(b"rename to "):
                current.status = "R"
                current.file_path = _decode_path(line[len(b"rename to ") :])
            elif line.startswith(b"--- ") and line != b"--- /dev/null":
                parsed_old = _strip_diff_prefix(line[4:], b"a/")
                if current.status == "R" or parsed_old != current.file_path:
                    current.old_path = parsed_old
            elif line.startswith(b"+++ ") and line != b"+++ /dev/null":
                current.file_path = _strip_diff_prefix(line[4:], b"b/")
            elif line.startswith(b"Binary files ") or line == b"GIT binary patch":
                current.is_binary = True

        hunk_match = _HUNK_RE.match(line)
        if hunk_match:
            in_hunk = True
            new_start = int(hunk_match.group(1))
            new_count = int(hunk_match.group(2)) if hunk_match.group(2) is not None else 1
            assert current.ranges is not None
            current.ranges.append(LineRange(start=new_start, count=new_count))
            continue

        if in_hunk:
            if is_combined:
                # Combined diff prefixes one char per parent (commonly 2 parents).
                prefix = line[:2]
                content = line[2:]
                if b"+" in prefix:
                    assert current.added_lines is not None
                    if len(current.added_lines) < _MAX_DIFF_LINES_PER_FILE:
                        current.added_lines.append(_decode_path(content))
                elif b"-" in prefix:
                    assert current.removed_lines is not None
                    if len(current.removed_lines) < _MAX_DIFF_LINES_PER_FILE:
                        current.removed_lines.append(_decode_path(content))
            elif line.startswith(b"+"):
                assert current.added_lines is not None
                if len(current.added_lines) < _MAX_DIFF_LINES_PER_FILE:
                    current.added_lines.append(_decode_path(line[1:]))
            elif line.startswith(b"-"):
                assert current.removed_lines is not None
                if len(current.removed_lines) < _MAX_DIFF_LINES_PER_FILE:
                    current.removed_lines.append(_decode_path(line[1:]))

    _flush()
    return results


def _parse_commit_diffs(raw: bytes) -> dict[str, dict[str, _ParsedFileDiff]]:
    """Parse batched `git log -p` output keyed by commit_hash -> file_path."""
    by_commit: dict[str, dict[str, _ParsedFileDiff]] = {}
    for chunk in raw.split(_DIFF_COMMIT_PREFIX):
        if not chunk:
            continue
        nl = chunk.find(b"\n")
        if nl == -1:
            commit_hash = chunk.decode("ascii", errors="replace").strip()
            diff_body = b""
        else:
            commit_hash = chunk[:nl].decode("ascii", errors="replace").strip()
            diff_body = chunk[nl + 1 :]
        if commit_hash:
            by_commit[commit_hash] = _parse_unified_diff(diff_body)
    return by_commit


def _resolve_rev_range(repo: RepoInfo, since: str | None) -> str | None:
    if since is None:
        return None
    if ".." in since:
        rev_proc = _run_git(repo.root, "rev-parse", "--verify", since.split("..")[-1] or "HEAD", check=False)
        if rev_proc.returncode != 0:
            raise InvalidGitRefError(f"Invalid Git revision range: {since}")
        return since
    rev_proc = _run_git(repo.root, "rev-parse", "--verify", f"{since}^{{commit}}", check=False)
    if rev_proc.returncode != 0:
        raise InvalidGitRefError(f"Invalid Git reference: {since}")
    return f"{since}..HEAD"


def _build_change_from_parsed(
    *,
    commit_hash: str,
    commit_message: str,
    author: str,
    timestamp: datetime,
    commit_index: int,
    entry: _NumstatEntry,
    parsed: _ParsedFileDiff | None,
    is_merge: bool = False,
    is_working_tree: bool = False,
    is_root: bool = False,
) -> Change:
    status = parsed.status if parsed is not None else ("R" if entry.old_path else "M")
    if entry.old_path and status == "M":
        status = "R"
    is_binary = entry.is_binary or (parsed.is_binary if parsed is not None else False)
    ranges = tuple(parsed.ranges or ()) if (parsed is not None and not is_binary) else ()
    added_lines = tuple(parsed.added_lines or ()) if (parsed is not None and not is_binary) else ()
    removed_lines = tuple(parsed.removed_lines or ()) if (parsed is not None and not is_binary) else ()

    return Change(
        commit_hash=commit_hash,
        commit_message=commit_message,
        author=author,
        timestamp=timestamp,
        commit_index=commit_index,
        file_path=entry.file_path,
        old_path=entry.old_path or (parsed.old_path if parsed is not None else None),
        status=status,
        added=entry.added,
        removed=entry.removed,
        is_binary=is_binary,
        is_merge=is_merge,
        is_working_tree=is_working_tree,
        is_root=is_root,
        changed_ranges=ranges,
        added_lines=added_lines,
        removed_lines=removed_lines,
    )


def _collect_merge_conflict_changes(
    repo: RepoInfo,
    meta: _ParsedCommitMeta,
    commit_index: int,
) -> list[Change]:
    """Capture manual conflict edits on a merge commit via combined diff (--cc)."""
    proc = _run_git(
        repo.root,
        "diff-tree",
        "--no-commit-id",
        "--cc",
        "-p",
        "-U0",
        "-M",
        "--no-ext-diff",
        "--no-textconv",
        meta.commit_hash,
        check=False,
    )
    if proc.returncode != 0 or not proc.stdout.strip():
        return []
    parsed_files = _parse_unified_diff(proc.stdout)
    changes: list[Change] = []
    for file_path, parsed in parsed_files.items():
        added = len(parsed.added_lines or ())
        removed = len(parsed.removed_lines or ())
        changes.append(
            Change(
                commit_hash=meta.commit_hash,
                commit_message=meta.message,
                author=meta.author,
                timestamp=meta.timestamp,
                commit_index=commit_index,
                file_path=file_path,
                old_path=parsed.old_path,
                status=parsed.status,
                added=added,
                removed=removed,
                is_binary=parsed.is_binary,
                is_merge=True,
                is_working_tree=False,
                changed_ranges=() if parsed.is_binary else tuple(parsed.ranges or ()),
                added_lines=() if parsed.is_binary else tuple(parsed.added_lines or ()),
                removed_lines=() if parsed.is_binary else tuple(parsed.removed_lines or ()),
            )
        )
    return changes


def _collect_commit_changes(
    repo: RepoInfo,
    *,
    commits: int | None,
    since: str | None,
    start_index: int,
) -> list[Change]:
    if not repo.has_commits:
        return []

    rev_range = _resolve_rev_range(repo, since)
    base_args: list[str] = ["log"]
    if commits is not None:
        base_args.extend(["-n", str(commits)])
    if rev_range is not None:
        base_args.append(rev_range)

    numstat_proc = _run_git(
        repo.root,
        *base_args,
        "-z",
        "-M",
        "--numstat",
        f"--format={_RECORD_SEP}%H{_FIELD_SEP}%an{_FIELD_SEP}%aI{_FIELD_SEP}%P{_FIELD_SEP}%s",
    )
    metas = _parse_numstat_commits(numstat_proc.stdout)
    if not metas:
        return []

    diff_proc = _run_git(
        repo.root,
        *base_args,
        "-M",
        "-p",
        "-U0",
        "--no-ext-diff",
        "--no-textconv",
        "--format=%x1eWHYBREAK_COMMIT:%H",
    )
    diffs_by_commit = _parse_commit_diffs(diff_proc.stdout)

    changes: list[Change] = []
    for offset, meta in enumerate(metas):
        commit_index = start_index + offset
        if meta.is_merge and not meta.entries:
            changes.extend(_collect_merge_conflict_changes(repo, meta, commit_index))
            continue

        file_diffs = diffs_by_commit.get(meta.commit_hash, {})
        for entry in meta.entries:
            parsed = file_diffs.get(entry.file_path)
            changes.append(
                _build_change_from_parsed(
                    commit_hash=meta.commit_hash,
                    commit_message=meta.message,
                    author=meta.author,
                    timestamp=meta.timestamp,
                    commit_index=commit_index,
                    entry=entry,
                    parsed=parsed,
                    is_merge=meta.is_merge,
                    is_working_tree=False,
                    is_root=meta.is_root,
                )
            )
    return changes


def _read_untracked_or_new_file(
    repo: RepoInfo,
    rel_path: str,
    *,
    status: str,
    timestamp: datetime,
) -> Change | None:
    full_path = repo.root / rel_path
    if not full_path.is_file():
        return None
    try:
        raw = full_path.read_bytes()
    except OSError:
        return None

    is_binary = b"\x00" in raw[:_BINARY_SNIFF_BYTES]
    if is_binary:
        return Change(
            commit_hash=WORKING_TREE_HASH,
            commit_message="Working tree",
            author="Working tree",
            timestamp=timestamp,
            commit_index=0,
            file_path=rel_path,
            status=status,
            added=0,
            removed=0,
            is_binary=True,
            is_working_tree=True,
        )

    text = raw.decode("utf-8", errors="replace")
    lines = text.splitlines()
    ranges = (LineRange(start=1, count=len(lines)),) if lines else ()
    return Change(
        commit_hash=WORKING_TREE_HASH,
        commit_message="Working tree",
        author="Working tree",
        timestamp=timestamp,
        commit_index=0,
        file_path=rel_path,
        status=status,
        added=len(lines),
        removed=0,
        is_binary=False,
        is_working_tree=True,
        changed_ranges=ranges,
        added_lines=tuple(lines[:_MAX_DIFF_LINES_PER_FILE]),
    )


def _collect_unborn_working_tree(repo: RepoInfo, timestamp: datetime) -> list[Change]:
    """Collect working-tree changes when a repository has no commits yet."""
    proc = _run_git(repo.root, "status", "--porcelain=v1", "-z", "-uall")
    tokens = proc.stdout.split(b"\x00")
    changes: list[Change] = []
    idx = 0
    while idx < len(tokens):
        token = tokens[idx]
        idx += 1
        if len(token) < 4:
            continue
        code = token[:2].decode("ascii", errors="replace")
        rel_path = _decode_path(token[3:])
        if code.startswith("R") and idx < len(tokens):
            # In porcelain v1 -z, renames emit new path then old path.
            idx += 1
        if code == "??":
            change = _read_untracked_or_new_file(
                repo, rel_path, status="U", timestamp=timestamp
            )
            if change is not None:
                changes.append(change)
        elif "D" in code and not (repo.root / rel_path).exists():
            changes.append(
                Change(
                    commit_hash=WORKING_TREE_HASH,
                    commit_message="Working tree",
                    author="Working tree",
                    timestamp=timestamp,
                    commit_index=0,
                    file_path=rel_path,
                    status="D",
                    is_working_tree=True,
                )
            )
        else:
            change = _read_untracked_or_new_file(
                repo, rel_path, status="A", timestamp=timestamp
            )
            if change is not None:
                changes.append(change)
    return changes


def _collect_working_tree(repo: RepoInfo) -> list[Change]:
    now = datetime.now(timezone.utc)
    if not repo.has_commits:
        return _collect_unborn_working_tree(repo, now)

    numstat_proc = _run_git(repo.root, "diff", "HEAD", "--numstat", "-z", "-M")
    entries = _parse_numstat_stream(numstat_proc.stdout)

    diffs_by_file: dict[str, _ParsedFileDiff] = {}
    if entries:
        diff_proc = _run_git(
            repo.root, "diff", "HEAD", "-U0", "-M", "--no-ext-diff", "--no-textconv"
        )
        diffs_by_file = _parse_unified_diff(diff_proc.stdout)

    seen_paths: set[str] = set()
    changes: list[Change] = []
    for entry in entries:
        seen_paths.add(entry.file_path)
        parsed = diffs_by_file.get(entry.file_path)
        changes.append(
            _build_change_from_parsed(
                commit_hash=WORKING_TREE_HASH,
                commit_message="Working tree",
                author="Working tree",
                timestamp=now,
                commit_index=0,
                entry=entry,
                parsed=parsed,
                is_working_tree=True,
            )
        )

    untracked_proc = _run_git(
        repo.root, "ls-files", "--others", "--exclude-standard", "-z"
    )
    for raw_path in untracked_proc.stdout.split(b"\x00"):
        if not raw_path:
            continue
        rel_path = _decode_path(raw_path)
        if rel_path in seen_paths:
            continue
        change = _read_untracked_or_new_file(repo, rel_path, status="U", timestamp=now)
        if change is not None:
            changes.append(change)

    return changes


def collect_changes(
    repo_path: Path | None = None,
    *,
    commits: int | None = 15,
    since: str | None = None,
    include_working_tree: bool = True,
    include_root: bool = False,
    repo: RepoInfo | None = None,
) -> tuple[RepoInfo, list[Change]]:
    """Collect working-tree and recent commit changes from a Git repository.

    By default, changes from parentless root commits are skipped when non-root
    commits or working-tree changes exist. Pass ``include_root=True`` to keep them.
    """
    resolved_repo = repo if repo is not None else discover_repo(repo_path)
    working_changes = _collect_working_tree(resolved_repo) if include_working_tree else []
    commit_start_index = 1 if working_changes else 0
    commit_changes = _collect_commit_changes(
        resolved_repo,
        commits=commits,
        since=since,
        start_index=commit_start_index,
    )
    all_changes = [*working_changes, *commit_changes]
    if not include_root and any(not ch.is_root for ch in all_changes):
        all_changes = [ch for ch in all_changes if not ch.is_root]
    return resolved_repo, all_changes
