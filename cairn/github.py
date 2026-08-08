"""Read-only GitHub queries about the single PR belonging to an issue's branch.

Single responsibility: answer the two questions the build and ship phases need
-- "is there already a PR for this branch, and is it up to date with local
HEAD?" and "what review feedback on it is still unresolved?" Nothing in this
module writes to GitHub: phases.ship() is what opens a PR, and nothing anywhere
merges one.

Why a branch identifies the PR, rather than a Linear attachment: ship() opens
the PR from the issue's worktree branch, so branch -> PR is an identity the
pipeline already maintains, and reading it needs no extra Linear schema. This
encodes the workflow's own rule -- one task, one PR. A PR opened by hand on
some *other* branch is therefore not visible here. That's a deliberate limit
(adopting a foreign branch into an issue's worktree is a different feature),
not an oversight.

What counts as "unresolved", since GitHub models human feedback three ways:

  - **review threads** -- inline comments anchored to a diff hunk, carrying an
    `isResolved` flag. That flag is exactly what the "dismiss" step in the
    workflow flips, so only threads with isResolved=false are returned.
  - **reviews with state CHANGES_REQUESTED** -- a top-level verdict with a
    body and no resolved flag of its own. Treated as unresolved until the same
    author submits a later APPROVED review, which is GitHub's own way of
    superseding one.
  - **plain issue-level comments on the PR** -- excluded. They carry no
    resolution state at all, so nothing can distinguish an addressed one from
    an open one, and replaying every one of them on every rework round would
    grow the build prompt without bound.

A `gh` failure raises rather than degrading to "no PR". Treating an auth or
network error as "no PR found" would tell the build phase this is new work,
and it would rewrite from scratch over the top of a human's review feedback --
the single most expensive way this module could be wrong.
"""

from __future__ import annotations

import hashlib
import json
import subprocess
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Callable

GH_TIMEOUT_S = 120

_PR_QUERY = """
query($owner: String!, $name: String!, $branch: String!) {
  repository(owner: $owner, name: $name) {
    pullRequests(headRefName: $branch, states: OPEN, first: 1) {
      nodes {
        number
        url
        headRefOid
        reviewThreads(first: 100) {
          nodes {
            isResolved
            isOutdated
            path
            line
            comments(first: 20) {
              nodes { author { login } body }
            }
          }
        }
        reviews(first: 100) {
          nodes { author { login } state body submittedAt }
        }
      }
    }
  }
}
"""


class GitHubError(Exception):
    """A `gh` invocation failed, timed out, or returned something unparseable.
    Expected-and-actionable (gh not installed, not authenticated, no remote),
    so cli.py and reconcile.py report it cleanly rather than as a traceback."""


@dataclass(frozen=True)
class Feedback:
    """One unresolved piece of human review feedback on the PR."""

    kind: str  # "thread" | "changes_requested"
    author: str
    body: str
    path: str | None = None
    line: int | None = None
    outdated: bool = False


@dataclass(frozen=True)
class PullRequest:
    number: int
    url: str
    head_sha: str
    feedback: tuple[Feedback, ...]


GhRunner = Callable[[list[str], Path, int], subprocess.CompletedProcess]


def run_gh(args: list[str], cwd: Path, timeout_s: int) -> subprocess.CompletedProcess:
    """The one place a `gh` process is actually spawned. Injectable everywhere
    below so tests never shell out."""
    try:
        return subprocess.run(
            ["gh", *args], cwd=str(cwd), capture_output=True, text=True, timeout=timeout_s
        )
    except FileNotFoundError as e:
        raise GitHubError("`gh` is not installed or not on PATH") from e
    except subprocess.TimeoutExpired as e:
        raise GitHubError(f"gh {' '.join(args)} timed out after {timeout_s}s") from e


def _gh_json(args: list[str], cwd: Path, runner: GhRunner) -> Any:
    result = runner(args, cwd, GH_TIMEOUT_S)
    if result.returncode != 0:
        raise GitHubError(f"gh {' '.join(args)} failed (exit {result.returncode}): {result.stderr.strip()}")
    try:
        return json.loads(result.stdout)
    except json.JSONDecodeError as e:
        raise GitHubError(f"gh {' '.join(args)} returned unparseable JSON: {e}") from e


def repo_slug(cwd: Path, runner: GhRunner = run_gh) -> tuple[str, str]:
    """(owner, name) for the repository `cwd` belongs to."""
    data = _gh_json(["repo", "view", "--json", "owner,name"], cwd, runner)
    owner = (data.get("owner") or {}).get("login")
    name = data.get("name")
    if not owner or not name:
        raise GitHubError(f"could not determine owner/name from `gh repo view` in {cwd}")
    return owner, name


def pr_for_branch(cwd: Path, branch: str, runner: GhRunner = run_gh) -> PullRequest | None:
    """The open PR whose head is `branch`, or None if there isn't one.

    None means "no PR exists" and nothing else -- every failure mode on the way
    to that answer raises GitHubError instead (see the module docstring)."""
    owner, name = repo_slug(cwd, runner)
    data = _gh_json(
        [
            "api", "graphql",
            "-f", f"query={_PR_QUERY}",
            "-f", f"owner={owner}",
            "-f", f"name={name}",
            "-f", f"branch={branch}",
        ],
        cwd,
        runner,
    )

    if isinstance(data, dict) and data.get("errors"):
        raise GitHubError(f"GitHub GraphQL returned errors: {data['errors']}")

    try:
        nodes = data["data"]["repository"]["pullRequests"]["nodes"]
    except (KeyError, TypeError) as e:
        raise GitHubError(f"unexpected GitHub GraphQL response shape: {e}") from e

    if not nodes:
        return None
    node = nodes[0]

    return PullRequest(
        number=node["number"],
        url=node["url"],
        head_sha=node["headRefOid"],
        feedback=tuple(_unresolved_threads(node) + _changes_requested(node)),
    )


def _login(container: dict | None) -> str:
    author = (container or {}).get("author") or {}
    return author.get("login") or "unknown"


def _unresolved_threads(node: dict) -> list[Feedback]:
    out: list[Feedback] = []
    for thread in (node.get("reviewThreads") or {}).get("nodes") or []:
        if thread.get("isResolved"):
            continue
        comments = (thread.get("comments") or {}).get("nodes") or []
        if not comments:
            continue
        # The whole thread, not just its root: a reply is usually where the
        # reviewer refines what they actually want changed.
        body = "\n".join(f"@{_login(c)}: {(c.get('body') or '').strip()}" for c in comments)
        out.append(
            Feedback(
                kind="thread",
                author=_login(comments[0]),
                body=body,
                path=thread.get("path"),
                line=thread.get("line"),
                outdated=bool(thread.get("isOutdated")),
            )
        )
    return out


def _changes_requested(node: dict) -> list[Feedback]:
    """CHANGES_REQUESTED reviews whose author has not since approved.

    Reviews are ordered by submittedAt so "has not since approved" is decided
    by each author's *latest* review, which is how GitHub itself resolves a
    changes-requested block."""
    reviews = sorted(
        (node.get("reviews") or {}).get("nodes") or [],
        key=lambda r: r.get("submittedAt") or "",
    )

    latest_state: dict[str, str] = {}
    latest_body: dict[str, str] = {}
    for review in reviews:
        state = review.get("state")
        if state not in ("APPROVED", "CHANGES_REQUESTED"):
            continue  # COMMENTED / PENDING / DISMISSED carry no verdict to supersede
        author = _login(review)
        latest_state[author] = state
        if state == "CHANGES_REQUESTED":
            latest_body[author] = (review.get("body") or "").strip()

    return [
        Feedback(kind="changes_requested", author=author, body=latest_body.get(author, ""))
        for author, state in sorted(latest_state.items())
        if state == "CHANGES_REQUESTED" and latest_body.get(author)
    ]


def feedback_hash(feedback: tuple[Feedback, ...]) -> str:
    """Stable sha256 over a PR's unresolved feedback.

    Mirrors worktree.diff_hash()'s role for the review guard: it is the single
    source of truth for "has the human said something new since the last
    build?", so reconcile.py's build guard and phases.build()'s recording of
    what it acted on can never drift apart. Sorted, so GitHub returning the
    same threads in a different order is not mistaken for new feedback.
    """
    payload = sorted(
        f"{f.kind}\x1f{f.author}\x1f{f.path}\x1f{f.line}\x1f{f.body}" for f in feedback
    )
    return hashlib.sha256("\x1e".join(payload).encode()).hexdigest()
