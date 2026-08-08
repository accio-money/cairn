"""Give each issue an isolated git worktree, and clean up after itself.

Design decisions worth spelling out:

- Every git invocation branches from `origin/<base_branch>`, never the local
  `<base_branch>` ref. `ensure()` always runs `git fetch origin` first and then
  reads `origin/<base_branch>` -- never a local branch, which could be stale
  (behind origin) if the repo checkout hasn't pulled recently. `diff()`,
  `changed_files()`, and `has_commits()` apply the same rule for the same
  reason: comparing against a stale local base branch would misreport a
  worktree's changes (either hiding upstream commits that already landed, or
  showing them as if they were this branch's own work).

- Worktrees live at `<repo_path>/../.cairn-worktrees/<identifier>` -- a sibling
  of the repo, never inside it, so they can't be swept up by the repo's own
  .gitignore/clean rules and don't pollute `git status` in the main checkout.

- If a worktree is already registered at the expected path, it's returned
  as-is *only* if it's on the branch we'd have created -- if it's on some
  other branch (or detached), `ensure()` raises rather than silently reusing
  it, since silently continuing on the wrong branch would mean writing a
  worker's commits onto the wrong issue's history.

- All git calls go through `_git()`. No `shell=True`, no `git push` anywhere
  in this module -- pushing is somebody else's job.
"""

from __future__ import annotations

import hashlib
import subprocess
from pathlib import Path

from .linear import Issue

WORKTREES_DIRNAME = ".cairn-worktrees"

# Every other subprocess in this codebase is bounded (run.py's timeout_s,
# gates.py's check_timeout_s, github.py's GH_TIMEOUT_S) -- git was the one
# exception, and it's the one on the hot path of every reconcile guard
# (ensure() runs `git fetch origin` on every pass, for every issue). A stalled
# fetch -- a passphrase-protected SSH remote prompting on stdin nothing ever
# answers, a connection that hangs without an RST -- would otherwise block the
# reconciler forever with nothing logged.
_GIT_TIMEOUT_S = 120


class WorktreeError(Exception):
    """Raised on any git failure or worktree-state conflict."""

    def __init__(self, message: str, stderr: str = ""):
        self.stderr = stderr
        super().__init__(message)


def _git(args: list[str], cwd: Path | str, timeout_s: int = _GIT_TIMEOUT_S) -> subprocess.CompletedProcess:
    try:
        result = subprocess.run(
            ["git", *args],
            cwd=str(cwd),
            capture_output=True,
            text=True,
            timeout=timeout_s,
        )
    except subprocess.TimeoutExpired as e:
        raise WorktreeError(
            f"git {' '.join(args)} timed out after {timeout_s}s in {cwd}", stderr=e.stderr or ""
        ) from e
    if result.returncode != 0:
        raise WorktreeError(
            f"git {' '.join(args)} failed in {cwd} (exit {result.returncode}): {result.stderr.strip()}",
            stderr=result.stderr,
        )
    return result


def _origin_ref(base_branch: str) -> str:
    return f"origin/{base_branch}"


def _find_worktree(repo_path: Path, worktree_path: Path) -> dict[str, str] | None:
    """Return the `git worktree list --porcelain` block for worktree_path, or None."""
    result = _git(["worktree", "list", "--porcelain"], cwd=repo_path)
    target = worktree_path.resolve()

    for block in result.stdout.strip("\n").split("\n\n"):
        if not block.strip():
            continue
        fields: dict[str, str] = {}
        for line in block.splitlines():
            key, _, value = line.partition(" ")
            fields[key] = value
        block_path = fields.get("worktree")
        if block_path is not None and Path(block_path).resolve() == target:
            return fields
    return None


def _git_common_dir(path: Path) -> Path:
    result = _git(["rev-parse", "--git-common-dir"], cwd=path)
    common_dir = Path(result.stdout.strip())
    if not common_dir.is_absolute():
        common_dir = path / common_dir
    return common_dir.resolve()


def ensure(issue: Issue, repo_path: Path | str, base_branch: str) -> Path:
    repo_path = Path(repo_path).resolve()
    _git(["fetch", "origin"], cwd=repo_path)

    origin_ref = _origin_ref(base_branch)
    # Confirms base_branch is real *and* that we're reading state from the
    # fetch that just happened, not whatever the local ref happened to be.
    _git(["rev-parse", "--verify", origin_ref], cwd=repo_path)

    branch_name = issue.branch_name.strip() if issue.branch_name else ""
    if not branch_name:
        branch_name = f"cairn/{issue.identifier.lower()}"

    worktree_path = repo_path.parent / WORKTREES_DIRNAME / issue.identifier

    existing = _find_worktree(repo_path, worktree_path)
    if existing is not None:
        branch_ref = existing.get("branch")
        if branch_ref:
            current_branch = (
                branch_ref[len("refs/heads/"):] if branch_ref.startswith("refs/heads/") else branch_ref
            )
        else:
            current_branch = None  # detached HEAD

        if current_branch == branch_name:
            return worktree_path

        current_branch_desc = repr(current_branch) if current_branch else "HEAD (detached)"
        raise WorktreeError(
            f"worktree at {worktree_path} already exists on branch {current_branch_desc}, "
            f"expected {branch_name!r} -- refusing to silently reuse it"
        )

    if worktree_path.exists():
        raise WorktreeError(
            f"{worktree_path} exists but is not a registered git worktree of {repo_path}; "
            "remove it manually before retrying"
        )

    worktree_path.parent.mkdir(parents=True, exist_ok=True)
    _git(["worktree", "add", "-b", branch_name, str(worktree_path), origin_ref], cwd=repo_path)
    return worktree_path


def diff(path: Path | str, base_branch: str) -> str:
    # `A...B` is git's own "diff against the merge-base of A and B" form --
    # exactly what's needed here instead of a naive HEAD~1 diff, which would
    # only show the most recent commit rather than everything since the
    # branch point.
    result = _git(["diff", f"{_origin_ref(base_branch)}...HEAD"], cwd=path)
    return result.stdout


def diff_hash(path: Path | str, base_branch: str) -> str:
    """sha256 of diff()'s output. The single source of truth for hashing a
    worktree's diff -- both phases.review() (recording what it just reviewed)
    and reconcile.py's review guard (deciding whether a re-review is needed)
    call this rather than each hashing diff() text themselves, so the two can
    never drift out of sync with each other."""
    return hashlib.sha256(diff(path, base_branch).encode()).hexdigest()


def changed_files(path: Path | str, base_branch: str) -> list[str]:
    result = _git(["diff", "--name-only", f"{_origin_ref(base_branch)}...HEAD"], cwd=path)
    return [line for line in result.stdout.splitlines() if line]


def has_commits(path: Path | str, base_branch: str) -> bool:
    # `A..B` (two dots) counts commits reachable from B (HEAD) but not from A
    # (origin/base) -- i.e. commits made since the branch point.
    result = _git(["rev-list", "--count", f"{_origin_ref(base_branch)}..HEAD"], cwd=path)
    return int(result.stdout.strip()) > 0


def dirty(path: Path | str, paths: list[str] | None = None) -> bool:
    args = ["status", "--porcelain"]
    if paths:
        args += ["--", *paths]
    result = _git(args, cwd=path)
    return bool(result.stdout.strip())


def head_sha(path: Path | str) -> str:
    """Full sha of the worktree's HEAD. Compared against the PR's headRefOid
    to tell whether an already-open PR is showing the current work or commits
    that have since been superseded."""
    result = _git(["rev-parse", "HEAD"], cwd=path)
    return result.stdout.strip()


def current_branch(path: Path | str) -> str:
    result = _git(["rev-parse", "--abbrev-ref", "HEAD"], cwd=path)
    return result.stdout.strip()


def tracked_files(path: Path | str) -> list[str]:
    """Files in the index (staged or already committed)."""
    result = _git(["ls-files"], cwd=path)
    return [line for line in result.stdout.splitlines() if line]


def committed_files(path: Path | str) -> list[str]:
    """Files actually present in HEAD's tree -- unlike tracked_files(), this
    excludes anything merely staged but not yet committed."""
    result = _git(["ls-tree", "-r", "HEAD", "--name-only"], cwd=path)
    return [line for line in result.stdout.splitlines() if line]


def commit(path: Path | str, message: str, paths: list[str] | None = None) -> None:
    """Stage and commit on the worktree's current branch. `paths` (relative to
    `path`) stages just those files; omitted stages everything changed under
    the worktree (`git add -A`)."""
    if paths:
        _git(["add", *paths], cwd=path)
    else:
        _git(["add", "-A"], cwd=path)
    _git(["commit", "-m", message], cwd=path)


def remove(path: Path | str, force: bool = False) -> None:
    path = Path(path).resolve()
    if not path.exists():
        raise WorktreeError(f"no worktree at {path}")

    if not force and dirty(path):
        raise WorktreeError(
            f"worktree at {path} has uncommitted changes; refusing to remove without force=True"
        )

    # `git worktree remove` must be run against the shared repository, not
    # necessarily from inside the worktree being removed -- resolve the
    # common .git dir (shared across all worktrees) and run it from its
    # parent, which is the main repo's working directory.
    main_repo = _git_common_dir(path).parent
    args = ["worktree", "remove", str(path)]
    if force:
        args.append("--force")
    _git(args, cwd=main_repo)
