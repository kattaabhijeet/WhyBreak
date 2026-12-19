"""Tests verifying the throwaway Git repository test helper."""

from __future__ import annotations

from tests.git_helpers import CommitSpec, TempGitRepo


def test_scripted_commits_and_metadata(temp_repo: TempGitRepo) -> None:
    hashes = temp_repo.script(
        [
            CommitSpec(
                message="Initial commit",
                files={"app.py": "def greet():\n    return 'hi'\n"},
                author="Alice <alice@example.com>",
                date="2026-01-01T10:00:00+00:00",
            ),
            CommitSpec(
                message="Update greet",
                files={"app.py": "def greet():\n    return 'hello'\n"},
                author="Bob <bob@example.com>",
                date="2026-01-02T12:00:00+00:00",
            ),
        ]
    )

    assert len(hashes) == 2
    log = temp_repo.git("log", "--format=%H|%an|%s").stdout.strip().splitlines()
    assert log == [
        f"{hashes[1]}|Bob|Update greet",
        f"{hashes[0]}|Alice|Initial commit",
    ]


def test_branch_merge_rename_and_working_tree(temp_repo: TempGitRepo) -> None:
    temp_repo.commit("Init", files={"a.py": "x = 1\n"})
    temp_repo.branch("feature")
    temp_repo.commit("Add b", files={"b.py": "y = 2\n"})
    temp_repo.checkout("main")
    merge_sha = temp_repo.merge("feature", message="Merge feature")

    parents = temp_repo.git("rev-list", "--parents", "-n", "1", merge_sha).stdout.split()
    assert len(parents) == 3

    temp_repo.rename("a.py", "a_renamed.py")
    temp_repo.commit("Rename a")
    assert temp_repo.path("a_renamed.py").exists()
    assert not temp_repo.path("a.py").exists()

    # Unstaged + untracked + binary helpers
    temp_repo.write("a_renamed.py", "x = 99\n")
    temp_repo.write("untracked.py", "z = 3\n")
    temp_repo.write_bytes("blob.bin", b"\x00\x01\x02\xff")

    status = temp_repo.git("status", "--short").stdout
    assert " M a_renamed.py" in status
    assert "?? untracked.py" in status
    assert "?? blob.bin" in status


def test_make_repo_creates_independent_repos(make_repo) -> None:
    repo_one = make_repo("one")
    repo_two = make_repo("two")

    h1 = repo_one.commit("First", files={"one.txt": "1\n"})
    h2 = repo_two.commit("Second", files={"two.txt": "2\n"})

    assert repo_one.root != repo_two.root
    assert h1 != h2
    assert repo_one.path("one.txt").exists()
    assert not repo_one.path("two.txt").exists()

