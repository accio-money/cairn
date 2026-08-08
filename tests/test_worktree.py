"""Tests for cairn.worktree. Every test runs against a real temporary git repo
(a bare "origin" plus a clone of it) -- no mocking of git itself."""

from __future__ import annotations

import subprocess
from pathlib import Path

import pytest

from cairn import worktree
from cairn.linear import Issue


def _run(args: list[str], cwd: Path) -> subprocess.CompletedProcess:
    result = subprocess.run(["git", *args], cwd=str(cwd), capture_output=True, text=True)
    assert result.returncode == 0, f"git {' '.join(args)} failed: {result.stderr}"
    return result


def _configure_identity(repo_dir: Path) -> None:
    _run(["config", "user.email", "test@example.com"], repo_dir)
    _run(["config", "user.name", "Test User"], repo_dir)


def _write_and_commit(repo_dir: Path, filename: str, content: str, message: str) -> None:
    (repo_dir / filename).write_text(content)
    _run(["add", filename], repo_dir)
    _run(["commit", "-m", message], repo_dir)


def _make_issue(identifier: str, branch_name: str = "") -> Issue:
    return Issue(
        id=f"uuid-{identifier}",
        identifier=identifier,
        title=f"Title for {identifier}",
        description=None,
        state_name="Todo",
        state_type="unstarted",
        assignee_name=None,
        labels=(),
        branch_name=branch_name,
        url=f"https://linear.app/x/{identifier}",
    )


def _current_branch(worktree_path: Path) -> str:
    return _run(["rev-parse", "--abbrev-ref", "HEAD"], worktree_path).stdout.strip()


@pytest.fixture
def repo(tmp_path):
    """A bare `origin` repo plus a clone (`repo_dir`) with origin configured,
    matching a real checkout that `cairn` would operate on. `repo_dir` is nested
    one level so its parent (where .cairn-worktrees lands) doesn't collide with
    `origin.git` or the seeding clone.
    """
    origin_dir = tmp_path / "origin.git"
    _run(["init", "--bare", "-b", "main", str(origin_dir)], tmp_path)

    seed_dir = tmp_path / "seed"
    _run(["clone", str(origin_dir), str(seed_dir)], tmp_path)
    _configure_identity(seed_dir)
    _write_and_commit(seed_dir, "README.md", "hello\n", "initial commit")
    _run(["push", "origin", "main"], seed_dir)

    workspace = tmp_path / "workspace"
    workspace.mkdir()
    repo_dir = workspace / "eng-repo"
    _run(["clone", str(origin_dir), str(repo_dir)], tmp_path)
    _configure_identity(repo_dir)

    return {"origin": origin_dir, "seed": seed_dir, "repo": repo_dir}


# -- ensure: layout, branch naming, idempotency -----------------------------


def test_ensure_creates_worktree_outside_repo_using_linear_branch_name(repo):
    repo_dir = repo["repo"]
    issue = _make_issue("ENG-142", branch_name="feature/eng-142-cool-thing")

    path = worktree.ensure(issue, repo_dir, "main")

    assert path == (repo_dir.parent / ".cairn-worktrees" / "ENG-142")
    assert path.exists()
    assert repo_dir not in path.parents or path.parent != repo_dir  # not nested inside the repo
    assert repo_dir.resolve() not in path.resolve().parents
    assert _current_branch(path) == "feature/eng-142-cool-thing"


def test_ensure_falls_back_to_cairn_prefix_when_no_branch_name_suggested(repo):
    repo_dir = repo["repo"]
    issue = _make_issue("ENG-7", branch_name="")

    path = worktree.ensure(issue, repo_dir, "main")

    assert _current_branch(path) == "cairn/eng-7"


def test_ensure_is_idempotent_on_matching_branch(repo):
    repo_dir = repo["repo"]
    issue = _make_issue("ENG-1", branch_name="cairn/eng-1")

    first = worktree.ensure(issue, repo_dir, "main")
    second = worktree.ensure(issue, repo_dir, "main")

    assert first == second
    listing = _run(["worktree", "list"], repo_dir).stdout
    assert listing.count("ENG-1") == 1


def test_ensure_raises_on_unknown_base_branch(repo):
    repo_dir = repo["repo"]
    issue = _make_issue("ENG-1")

    with pytest.raises(worktree.WorktreeError, match="main-does-not-exist"):
        worktree.ensure(issue, repo_dir, "main-does-not-exist")


# -- the required "already exists on wrong branch" case ----------------------


def test_ensure_raises_if_existing_worktree_on_different_branch(repo):
    repo_dir = repo["repo"]

    first_issue = _make_issue("ENG-1", branch_name="cairn/eng-1-first")
    worktree.ensure(first_issue, repo_dir, "main")

    second_issue = _make_issue("ENG-1", branch_name="cairn/eng-1-second")
    with pytest.raises(worktree.WorktreeError) as exc_info:
        worktree.ensure(second_issue, repo_dir, "main")

    message = str(exc_info.value)
    assert "cairn/eng-1-first" in message
    assert "cairn/eng-1-second" in message

    # and the original worktree must be untouched -- still on its own branch
    path = repo_dir.parent / ".cairn-worktrees" / "ENG-1"
    assert _current_branch(path) == "cairn/eng-1-first"


def test_ensure_raises_if_path_exists_but_is_not_a_registered_worktree(repo):
    repo_dir = repo["repo"]
    stray = repo_dir.parent / ".cairn-worktrees" / "ENG-9"
    stray.mkdir(parents=True)
    (stray / "leftover.txt").write_text("not a worktree")

    issue = _make_issue("ENG-9")
    with pytest.raises(worktree.WorktreeError, match="not a registered git worktree"):
        worktree.ensure(issue, repo_dir, "main")


# -- fetch-before-branch: never branch from stale local state ----------------


def test_ensure_branches_from_fresh_origin_not_stale_local_main(repo):
    repo_dir, seed_dir = repo["repo"], repo["seed"]

    # Advance origin's main *without* repo_dir ever fetching it, so repo_dir's
    # local `main` is now behind origin/main.
    _write_and_commit(seed_dir, "upstream_only.txt", "new upstream work\n", "advance main upstream")
    _run(["push", "origin", "main"], seed_dir)

    issue = _make_issue("ENG-5", branch_name="cairn/eng-5")
    path = worktree.ensure(issue, repo_dir, "main")

    # The new branch must start at the *latest* origin/main, not repo_dir's
    # stale local main -- proven by the upstream-only file being present.
    assert (path / "upstream_only.txt").exists()


# -- diff / changed_files: merge-base, not HEAD~1 -----------------------------


def test_diff_uses_merge_base_not_head_minus_one(repo):
    repo_dir = repo["repo"]
    issue = _make_issue("ENG-3", branch_name="cairn/eng-3")
    path = worktree.ensure(issue, repo_dir, "main")
    _configure_identity(path)

    # Two commits on the branch. A HEAD~1 diff would only ever show the
    # second commit's file; a merge-base diff shows both.
    _write_and_commit(path, "a.txt", "a\n", "add a")
    _write_and_commit(path, "b.txt", "b\n", "add b")

    files = worktree.changed_files(path, "main")
    assert set(files) == {"a.txt", "b.txt"}

    text = worktree.diff(path, "main")
    assert "a.txt" in text
    assert "b.txt" in text


def test_diff_against_merge_base_ignores_upstream_commits_made_after_branching(repo):
    """If diff used the local (post-fetch, but pre-branch-commit) base ref
    incorrectly, or a plain two-ref diff instead of merge-base, upstream
    commits landing on main after the branch point could leak into the
    reported diff. They must not."""
    repo_dir, seed_dir = repo["repo"], repo["seed"]
    issue = _make_issue("ENG-4", branch_name="cairn/eng-4")
    path = worktree.ensure(issue, repo_dir, "main")
    _configure_identity(path)

    _write_and_commit(path, "mine.txt", "mine\n", "my change")

    # Upstream advances main independently after the branch was cut.
    _write_and_commit(seed_dir, "upstream_after_branch.txt", "upstream\n", "upstream advances")
    _run(["push", "origin", "main"], seed_dir)
    _run(["fetch", "origin"], path)

    files = worktree.changed_files(path, "main")
    assert files == ["mine.txt"]


# -- has_commits ---------------------------------------------------------------


def test_has_commits_false_until_a_commit_is_made(repo):
    repo_dir = repo["repo"]
    issue = _make_issue("ENG-6", branch_name="cairn/eng-6")
    path = worktree.ensure(issue, repo_dir, "main")
    _configure_identity(path)

    assert worktree.has_commits(path, "main") is False

    _write_and_commit(path, "x.txt", "x\n", "add x")
    assert worktree.has_commits(path, "main") is True


# -- dirty ------------------------------------------------------------------


def test_dirty_reflects_uncommitted_and_untracked_changes(repo):
    repo_dir = repo["repo"]
    issue = _make_issue("ENG-8", branch_name="cairn/eng-8")
    path = worktree.ensure(issue, repo_dir, "main")
    _configure_identity(path)

    assert worktree.dirty(path) is False

    (path / "untracked.txt").write_text("oops\n")
    assert worktree.dirty(path) is True


# -- remove -------------------------------------------------------------------


def test_remove_refuses_when_dirty_without_force(repo):
    repo_dir = repo["repo"]
    issue = _make_issue("ENG-2", branch_name="cairn/eng-2")
    path = worktree.ensure(issue, repo_dir, "main")
    (path / "scratch.txt").write_text("wip\n")

    with pytest.raises(worktree.WorktreeError, match="uncommitted"):
        worktree.remove(path)

    assert path.exists()


def test_remove_succeeds_when_clean(repo):
    repo_dir = repo["repo"]
    issue = _make_issue("ENG-10", branch_name="cairn/eng-10")
    path = worktree.ensure(issue, repo_dir, "main")

    worktree.remove(path)

    assert not path.exists()
    listing = _run(["worktree", "list"], repo_dir).stdout
    assert "ENG-10" not in listing


def test_remove_with_force_removes_dirty_worktree(repo):
    repo_dir = repo["repo"]
    issue = _make_issue("ENG-11", branch_name="cairn/eng-11")
    path = worktree.ensure(issue, repo_dir, "main")
    (path / "scratch.txt").write_text("wip\n")

    worktree.remove(path, force=True)

    assert not path.exists()


def test_remove_nonexistent_path_raises(repo):
    repo_dir = repo["repo"]
    ghost = repo_dir.parent / ".cairn-worktrees" / "ENG-999"
    with pytest.raises(worktree.WorktreeError, match="no worktree"):
        worktree.remove(ghost)


# -- _git: no shell=True, stderr attached -------------------------------------


def test_git_helper_raises_with_stderr_attached(repo):
    repo_dir = repo["repo"]
    with pytest.raises(worktree.WorktreeError) as exc_info:
        worktree._git(["not-a-real-git-command"], cwd=repo_dir)
    assert exc_info.value.stderr
