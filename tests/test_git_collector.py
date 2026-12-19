"""Tests for Phase 1 Git collection, diff parsing, and CLI change listing."""

from __future__ import annotations

from pathlib import Path

import pytest

from tests.git_helpers import CommitSpec, TempGitRepo
from whybreak.cli import main
from whybreak.git_collector import (
    InvalidGitRefError,
    NotAGitRepoError,
    collect_changes,
    discover_repo,
)
from whybreak.models import WORKING_TREE_HASH, LineRange


def test_not_a_git_repo_raises_and_cli_exits_cleanly(tmp_path: Path, capsys) -> None:
    with pytest.raises(NotAGitRepoError):
        collect_changes(tmp_path)

    exit_code = main(["--repo", str(tmp_path), "--no-color"])
    captured = capsys.readouterr()
    assert exit_code == 1
    assert "Not a Git repository" in captured.out


def test_no_commits_empty_and_working_tree(temp_repo: TempGitRepo) -> None:
    repo, empty_changes = collect_changes(temp_repo.root)
    assert repo.has_commits is False
    assert empty_changes == []

    # Staged, untracked (including inside a new directory), and binary files before the first commit
    temp_repo.write("staged.py", "a = 1\nb = 2\n")
    temp_repo.stage("staged.py")
    temp_repo.write("pkg/untracked.py", "x = 10\n")
    temp_repo.write_bytes("img.bin", b"\x89PNG\r\n\x1a\n\x00\x00")

    repo, changes = collect_changes(temp_repo.root)
    assert repo.has_commits is False
    by_path = {c.file_path: c for c in changes}
    assert set(by_path) == {"staged.py", "pkg/untracked.py", "img.bin"}
    assert by_path["staged.py"].is_working_tree is True
    assert by_path["staged.py"].commit_message == "Working tree"
    assert by_path["staged.py"].added == 2
    assert by_path["staged.py"].changed_ranges == (LineRange(1, 2),)
    assert by_path["pkg/untracked.py"].status == "U"
    assert by_path["img.bin"].is_binary is True


def test_commits_diff_ranges_and_deleted_file(temp_repo: TempGitRepo) -> None:
    hashes = temp_repo.script(
        [
            CommitSpec(
                message="Add app",
                files={"app.py": "l1\nl2\nl3\nl4\nl5\nl6\n", "drop.py": "old\n"},
                author="Alice <alice@example.com>",
                date="2026-02-01T10:00:00+00:00",
            ),
            CommitSpec(
                message="Edit multi-hunk and delete drop",
                files={"app.py": "l1\nL2\nl3\nl4\nL5a\nL5b\nl6\n"},
                deletes=["drop.py"],
                author="Bob <bob@example.com>",
                date="2026-02-02T11:00:00+00:00",
            ),
        ]
    )

    _, changes = collect_changes(temp_repo.root, commits=10)
    newest_app = next(
        c for c in changes if c.commit_hash == hashes[1] and c.file_path == "app.py"
    )
    assert newest_app.author == "Bob"
    assert newest_app.commit_index == 0
    assert newest_app.added == 3
    assert newest_app.removed == 2
    assert newest_app.changed_ranges == (LineRange(2, 1), LineRange(5, 2))
    assert "L2" in newest_app.added_lines
    assert "l2" in newest_app.removed_lines

    deleted = next(
        c for c in changes if c.commit_hash == hashes[1] and c.file_path == "drop.py"
    )
    assert deleted.status == "D"
    assert deleted.removed == 1

    # Pure deletion inside a file creates a count=0 range
    h3 = temp_repo.commit(
        "Delete line 3",
        files={"app.py": "l1\nL2\nl4\nL5a\nL5b\nl6\n"},
    )
    _, changes_after_del = collect_changes(temp_repo.root, commits=1)
    assert len(changes_after_del) == 1
    assert changes_after_del[0].commit_hash == h3
    assert changes_after_del[0].changed_ranges == (LineRange(2, 0),)
    assert changes_after_del[0].changed_ranges[0].overlaps(1, 3) is True


def test_working_tree_staged_unstaged_and_untracked(temp_repo: TempGitRepo) -> None:
    temp_repo.commit("Initial", files={"a.py": "x = 1\ny = 2\n"})
    temp_repo.write("a.py", "x = 10\ny = 2\n")
    temp_repo.stage("a.py")
    temp_repo.write("a.py", "x = 10\ny = 20\n")
    temp_repo.write("new_file.py", "def helper():\n    return 1\n")

    _, changes = collect_changes(temp_repo.root, include_root=True)
    wt = [c for c in changes if c.is_working_tree]
    commits = [c for c in changes if not c.is_working_tree]

    assert len(wt) == 2
    assert all(c.commit_hash == WORKING_TREE_HASH for c in wt)
    assert all(c.commit_message == "Working tree" for c in wt)
    assert all(c.commit_index == 0 for c in wt)
    assert all(c.commit_index == 1 for c in commits)

    wt_by_path = {c.file_path: c for c in wt}
    assert wt_by_path["a.py"].added == 2
    assert wt_by_path["a.py"].removed == 2
    assert wt_by_path["a.py"].changed_ranges == (LineRange(1, 2),)
    assert wt_by_path["new_file.py"].status == "U"
    assert wt_by_path["new_file.py"].added == 2


def test_renames_and_spaces_in_paths(temp_repo: TempGitRepo) -> None:
    temp_repo.commit(
        "Init",
        files={
            "old.py": "a = 1\nb = 2\nc = 3\nd = 4\ne = 5\nf = 6\n",
            "dir with space/my file.py": "val = 1\n",
        },
    )
    temp_repo.rename("old.py", "new.py")
    temp_repo.commit("Pure rename")

    temp_repo.write("new.py", "a = 1\nb = 99\nc = 3\nd = 4\ne = 5\nf = 6\n")
    temp_repo.write("dir with space/my file.py", "val = 2\n")
    temp_repo.commit("Edit renamed and spaced files")

    _, changes = collect_changes(temp_repo.root)
    pure_rename = next(
        c for c in changes if c.commit_message == "Pure rename" and c.file_path == "new.py"
    )
    assert pure_rename.status == "R"
    assert pure_rename.old_path == "old.py"
    assert pure_rename.added == 0

    spaced = next(
        c
        for c in changes
        if c.commit_message == "Edit renamed and spaced files"
        and c.file_path == "dir with space/my file.py"
    )
    assert spaced.changed_ranges == (LineRange(1, 1),)

    # Rename + edit in the same commit (keeps >50% similarity for Git rename detection)
    temp_repo.rename("new.py", "newer.py")
    temp_repo.write("newer.py", "a = 1\nb = 100\nc = 3\nd = 4\ne = 5\nf = 6\ng = 7\n")
    temp_repo.commit("Rename and edit")
    _, latest = collect_changes(temp_repo.root, commits=1)
    assert len(latest) == 1
    assert latest[0].status == "R"
    assert latest[0].old_path == "new.py"
    assert latest[0].file_path == "newer.py"
    assert latest[0].added == 2


def test_binary_files_handled_gracefully(temp_repo: TempGitRepo) -> None:
    temp_repo.commit("Init", files={"code.py": "x = 1\n"})
    temp_repo.write_bytes("asset.bin", b"\x00\x01\x02\xfe\xff")
    h_bin = temp_repo.commit("Add binary")

    temp_repo.write_bytes("untracked.bin", b"\x00\xff\x00\xaa")

    _, changes = collect_changes(temp_repo.root)
    committed_bin = next(
        c for c in changes if c.commit_hash == h_bin and c.file_path == "asset.bin"
    )
    assert committed_bin.is_binary is True
    assert committed_bin.added == 0
    assert committed_bin.removed == 0
    assert committed_bin.changed_ranges == ()

    wt_bin = next(c for c in changes if c.is_working_tree and c.file_path == "untracked.bin")
    assert wt_bin.is_binary is True


def test_merge_commits_clean_and_conflict(temp_repo: TempGitRepo) -> None:
    temp_repo.commit("Base", files={"shared.py": "line1\nline2\n"})
    temp_repo.branch("feat")
    h_feat = temp_repo.commit("Feat change", files={"feat.py": "f = 1\n"})
    temp_repo.checkout("main")
    temp_repo.commit("Main change", files={"other.py": "m = 1\n"})
    temp_repo.merge("feat", message="Clean merge")

    _, changes = collect_changes(temp_repo.root, commits=10)
    # Clean merge should not duplicate feat.py
    feat_entries = [c for c in changes if c.file_path == "feat.py"]
    assert len(feat_entries) == 1
    assert feat_entries[0].commit_hash == h_feat

    # Conflict merge with manual resolution in shared.py
    temp_repo.branch("conflict_branch")
    temp_repo.commit("Branch edit", files={"shared.py": "branch\nline2\n"})
    temp_repo.checkout("main")
    temp_repo.commit("Main edit", files={"shared.py": "main\nline2\n"})

    merge_proc = temp_repo.git("merge", "--no-ff", "conflict_branch", check=False)
    assert merge_proc.returncode != 0
    temp_repo.write("shared.py", "resolved\nline2\n")
    temp_repo.stage("shared.py")
    temp_repo.git("commit", "-m", "Resolve merge conflict")
    merge_sha = temp_repo.head()

    _, after_conflict = collect_changes(temp_repo.root, commits=1)
    assert len(after_conflict) == 1
    assert after_conflict[0].commit_hash == merge_sha
    assert after_conflict[0].is_merge is True
    assert after_conflict[0].file_path == "shared.py"


def test_commits_limit_and_since_ref(temp_repo: TempGitRepo) -> None:
    h1 = temp_repo.commit("C1", files={"f.py": "1\n"})
    h2 = temp_repo.commit("C2", files={"f.py": "2\n"})
    h3 = temp_repo.commit("C3", files={"f.py": "3\n"})

    _, limited = collect_changes(temp_repo.root, commits=2, include_working_tree=False)
    assert [c.commit_hash for c in limited] == [h3, h2]

    _, since_h1 = collect_changes(
        temp_repo.root, commits=None, since=h1, include_working_tree=False
    )
    assert [c.commit_hash for c in since_h1] == [h3, h2]

    with pytest.raises(InvalidGitRefError):
        collect_changes(temp_repo.root, since="does-not-exist")


def test_worktree_git_dir_resolution(temp_repo: TempGitRepo, tmp_path: Path) -> None:
    temp_repo.commit("Init", files={"a.py": "x = 1\n"})
    wt_dir = tmp_path / "linked_worktree"
    temp_repo.git("worktree", "add", "-b", "wt-branch", str(wt_dir))

    info = discover_repo(wt_dir)
    assert (wt_dir / ".git").is_file()
    assert info.git_dir.is_dir()
    assert info.root == wt_dir.resolve()


def test_cli_prints_raw_changes(temp_repo: TempGitRepo, capsys) -> None:
    temp_repo.commit("Initial commit", files={"service.py": "def run():\n    return 1\n"})
    temp_repo.write("service.py", "def run():\n    return 2\n")

    exit_code = main(["--repo", str(temp_repo.root), "--include-root", "--no-color"])
    captured = capsys.readouterr()

    assert exit_code == 0
    assert "Working tree" in captured.out
    assert "service.py" in captured.out
    assert "Initial commit" in captured.out


def test_root_commit_skipped_by_default_and_kept_when_only_commit(
    temp_repo: TempGitRepo,
) -> None:
    root_sha = temp_repo.commit("Initial", files={"a.py": "x = 1\n", "b.py": "y = 1\n"})

    # Sole commit in repo: kept so output is not empty
    _, only_root = collect_changes(temp_repo.root)
    assert len(only_root) == 2
    assert all(c.is_root and c.commit_hash == root_sha for c in only_root)

    # Once a newer commit exists, root commit is skipped by default
    c2 = temp_repo.commit("Second", files={"b.py": "y = 2\n"})
    _, default_changes = collect_changes(temp_repo.root)
    assert [c.commit_hash for c in default_changes] == [c2]

    # --include-root brings the root commit back
    _, with_root = collect_changes(temp_repo.root, include_root=True)
    assert {c.commit_hash for c in with_root} == {root_sha, c2}

