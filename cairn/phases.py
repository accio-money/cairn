"""spec/build/review/ship: fetch state, render a prompt, call run.invoke, write
artifacts, update Linear. cli.py stays argument handling; the phase logic lives
here.

Design decisions worth spelling out:

- Override resolution follows the task spec's wording *per phase*, literally --
  it does not invent a uniform policy across phases:
    * spec:   worker/model always come from config.workers.spec -- never
              overridden. ("run with worker=config.workers.spec")
    * build:  only `model` is override-aware (override > config.workers.build
              > error). `worker` is always config.workers.build.cmd.
    * review: only `max_review_iterations` is override-aware (override >
              config.budget_max_review_iterations). worker/model always come
              from config.workers.review.
  Every phase that invokes a worker still calls linear.parse_overrides() up
  front regardless of which fields it actually consumes, so a malformed
  ```cairn block fails loud immediately rather than only surfacing when a later
  phase happens to read the field with the typo.
  A per-issue `worker` override is therefore parsed and validated but never
  actually applied anywhere -- the task only specifies override-application
  for build's model and review's max_review_iterations. If per-issue worker
  overrides should apply somewhere, that's a follow-up, not inferred here.

- review() runs cairn/gates.py's deterministic checks *before* it invokes a
  model, and returns without invoking one at all if they fail. A gate
  rejection is recorded as a real (failed, $0.00) review run row rather than
  as a separate concept, so it flows through every path a model rejection
  already has: build() reads its findings as rework context, `cairn metrics`
  counts it as a first-pass failure, and `cairn status` shows the attempt.

- review's allowed_tools is `run.SAFE_READ_ONLY_TOOLS` (Read/Glob/Grep) only,
  *not* "read + git diff" as the task's safety-requirements section suggests.
  run.py's own read_only assertion (built and hardened in an earlier task)
  hard-rejects anything outside that exact set for read_only=True runs --
  Bash (the only way to run `git diff` as a tool) is deliberately excluded
  there because it's unrestricted. Loosening that boundary for one narrow
  case felt worse than the alternative: the merge-base diff is already
  computed by worktree.diff() and handed to the prompt as `${diff}`, so the
  reviewer never needs to run git itself to see it.

- build's "worker made no commits -> mark failed" does not retroactively flip
  the run.py/store.py row from 'ok' to 'failed'. That row means "the claude/
  codex process ran without error and cost X" -- which is true regardless of
  whether the business rule "a build must produce commits" was met. Store
  rows are a record of what the process did, not phases.py's verdict on it;
  phases.build() raises PhaseError (which is what actually fails the `cairn
  build` command) without lying about the underlying run.

- Every Linear write goes through comment_if_new (skip a byte-identical
  duplicate) so each phase is safe to run twice, per the task's explicit
  framing: "the claim lock handles concurrency, but also make the Linear
  writes idempotent." Re-running a phase after it already succeeded is not
  otherwise specially prevented (the claim lock only blocks a *concurrent*
  second run, not a later, separate invocation) -- that's consistent with the
  task's own scoping of "safe to run twice", not an oversight.

- review() records worktree.diff_hash() on its own run row (via
  store.set_diff_hash(), a metadata update, not a state transition -- the row
  is already terminal by the time invoke() returns) once a verdict is
  successfully parsed. This is what lets reconcile.py's review guard tell
  whether the code changed since the last review, per that task's guard table.

- build() is told *why* its last attempt was rejected, from the two places
  rejection can come from, rather than being left to re-derive it from the
  diff:
    * `${findings}` -- the previous review run's findings, read back from the
      store column phases.review() writes. Without this the rework loop is
      blind: the builder sees its own rejected code and the spec, and has to
      guess what was wrong.
    * `${pr_feedback}` -- unresolved review threads and un-superseded
      CHANGES_REQUESTED reviews on the branch's PR (see cairn/github.py).
  Which of the two is populated is what distinguishes the workflow's two
  cases: no PR on the branch means this is new work; a PR means the task is to
  address what a human left unresolved on it. `${mode}` states which, so the
  prompt does not have to infer it from whether a block is empty.

- ship() pushes the branch itself (`git push --set-upstream origin <branch>`),
  *unconditionally*, and then creates a PR only if one does not already exist.
  The push is not conditional on the PR being new: on a rework round the PR
  exists and its commits are stale, and skipping the push there would leave a
  human reviewing code the builder has already replaced. Neither step lives in
  worktree.py: that module's own docstring says "No git push anywhere in this
  module... pushing is somebody else's job" -- ship() is that somebody else.
  `gh pr create --head <branch>` requires the branch to already exist on the
  remote (confirmed via `gh pr create --help`: without a full push, gh prompts
  interactively for where to push, which would hang headlessly), which the
  unconditional push also satisfies. ship() never merges -- there is no code
  path in this module that calls `gh pr merge` or anything like it, and there
  must never be.
"""

from __future__ import annotations

import json
import re
import subprocess
from pathlib import Path
from string import Template
from typing import Any

from . import gates, github, linear, run, worktree
from .config import Config
from .linear import LinearClient
from .store import Store

PROMPTS_DIR = Path(__file__).parent / "prompts"

# Not sourced from config -- config.py has no per-phase timeout field, and the
# task didn't ask for one. Conservative fixed defaults instead.
SPEC_TIMEOUT_S = 600
# Halved from an hour: a build that has not converged in 30 minutes on a
# spec-sized ticket is thrashing, and buying it another 30 buys nothing. The
# cap is meant to be read as a signal to block for a human, not as headroom.
# Neither claude (this version) nor codex exposes a turn cap, so wall-clock is
# the only bound available besides the budget.
BUILD_TIMEOUT_S = 1800
REVIEW_TIMEOUT_S = 900

_BUILD_ALLOWED_TOOLS = ["Read", "Write", "Edit", "Bash", "Glob", "Grep"]
_REVIEW_ALLOWED_TOOLS = sorted(run.SAFE_READ_ONLY_TOOLS)

_MAX_TREE_ENTRIES = 300
_GH_TIMEOUT_S = 120


class PhaseError(Exception):
    """An expected, actionable phase failure (missing SPEC.md, no commits,
    unparseable review verdict, etc). Caught by cli.py and reported cleanly."""


class PhaseContext:
    def __init__(self, store: Store, config: Config, linear_client: LinearClient):
        self.store = store
        self.config = config
        self.linear = linear_client


# -- shared helpers ------------------------------------------------------------


def _repo_for_issue(config: Config, issue_id: str):
    team_key = linear.team_key_from_issue_id(issue_id)
    repo = config.repos.get(team_key)
    if repo is None:
        raise PhaseError(f"{issue_id}: no repos.{team_key} configured")
    return repo


def _setup(ctx: PhaseContext, issue_id: str):
    issue = ctx.linear.get_issue(issue_id)
    repo = _repo_for_issue(ctx.config, issue_id)
    worktree_path = worktree.ensure(issue, repo.path, repo.base_branch)
    return issue, worktree_path, repo


def _render(template_name: str, **variables: str) -> str:
    path = PROMPTS_DIR / template_name
    template = Template(path.read_text())
    try:
        return template.substitute(**variables)
    except KeyError as e:
        raise PhaseError(f"prompts/{template_name} references undefined variable {e}") from e


def _repo_tree_summary(files: list[str]) -> str:
    files = sorted(files)
    if len(files) > _MAX_TREE_ENTRIES:
        shown = files[:_MAX_TREE_ENTRIES]
        return "\n".join(shown) + f"\n... and {len(files) - _MAX_TREE_ENTRIES} more files"
    return "\n".join(files)


def _format_comments(comments: list[linear.Comment]) -> str:
    if not comments:
        return "(no comments)"
    blocks = []
    for c in comments:
        author = c.author_name or "unknown"
        blocks.append(f"### {author} ({c.created_at})\n{c.body}")
    return "\n\n".join(blocks)


def _read_if_exists(path: Path) -> str:
    return path.read_text() if path.is_file() else ""


def _resolve_model(overrides: dict[str, Any], config: Config, role: str) -> str:
    model = overrides.get("model") or config.workers[role].model
    if not model:
        raise PhaseError(f"no model resolved for workers.{role} (no override, no config default)")
    return model


def _worker_text(result: run.RunResult, issue_id: str) -> str:
    """The worker's final text response, regardless of which CLI produced it."""
    if isinstance(result.parsed, dict):
        text = result.parsed.get("result")
        if isinstance(text, str):
            return text
    elif isinstance(result.parsed, list):
        for event in reversed(result.parsed):
            item = event.get("item") if isinstance(event, dict) else None
            if isinstance(item, dict) and item.get("type") == "agent_message":
                text = item.get("text")
                if isinstance(text, str):
                    return text
    raise PhaseError(f"{issue_id}: could not extract worker response text from result")


# -- spec ------------------------------------------------------------------------


def _validate_spec(spec_text: str, issue_id: str) -> None:
    """Every structural requirement any later phase places on SPEC.md, checked
    here, at the only point where nothing has been spent yet.

    `## Problem` is ship()'s PR body, `## Technical Contract` is the scope
    gate's file list, and `## Context Pack` is what stops the build phase
    re-reading the repository from cold. All three used to be discoverable as
    missing only *after* a build and a review had been paid for. A spec is
    cheap to redo and the phases downstream of it are not, so every contract on
    its shape is enforced at the moment it is produced.

    The Context Pack is checked here rather than trusted because its absence is
    invisible downstream: a build with no excerpts to read does not fail, it
    just quietly explores the repo again and bills for it.
    """
    for heading in ("## Technical Contract", "## Context Pack"):
        if heading not in spec_text:
            raise PhaseError(
                f"{issue_id}: spec output has no '{heading}' heading -- refusing to commit"
            )
    try:
        gates.contract_files(spec_text)
    except gates.GateError as e:
        raise PhaseError(f"{issue_id}: spec output is unusable -- {e}") from e
    _extract_summary_section(spec_text, issue_id)  # raises if there is no '## Problem'


def spec(ctx: PhaseContext, issue_id: str) -> None:
    issue, worktree_path, repo = _setup(ctx, issue_id)
    linear.parse_overrides(issue, ctx.config.models_allowlist)  # validate early; see module docstring

    comments = ctx.linear.list_comments(issue_id)
    files = worktree.tracked_files(worktree_path)
    prompt = _render(
        "spec.md",
        issue_identifier=issue.identifier,
        issue_title=issue.title,
        issue_description=issue.description or "",
        issue_url=issue.url,
        comments=_format_comments(comments),
        repo_tree=_repo_tree_summary(files),
        agents_md=_read_if_exists(worktree_path / "AGENTS.md"),
        conventions_md=_read_if_exists(worktree_path / "CONVENTIONS.md"),
    )

    result = run.invoke(
        run.RunSpec(
            issue_id=issue_id,
            phase="spec",
            worker=ctx.config.workers["spec"].cmd,
            model=ctx.config.workers["spec"].model,
            env=ctx.config.workers["spec"].env,
            prompt=prompt,
            cwd=worktree_path,
            allowed_tools=sorted(run.SAFE_READ_ONLY_TOOLS),
            timeout_s=SPEC_TIMEOUT_S,
            read_only=True,  # spec must not be able to edit code
        ),
        ctx.store,
        ctx.config,
    )

    if result.is_error:
        raise PhaseError(f"{issue_id}: spec run failed: {result.error}")

    spec_text = _worker_text(result, issue_id)
    _validate_spec(spec_text, issue_id)

    (worktree_path / "SPEC.md").write_text(spec_text)
    if worktree.dirty(worktree_path, paths=["SPEC.md"]):
        worktree.commit(worktree_path, f"{issue_id}: add SPEC.md", paths=["SPEC.md"])

    branch = worktree.current_branch(worktree_path)
    ctx.linear.comment_if_new(issue_id, f"Spec ready for review on branch `{branch}`.")
    ctx.linear.set_state(issue_id, ctx.config.states.human_review)


# -- build -----------------------------------------------------------------------


def last_review_findings(store: Store, issue_id: str) -> list:
    """The findings the most recent review recorded, or [] if there are none.

    Empty means the last review passed, or no review has run yet -- review()
    only writes this column on a 'fail' verdict. A row that will not parse is
    raised on rather than skipped: it can only have got there by hand-editing
    the database, and silently building without the findings is precisely the
    blind rework this plumbing exists to prevent.
    """
    latest = store.latest_run(issue_id, "review")
    if latest is None or not latest.findings:
        return []
    try:
        data = json.loads(latest.findings)
    except json.JSONDecodeError as e:
        raise PhaseError(f"{issue_id}: stored review findings for run {latest.id} are not valid JSON: {e}") from e
    if not isinstance(data, list):
        raise PhaseError(f"{issue_id}: stored review findings for run {latest.id} are not a list")
    return data


def _format_findings_for_build(findings: list) -> str:
    if not findings:
        return "(none -- no previous review has rejected this work)"
    return "\n".join(_format_finding(f) for f in findings)


def _format_pr_feedback(pr: github.PullRequest | None) -> str:
    if pr is None:
        return "(no pull request exists for this branch -- this is new work)"
    if not pr.feedback:
        return f"PR #{pr.number} ({pr.url}) exists, with no unresolved review feedback on it."

    blocks = [f"PR #{pr.number}: {pr.url}"]
    for item in pr.feedback:
        if item.kind == "thread":
            location = item.path or "(not anchored to a file)"
            if item.line is not None:
                location += f":{item.line}"
            stale = " [outdated -- the code this was written against has since changed]" if item.outdated else ""
            blocks.append(f"### Unresolved thread on {location}{stale}\n{item.body}")
        else:
            blocks.append(f"### Changes requested by @{item.author}\n{item.body}")
    return "\n\n".join(blocks)


BLOCKED_FILENAME = "BLOCKED.md"


def _rework_block(mode: str, findings_text: str, pr_feedback_text: str, diff_text: str) -> str:
    """The whole "why you are running again" section of the build prompt,
    assembled here rather than branched on inside the template.

    str.Template has no conditionals by design, so a template cannot say "show
    this only on a rework". Composing the block in code keeps that decision
    next to the data instead of forcing the prompt to hedge with wording that
    has to make sense both when there is feedback and when there is none.
    """
    if mode == "new":
        return (
            "This is the first attempt on this branch. There is no prior work to amend "
            "and no feedback outstanding -- implement the spec from scratch."
        )

    parts = [
        "## This is a rework",
        "",
        "Commits from an earlier attempt are already on this branch. Address the feedback",
        "below on top of them. Do not restart the implementation from the spec.",
        "",
        "### Automated review findings",
        "",
        findings_text,
        "",
        "### Human feedback on the pull request",
        "",
        "Where this conflicts with the automated findings above, the human is right.",
        "",
        pr_feedback_text,
    ]
    if diff_text.strip():
        parts += ["", "### Work so far, against the base branch", "", "````diff", diff_text, "````"]
    return "\n".join(parts)


def build(ctx: PhaseContext, issue_id: str) -> None:
    issue, worktree_path, repo = _setup(ctx, issue_id)

    if "SPEC.md" not in worktree.committed_files(worktree_path):
        raise PhaseError(f"{issue_id}: SPEC.md is missing or not committed -- run 'cairn spec {issue_id}' first")

    overrides = linear.parse_overrides(issue, ctx.config.models_allowlist)
    model = _resolve_model(overrides, ctx.config, "build")

    spec_text = (worktree_path / "SPEC.md").read_text()
    files = worktree.tracked_files(worktree_path)
    diff_so_far = worktree.diff(worktree_path, repo.base_branch)

    # The three independent sources of "this was rejected, here is why". A PR on
    # the branch is what makes this a rework of existing work rather than new
    # work; a stored review finding is what makes it a rework that never got
    # as far as a PR; and commits already on the branch beyond SPEC.md/
    # BLOCKED.md are what makes it a rework even when neither of those exists
    # yet -- e.g. a previous build attempt committed part of the
    # implementation and then errored out before a review or a PR happened.
    # Without this third check the builder would be told to "implement the
    # spec from scratch" on a branch that already has its work half done.
    branch = worktree.current_branch(worktree_path)
    pr = github.pr_for_branch(worktree_path, branch)
    findings = last_review_findings(ctx.store, issue_id)
    prior_commits = [
        f for f in worktree.changed_files(worktree_path, repo.base_branch)
        if f not in ("SPEC.md", BLOCKED_FILENAME)
    ]

    max_attempts = overrides.get("max_review_iterations", ctx.config.budget_max_review_iterations)
    mode = "rework" if (pr is not None or findings or prior_commits) else "new"

    prompt = _render(
        "build.md",
        spec=spec_text,
        agents_md=_read_if_exists(worktree_path / "AGENTS.md"),
        repo_tree=_repo_tree_summary(files),
        branch=branch,
        attempt=str(ctx.store.attempts(issue_id, "build") + 1),
        max_attempts=str(max_attempts),
        mode=mode,
        rework_block=_rework_block(
            mode, _format_findings_for_build(findings), _format_pr_feedback(pr), diff_so_far
        ),
    )

    result = run.invoke(
        run.RunSpec(
            issue_id=issue_id,
            phase="build",
            worker=ctx.config.workers["build"].cmd,
            model=model,
            env=ctx.config.workers["build"].env,
            prompt=prompt,
            cwd=worktree_path,
            allowed_tools=_BUILD_ALLOWED_TOOLS,
            timeout_s=BUILD_TIMEOUT_S,
            read_only=False,
        ),
        ctx.store,
        ctx.config,
    )

    if result.is_error:
        ctx.linear.comment_if_new(issue_id, f"Build failed: {result.error}")
        raise PhaseError(f"{issue_id}: build run failed: {result.error}")

    latest_build_run = ctx.store.latest_run(issue_id, "build")
    if latest_build_run is not None:
        # Best-effort: this is context for the reviewer, not a contract on the
        # worker's output shape the way spec's and review's own calls to
        # _worker_text are. A run whose result carries commits and a $0.00-or-
        # more charge already succeeded; failing to extract a *summary* of it
        # must not un-succeed it and strand real, billed, committed work with
        # no state transition -- see the mode-determination fix in this same
        # function for what that stranding looks like on the next attempt.
        try:
            ctx.store.set_summary(latest_build_run.id, _worker_text(result, issue_id))
        except PhaseError:
            pass

    # The stop-condition protocol prompts/build.md defines: rather than guess
    # past a spec it cannot implement, the builder writes BLOCKED.md and exits.
    # Checked before the has-commits rule, because a build that got as far as
    # committing interfaces and *then* hit a contradiction is still blocked --
    # reporting that as "made no commits" would hide the actual reason.
    blocked = worktree_path / BLOCKED_FILENAME
    if blocked.is_file():
        reason = blocked.read_text().strip()
        ctx.linear.comment_if_new(issue_id, f"Build stopped -- the spec could not be implemented as written:\n\n{reason}")
        ctx.linear.set_state(issue_id, ctx.config.states.blocked)
        raise PhaseError(f"{issue_id}: build wrote {BLOCKED_FILENAME} and stopped")

    if not worktree.has_commits(worktree_path, repo.base_branch):
        ctx.linear.comment_if_new(issue_id, "Build worker completed but made no commits.")
        raise PhaseError(f"{issue_id}: build made no commits")

    # Record which PR feedback this build actually worked, and only on the
    # success path: a build that produced no commits addressed nothing, and
    # marking the feedback as handled would let it stop reconcile.py's build
    # guard from ever reopening for it.
    if latest_build_run is not None:
        ctx.store.set_pr_feedback_hash(
            latest_build_run.id, github.feedback_hash(pr.feedback if pr is not None else ())
        )

    ctx.linear.set_state(issue_id, ctx.config.states.review)


# -- review ----------------------------------------------------------------------


def review(ctx: PhaseContext, issue_id: str) -> None:
    issue, worktree_path, repo = _setup(ctx, issue_id)

    if not worktree.has_commits(worktree_path, repo.base_branch):
        raise PhaseError(f"{issue_id}: no commits to review -- run 'cairn build {issue_id}' first")
    if "SPEC.md" not in worktree.committed_files(worktree_path):
        raise PhaseError(f"{issue_id}: SPEC.md is missing or not committed -- run 'cairn spec {issue_id}' first")

    overrides = linear.parse_overrides(issue, ctx.config.models_allowlist)
    max_iterations = overrides.get("max_review_iterations", ctx.config.budget_max_review_iterations)

    # Whether the build this review covers is the last one the build guard
    # will ever allow (cairn/reconcile.py's _build_guard permits a build only
    # while attempts < max_iterations). This is NOT a reason to skip the
    # review -- a pass here still ships -- it only changes what a *rejection*
    # does below: a rejection with attempts still to spare goes back to
    # development for another build; a rejection with none left must notify a
    # human instead of silently returning to a state no guard will ever act
    # on again.
    at_last_attempt = ctx.store.attempts(issue_id, "build") >= max_iterations

    spec_text = (worktree_path / "SPEC.md").read_text()
    diff_text = worktree.diff(worktree_path, repo.base_branch)
    changed = worktree.changed_files(worktree_path, repo.base_branch)

    # Deterministic gates first. A diff that is out of scope, oversized, or
    # does not compile is rejected here for free -- invoking the reviewer to
    # discover a compile error costs a full-diff model call to learn something
    # `make test` already knows.
    # A GateError is an environment failure, not a verdict -- it must not reach
    # the builder as "your code is wrong" (see gates.py). Surface it to the
    # human who can actually fix it and let it fail the phase; the issue stays
    # in review and no build attempt is burned.
    try:
        gate = _evaluate_gates(ctx, repo, worktree_path, changed, diff_text, spec_text)
    except gates.GateError as e:
        ctx.linear.comment_if_new(issue_id, f"Checks could not run -- this is an environment problem, not the diff:\n\n{e}")
        raise

    if not gate.passed:
        _record_gate_rejection(ctx, issue_id, list(gate.failures), worktree.diff_hash(worktree_path, repo.base_branch))
        ctx.linear.comment_if_new(issue_id, _format_findings(list(gate.failures)))
        _reject(ctx, issue_id, at_last_attempt)
        return

    last_build = ctx.store.latest_run(issue_id, "build")
    prompt = _render(
        "review.md",
        spec=spec_text,
        agents_md=_read_if_exists(worktree_path / "AGENTS.md"),
        diff=diff_text,
        changed_files="\n".join(changed),
        build_summary=(last_build.summary if last_build and last_build.summary else "(none recorded)"),
        blocked_block=_blocked_block(worktree_path),
    )

    result = run.invoke(
        run.RunSpec(
            issue_id=issue_id,
            phase="review",
            worker=ctx.config.workers["review"].cmd,
            model=ctx.config.workers["review"].model,
            env=ctx.config.workers["review"].env,
            prompt=prompt,
            cwd=worktree_path,
            allowed_tools=_REVIEW_ALLOWED_TOOLS,
            timeout_s=REVIEW_TIMEOUT_S,
            read_only=True,
        ),
        ctx.store,
        ctx.config,
    )

    if result.is_error:
        raise PhaseError(f"{issue_id}: review run failed: {result.error}")

    verdict, findings = _parse_review_verdict(result, issue_id)

    # Record what was actually reviewed *after* a verdict was successfully
    # parsed -- not on an infra-level failure above, where we never actually
    # produced a verdict for this diff. reconcile.py's review guard compares
    # against this to skip re-reviewing an issue whose code hasn't changed.
    latest_review_run = ctx.store.latest_run(issue_id, "review")
    if latest_review_run is not None:
        ctx.store.set_diff_hash(latest_review_run.id, worktree.diff_hash(worktree_path, repo.base_branch))
        # Both outcomes: this is the only durable record of what the reviewer
        # decided, and `cairn metrics` needs the passes as much as the failures.
        ctx.store.set_verdict(latest_review_run.id, verdict)
        # Only on 'fail': this column exists so the *next* build can be told
        # why its work was rejected, and a passing review has nothing to say
        # to it. Writing findings on a pass would make an already-accepted
        # nitpick look like an outstanding rejection on a later rework round.
        if verdict == "fail":
            ctx.store.set_findings(latest_review_run.id, json.dumps(findings))

    if verdict == "pass":
        ctx.linear.set_state(issue_id, ctx.config.states.ready_to_merge)
    else:
        ctx.linear.comment_if_new(issue_id, _format_findings(findings))
        _reject(ctx, issue_id, at_last_attempt)


def _reject(ctx: PhaseContext, issue_id: str, at_last_attempt: bool) -> None:
    """Route a review rejection (gate or model) back to development for
    another build round -- unless the build guard will never allow another
    round, in which case silently returning to development would strand the
    issue with nothing left to notice it. See review()'s at_last_attempt."""
    if at_last_attempt:
        ctx.linear.comment_if_new(issue_id, "review iteration limit reached, human needed")
        ctx.linear.set_state(issue_id, ctx.config.states.blocked)
    else:
        ctx.linear.set_state(issue_id, ctx.config.states.development)


def _evaluate_gates(ctx: PhaseContext, repo, worktree_path: Path, changed: list[str], diff_text: str, spec_text: str):
    return gates.evaluate(
        changed=changed,
        diff_text=diff_text,
        spec_text=spec_text,
        check_cmd=repo.check_cmd,
        setup_cmd=repo.setup_cmd,
        max_diff_lines=ctx.config.gates_max_diff_lines,
        check_timeout_s=ctx.config.gates_check_timeout_s,
        cwd=worktree_path,
    )


def _blocked_block(worktree_path: Path) -> str:
    """Any BLOCKED.md still in the tree at review time.

    build() routes a blocked build straight to the blocked state, so normally
    review never sees one. It can still be here if a human unblocked the issue
    by hand without deleting the file, and the reviewer should be told that the
    builder recorded an objection rather than left it silently unresolved.
    """
    blocked = worktree_path / BLOCKED_FILENAME
    if not blocked.is_file():
        return "None."
    return f"The builder left a {BLOCKED_FILENAME} in the tree:\n\n{blocked.read_text().strip()}"


def _record_gate_rejection(ctx: PhaseContext, issue_id: str, failures: list, diff_hash: str) -> None:
    """Record a gate rejection as a $0.00 failed review attempt.

    A real review run row rather than a separate concept, because the gate *is*
    the first stage of the review phase: phases.build() already reads its rework
    context from the latest review row's findings, `cairn metrics` already counts
    a first-attempt rejection from its verdict, and `cairn status` showing a
    review that rejected the work for $0.0000 is exactly the fact worth seeing.
    """
    run_row = ctx.store.claim(issue_id, "review")
    if run_row is None:
        raise PhaseError(f"{issue_id}: review is already claimed or running")
    ctx.store.start(run_row.id)
    ctx.store.fail(run_row.id, error="deterministic gate failed", exit_code=None, cost_micros=0)
    ctx.store.set_verdict(run_row.id, "fail")
    ctx.store.set_findings(run_row.id, json.dumps(failures))
    ctx.store.set_diff_hash(run_row.id, diff_hash)


_VALID_VERDICTS = {"pass", "fail"}


def _parse_review_verdict(result: run.RunResult, issue_id: str) -> tuple[str, list]:
    text = _worker_text(result, issue_id)
    try:
        data = json.loads(text)
    except json.JSONDecodeError as e:
        raise PhaseError(f"{issue_id}: review output is not valid JSON: {e}") from e

    if not isinstance(data, dict):
        raise PhaseError(f"{issue_id}: review output JSON must be an object, got {type(data).__name__}")

    verdict = data.get("verdict")
    if verdict not in _VALID_VERDICTS:
        raise PhaseError(f"{issue_id}: review output has invalid verdict {verdict!r}; expected 'pass' or 'fail'")

    findings = data.get("findings", [])
    if not isinstance(findings, list):
        raise PhaseError(f"{issue_id}: review output 'findings' must be a list")

    return verdict, findings


def _format_finding(finding: Any) -> str:
    """One finding as a line of text.

    prompts/review.md emits findings as objects (severity, file, line,
    spec_clause, problem, required_change); gates.py emits plain strings. Both
    end up here, and a raw `str(dict)` would put a Python repr in front of both
    a human on Linear and the next build agent."""
    if not isinstance(finding, dict):
        return f"- {finding}"

    location = finding.get("file") or ""
    if location and finding.get("line") is not None:
        location += f":{finding['line']}"
    head = " ".join(part for part in (f"[{finding['severity']}]" if finding.get("severity") else "", location) if part)

    lines = [f"- {head}".rstrip() if head else "-"]
    for label, key in (("", "problem"), ("Spec clause", "spec_clause"), ("Required", "required_change")):
        value = finding.get(key)
        if value:
            lines.append(f"    {f'{label}: ' if label else ''}{value}")
    return "\n".join(lines)


def _format_findings(findings: list) -> str:
    if not findings:
        return "Review failed with no specific findings listed."
    return "\n".join(["Review findings:"] + [_format_finding(f) for f in findings])


# -- ship ------------------------------------------------------------------------


# The PR body is the spec's '## Problem' section -- prompts/spec.md writes that
# section explicitly "for someone who has not read the issue", which is exactly
# the audience of a PR description.
_SUMMARY_HEADING_RE = re.compile(r"^##\s+Problem\s*$", re.MULTILINE)
_HEADING_RE = re.compile(r"^##\s+", re.MULTILINE)


def _extract_summary_section(spec_text: str, issue_id: str) -> str:
    match = _SUMMARY_HEADING_RE.search(spec_text)
    if match is None:
        raise PhaseError(f"{issue_id}: SPEC.md has no '## Problem' section to use as the PR body")
    start = match.end()
    next_heading = _HEADING_RE.search(spec_text, start)
    end = next_heading.start() if next_heading else len(spec_text)
    return spec_text[start:end].strip()


def _push_branch(worktree_path: Path, branch: str, issue_id: str) -> None:
    try:
        result = subprocess.run(
            ["git", "push", "--set-upstream", "origin", branch],
            cwd=str(worktree_path),
            capture_output=True,
            text=True,
            timeout=_GH_TIMEOUT_S,
        )
    except subprocess.TimeoutExpired as e:
        raise PhaseError(f"{issue_id}: git push timed out") from e
    if result.returncode != 0:
        raise PhaseError(f"{issue_id}: git push failed: {result.stderr.strip()}")


def _gh_pr_create(worktree_path: Path, issue: linear.Issue, branch: str, base_branch: str, body: str) -> str:
    title = f"{issue.identifier}: {issue.title}"
    full_body = f"{body}\n\nLinear: {issue.url}"
    try:
        result = subprocess.run(
            ["gh", "pr", "create", "--title", title, "--body", full_body, "--base", base_branch, "--head", branch],
            cwd=str(worktree_path),
            capture_output=True,
            text=True,
            timeout=_GH_TIMEOUT_S,
        )
    except subprocess.TimeoutExpired as e:
        raise PhaseError(f"{issue.identifier}: gh pr create timed out") from e
    if result.returncode != 0:
        raise PhaseError(f"{issue.identifier}: gh pr create failed: {result.stderr.strip()}")
    return result.stdout.strip()


def ship(ctx: PhaseContext, issue_id: str) -> None:
    issue, worktree_path, repo = _setup(ctx, issue_id)

    if not worktree.has_commits(worktree_path, repo.base_branch):
        raise PhaseError(f"{issue_id}: no commits to ship -- run 'cairn build {issue_id}' first")
    if "SPEC.md" not in worktree.committed_files(worktree_path):
        raise PhaseError(f"{issue_id}: no SPEC.md found in worktree")

    summary = _extract_summary_section((worktree_path / "SPEC.md").read_text(), issue_id)
    branch = worktree.current_branch(worktree_path)

    # Unconditional -- see the module docstring. A rework round has an open PR
    # whose head is now behind the worktree, and that is exactly the case where
    # not pushing would leave a human reviewing code that no longer exists.
    _push_branch(worktree_path, branch, issue_id)

    pr = github.pr_for_branch(worktree_path, branch)
    if pr is None:
        pr_url = _gh_pr_create(worktree_path, issue, branch, repo.base_branch, summary)
        ctx.linear.comment_if_new(issue_id, f"Opened PR: {pr_url}")
    else:
        # The sha keeps successive rework rounds from collapsing into one
        # comment under comment_if_new's byte-identical check.
        head = worktree.head_sha(worktree_path)[:12]
        ctx.linear.comment_if_new(issue_id, f"Updated PR {pr.url} to {head}")

    ctx.linear.set_state(issue_id, ctx.config.states.post_pr)
    # No merge. Ever. There is deliberately no code path here that calls
    # `gh pr merge` or anything like it -- merging stays human.
