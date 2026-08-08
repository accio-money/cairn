"""Level-triggered reconciler: every pass, poll Linear for current state and
re-evaluate the guard table below from scratch. There is no event/webhook path
here at all -- see CLAUDE.md's "never self-trigger" / level-triggered rule.

Why polling, not events: the blocker guard ("every blocker is merged/done") is
the clearest reason a webhook-only design would be wrong. Nothing fires an
event on ENG-142 when its blocker ENG-139 merges -- ENG-139's own webhook (if
one existed) only concerns ENG-139. Re-evaluating ENG-142's guards against
Linear's *current* state each pass, rather than reacting to a diff since the
last event, is what makes the blocker gate correct with zero event plumbing.
There is deliberately no per-event blocker-propagation code anywhere in this
module -- see test_reconcile.py's blocker-merges-between-passes test, which is
the concrete proof this works without one.

Guard table (state -> condition -> phase):

    Todo              | no spec run ok yet                              | spec
    Ready to Develop  | every blocker resolved AND (attempts < limit    | build
                      |   OR the PR carries unworked human feedback)    |
    Review            | commits exist AND diff hash changed             | review
    Ready to Merge    | no PR yet, OR the PR's head is behind HEAD      | ship

The two PR-aware clauses are what let a human drive a second round of work on
an issue the machine has already finished with. The build cap stops cairn
looping on its *own* rejections, not on a person's, so unresolved review
feedback the last build did not act on reopens it; and ship re-runs whenever
the branch has moved past what the PR shows, so that feedback is answered on
the PR the human is actually reading rather than only in the worktree.

State *names* all come from config.states, except nothing hardcodes "Todo",
"Ready to Develop", etc. as literal strings -- every Linear state name in this
codebase is configurable, since workspaces rename states, and this guard table
is no exception.

Naming note: config.states.development is this table's "Ready to Develop".
It's the same state phases.review() sends a failed review back to for rework
(see phases.py) -- a human first moves an issue there after approving its
spec, and a failed review also lands issues there; both cases want the exact
same guard. The config field keeps its pre-existing name (see config.py).

"attempts < limit" / "the current attempt limit" (used generically below for
the "failed at the limit -> skip, log once" rule) is
config.budget_max_review_iterations (override > config, same resolution
phases.review() uses) for *every* phase here, not only build. It's the only
"max attempts" value config.py has, and the task's note doesn't carve out a
separate limit per phase.

Budget: checked once at the top of every pass. Over budget doesn't skip guard
evaluation -- it changes what happens when a guard passes: instead of running
the phase, this comments once (idempotent via comment_if_new) and moves on.
The process never exits over budget; it just idles until spend resets.

Observability: `cairn status --all` (in cli.py) is the dashboard. Nothing here
builds a UI.
"""

from __future__ import annotations

import logging
import threading
import time
from logging.handlers import RotatingFileHandler
from pathlib import Path
from typing import Callable

import httpx

from . import gates, github, linear, phases, recover, run, worktree
from .config import Config, RepoConfig
from .linear import LinearClient
from .store import Store, StoreError

LOG_DIR = Path.home() / ".local" / "state" / "cairn"
LOG_FILE = LOG_DIR / "reconcile.log"

# Backstop for recover.sweep(), not a per-invocation timeout (run.py's own
# subprocess timeout already handles that). This only matters if the whole
# cairn process died mid-run; it must be comfortably longer than the longest
# phase's own timeout_s, or it would sweep away runs that are still
# legitimately in progress.
_SWEEP_TIMEOUT_S = phases.BUILD_TIMEOUT_S + 300

_OVER_BUDGET_COMMENT = "Monthly budget exceeded -- this issue is ready but cairn is idling until next month."

_PHASE_FUNCS: dict[str, Callable[[phases.PhaseContext, str], None]] = {
    "spec": phases.spec,
    "build": phases.build,
    "review": phases.review,
    "ship": phases.ship,
}

# Exceptions a single issue's phase execution can raise that represent an
# expected, actionable failure rather than a bug in cairn -- logged as a clean
# one-liner. Anything else is logged with a full traceback (logger.exception)
# since it's unexpected, but still doesn't crash the loop: one issue's bug
# must not stop every other issue from being reconciled this pass.
_KNOWN_ERRORS = (
    StoreError,
    linear.LinearError,
    linear.OverrideError,
    worktree.WorktreeError,
    github.GitHubError,
    gates.GateError,
    run.RunError,
    phases.PhaseError,
    # LinearClient wraps GraphQL-level failures (a non-empty `errors` array)
    # as LinearError, but a transport-level failure (DNS, connection refused,
    # a timeout) or a non-2xx HTTP status raises the underlying httpx
    # exception directly -- see linear.py's _execute(). Without this, a
    # rotated API key or a brief network blip is unrecognised here and
    # propagates all the way out of run_once() into run_forever(), which
    # catches only KeyboardInterrupt, killing the whole daemon over a
    # transient condition every other guard in this loop is built to survive.
    httpx.HTTPError,
)

_logger_lock = threading.Lock()
_logger: logging.Logger | None = None


def _get_logger() -> logging.Logger:
    global _logger
    if _logger is not None:
        return _logger
    with _logger_lock:
        if _logger is not None:
            return _logger
        LOG_DIR.mkdir(parents=True, exist_ok=True)
        logger = logging.getLogger("cairn.reconcile")
        logger.setLevel(logging.INFO)
        logger.propagate = False
        if not logger.handlers:
            handler = RotatingFileHandler(LOG_FILE, maxBytes=10 * 1024 * 1024, backupCount=5)
            handler.setFormatter(logging.Formatter("%(asctime)s %(levelname)s %(message)s"))
            logger.addHandler(handler)
        _logger = logger
        return logger


class Reconciler:
    def __init__(
        self,
        store: Store,
        config: Config,
        linear_client: LinearClient,
        phase_funcs: dict[str, Callable[[phases.PhaseContext, str], None]] | None = None,
    ):
        self.store = store
        self.config = config
        self.linear = linear_client
        self.phase_funcs = phase_funcs or _PHASE_FUNCS
        self._logged_at_limit: set[tuple[str, str]] = set()

    def run_forever(self, interval_s: int) -> None:
        logger = _get_logger()
        logger.info("reconcile loop starting, interval=%ss", interval_s)
        try:
            while True:
                self.run_once()
                time.sleep(interval_s)
        except KeyboardInterrupt:
            logger.info("reconcile loop stopped (KeyboardInterrupt)")

    def run_once(self) -> None:
        logger = _get_logger()

        try:
            swept = recover.sweep(self.store, phase_timeout_s=_SWEEP_TIMEOUT_S)
            if swept:
                logger.warning("swept %d stuck 'running' row(s): %s", len(swept), swept)
        except _KNOWN_ERRORS as e:
            # A StoreError here means a row sweep() read as stuck was
            # transitioned by another process (e.g. its own invoke() finally)
            # in the window between the read and sweep()'s own store.fail() --
            # a narrow, genuine race, not a bug worth losing the whole pass
            # over. Any rows still actually stuck get swept on the next pass.
            logger.error("recovery sweep failed: %s -- continuing this pass without it", e)

        over_budget = self._over_budget()
        if over_budget:
            logger.warning(
                "monthly budget exceeded ($%.2f spent of $%.2f) -- idling, will only comment on ready issues",
                self.store.month_cost_micros() / 1_000_000,
                self.config.budget_monthly_usd,
            )

        active = set(self.store.active_issues())
        for team_key in self.config.repos:
            self._reconcile_team(team_key, active, over_budget)

    def _over_budget(self) -> bool:
        return self.store.month_cost_micros() >= run.usd_to_micros(self.config.budget_monthly_usd)

    # -- per-team driving ----------------------------------------------------

    def _reconcile_team(self, team_key: str, active: set[str], over_budget: bool) -> None:
        repo = self.config.repos[team_key]
        states = self.config.states
        self._reconcile_state(team_key, repo, states.todo, "spec", active, over_budget, self._spec_guard)
        self._reconcile_state(team_key, repo, states.development, "build", active, over_budget, self._build_guard)
        self._reconcile_state(team_key, repo, states.review, "review", active, over_budget, self._review_guard)
        self._reconcile_state(
            team_key, repo, states.ready_to_merge, "ship", active, over_budget, self._ship_guard
        )

    def _reconcile_state(
        self,
        team_key: str,
        repo: RepoConfig,
        state_name: str,
        phase: str,
        active: set[str],
        over_budget: bool,
        guard_fn: Callable[[linear.Issue, RepoConfig], bool],
    ) -> None:
        logger = _get_logger()
        try:
            issues = self.linear.list_issues_in_state(team_key, state_name)
        except _KNOWN_ERRORS as e:
            # A single misconfigured/renamed state name must not stop the
            # other three guard rows (or other teams) from being reconciled.
            logger.error("%s: could not list issues in state %r: %s", team_key, state_name, e)
            return

        for issue in issues:
            if issue.identifier in active:
                continue

            try:
                max_attempts = self._max_attempts_for(issue)
                if self._at_failed_limit(issue.identifier, phase, max_attempts):
                    # The cap exists to stop *sdd* looping on its own
                    # rejections -- it must not also swallow a human's new
                    # request for another round. build is the one phase with
                    # that escape hatch (see _build_guard); for every other
                    # phase, failed-at-the-cap is a hard stop.
                    if phase == "build" and self._has_unworked_pr_feedback(issue, repo):
                        pass
                    else:
                        self._log_at_limit_once(issue.identifier, phase, max_attempts)
                        continue

                if not guard_fn(issue, repo):
                    continue
            except _KNOWN_ERRORS as e:
                # A guard failing to even evaluate (e.g. worktree.ensure()
                # hitting a branch conflict) must not take down the whole
                # pass -- log it and keep reconciling every other issue.
                logger.error("%s: %s guard failed to evaluate: %s", issue.identifier, phase, e)
                continue
            except Exception:
                logger.exception("%s: %s guard failed to evaluate unexpectedly", issue.identifier, phase)
                continue

            if over_budget:
                try:
                    self.linear.comment_if_new(issue.identifier, _OVER_BUDGET_COMMENT)
                except _KNOWN_ERRORS as e:
                    # Reporting the budget stall must never itself stall the
                    # pass -- see _log_at_limit_once's identical reasoning.
                    logger.error("%s: could not report over-budget: %s", issue.identifier, e)
                continue

            logger.info("%s: guard passed for %s (state %r) -- executing", issue.identifier, phase, state_name)
            self._execute(issue.identifier, phase)

    def _max_attempts_for(self, issue: linear.Issue) -> int:
        overrides = linear.parse_overrides(issue, self.config.models_allowlist)
        return overrides.get("max_review_iterations", self.config.budget_max_review_iterations)

    def _at_failed_limit(self, issue_id: str, phase: str, max_attempts: int) -> bool:
        latest = self.store.latest_run(issue_id, phase)
        return latest is not None and latest.state == "failed" and latest.attempt >= max_attempts

    def _log_at_limit_once(self, issue_id: str, phase: str, max_attempts: int) -> None:
        """Announce the stall where a human will see it, not only in a log file.

        An issue at its attempt limit is stuck until a person intervenes, and
        for an unattended loop a silent stall is the worst failure mode there
        is: nothing is running, nothing is spending, and nothing says so. The
        Linear comment and the blocked state are the notification; the log line
        is for after the fact.

        `max_attempts` is the caller's already-resolved limit (override >
        config, via _max_attempts_for) -- not read again from
        config.budget_max_review_iterations here, which would report the
        wrong number to a human on any issue carrying a per-issue
        max_review_iterations override.
        """
        key = (issue_id, phase)
        if key in self._logged_at_limit:
            return
        self._logged_at_limit.add(key)
        _get_logger().warning(
            "%s/%s: at the attempt limit after a failed run -- skipping, will not retry", issue_id, phase
        )
        try:
            self.linear.comment_if_new(
                issue_id,
                f"Stopped: `{phase}` failed and is at its attempt limit "
                f"({max_attempts}). This needs a human -- "
                f"see `cairn status {issue_id}` for the failure.",
            )
            self.linear.set_state(issue_id, self.config.states.blocked)
        except _KNOWN_ERRORS as e:
            # Reporting the stall must never itself stall the pass.
            _get_logger().error("%s/%s: could not report the attempt limit: %s", issue_id, phase, e)

    # -- guards ----------------------------------------------------------------

    def _spec_guard(self, issue: linear.Issue, repo: RepoConfig) -> bool:
        del repo
        latest = self.store.latest_run(issue.identifier, "spec")
        return latest is None or latest.state != "ok"

    def _build_guard(self, issue: linear.Issue, repo: RepoConfig) -> bool:
        blockers = self.linear.get_blockers(issue.identifier)
        if not all(b.is_resolved for b in blockers):
            return False
        if self.store.attempts(issue.identifier, "build") < self._max_attempts_for(issue):
            return True
        # At the attempt cap, which exists to stop the *machine* looping on its
        # own rejections. New unresolved feedback on the PR is not that: it's a
        # human explicitly asking for another round, so it reopens the budget.
        # Only reached at the cap, so the common pass costs no `gh` call.
        return self._has_unworked_pr_feedback(issue, repo)

    def _has_unworked_pr_feedback(self, issue: linear.Issue, repo: RepoConfig) -> bool:
        worktree_path = worktree.ensure(issue, repo.path, repo.base_branch)
        pr = github.pr_for_branch(worktree_path, worktree.current_branch(worktree_path))
        if pr is None or not pr.feedback:
            return False
        latest = self.store.latest_run(issue.identifier, "build")
        last_hash = latest.pr_feedback_hash if latest is not None else None
        return github.feedback_hash(pr.feedback) != last_hash

    def _review_guard(self, issue: linear.Issue, repo: RepoConfig) -> bool:
        worktree_path = worktree.ensure(issue, repo.path, repo.base_branch)
        if not worktree.has_commits(worktree_path, repo.base_branch):
            return False
        current_hash = worktree.diff_hash(worktree_path, repo.base_branch)
        latest = self.store.latest_run(issue.identifier, "review")
        last_hash = latest.diff_hash if latest is not None else None
        return current_hash != last_hash

    def _ship_guard(self, issue: linear.Issue, repo: RepoConfig) -> bool:
        worktree_path = worktree.ensure(issue, repo.path, repo.base_branch)
        pr = github.pr_for_branch(worktree_path, worktree.current_branch(worktree_path))
        if pr is None:
            return True
        # A PR already exists, but a rework round has moved the branch past
        # what it is showing. Shipping again pushes the new commits onto the
        # same PR -- without this the guard would fire once, ever, and every
        # later round of human feedback would be answered by commits that
        # never reached the PR the human is reading.
        return pr.head_sha != worktree.head_sha(worktree_path)

    # -- execution ---------------------------------------------------------------

    def _execute(self, issue_id: str, phase: str) -> None:
        logger = _get_logger()
        ctx = phases.PhaseContext(self.store, self.config, self.linear)
        try:
            self.phase_funcs[phase](ctx, issue_id)
            logger.info("%s: %s completed", issue_id, phase)
        except _KNOWN_ERRORS as e:
            logger.error("%s: %s failed: %s", issue_id, phase, e)
        except Exception:
            logger.exception("%s: %s failed with an unexpected error", issue_id, phase)
