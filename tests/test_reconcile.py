"""Tests for cairn.reconcile. Linear is a small in-memory fake (test-mutable
between passes); phase execution is a fake runner injected via
Reconciler(phase_funcs=...) -- no real worktrees, subprocesses, or network.
Store is real sqlite (cheap, and it's what active-issue/attempt-limit
detection actually depends on).

The single most important test here is
test_blocker_resolved_between_passes_starts_build_on_pass_two: it proves the
level-triggered design works with zero event delivery, per CLAUDE.md's
never-self-trigger rule and this task's explicit ask.
"""

from __future__ import annotations

import pytest

from cairn import github, reconcile
from cairn.config import Config, RepoConfig, States, WorkerConfig
from cairn.linear import Issue
from cairn.store import Store


def _make_pr(feedback=(), number=1, head_sha="sha-1"):
    return github.PullRequest(
        number=number, url=f"https://x/pull/{number}", head_sha=head_sha, feedback=tuple(feedback)
    )


def _make_config(**overrides) -> Config:
    worker = WorkerConfig(cmd="claude", model="model-a")
    defaults = dict(
        linear_api_key="key",
        linear_bot_user_id="bot",
        linear_team_key="ENG",
        budget_monthly_usd=1000.0,
        budget_per_issue_usd=100.0,
        budget_max_review_iterations=2,
        workers={"spec": worker, "build": worker, "review": worker},
        workers_sandbox="docker",
        models_allowlist=["model-a"],
        repos={"ENG": RepoConfig(path="/tmp/repo", base_branch="main", check_cmd="true")},
        states=States(
            todo="Todo",
            human_review="Spec Review",
            review="Review",
            ready_to_merge="Ready to Merge",
            development="Ready to Develop",
            blocked="Blocked",
            post_pr="In Review (PR)",
        ),
        gates_max_diff_lines=800,
        gates_check_timeout_s=900,
    )
    defaults.update(overrides)
    return Config(**defaults)


def _make_issue(identifier: str, state_type: str = "unstarted", description: str | None = None) -> Issue:
    return Issue(
        id=f"uuid-{identifier}",
        identifier=identifier,
        title=f"Title for {identifier}",
        description=description,
        state_name="whatever",
        state_type=state_type,
        assignee_name=None,
        labels=(),
        branch_name=f"cairn/{identifier.lower()}",
        url=f"https://linear.app/x/{identifier}",
    )


class FakeLinear:
    def __init__(self):
        self.issues_by_state: dict[tuple[str, str], list[Issue]] = {}
        self.blockers_by_issue: dict[str, list[Issue]] = {}
        self.posted: list[tuple[str, str]] = []
        self.state_changes: list[tuple[str, str]] = []

    def list_issues_in_state(self, team_key: str, state_name: str) -> list[Issue]:
        return self.issues_by_state.get((team_key, state_name), [])

    def get_blockers(self, issue_id: str) -> list[Issue]:
        return self.blockers_by_issue.get(issue_id, [])

    def comment_if_new(self, issue_id: str, body: str) -> bool:
        if self.posted and self.posted[-1] == (issue_id, body):
            return False
        self.posted.append((issue_id, body))
        return True

    def set_state(self, issue_id: str, state_name: str) -> None:
        self.state_changes.append((issue_id, state_name))


def _fake_phase_funcs(**overrides):
    calls: list[str] = []

    def _make(name):
        def _fn(ctx, issue_id):
            calls.append((name, issue_id))

        return _fn

    funcs = {name: _make(name) for name in ("spec", "build", "review", "ship")}
    funcs.update(overrides)
    return funcs, calls


# -- the important test -------------------------------------------------------


def test_blocker_resolved_between_passes_starts_build_on_pass_two(tmp_path):
    config = _make_config()
    issue = _make_issue("ENG-142")
    linear_client = FakeLinear()
    linear_client.issues_by_state[("ENG", config.states.development)] = [issue]
    linear_client.blockers_by_issue["ENG-142"] = [_make_issue("ENG-139", state_type="started")]

    phase_funcs, calls = _fake_phase_funcs()

    with Store(tmp_path / "cairn.db") as store:
        reconciler = reconcile.Reconciler(store, config, linear_client, phase_funcs=phase_funcs)

        reconciler.run_once()
        assert calls == [], "blocker not yet resolved -- build must not start on pass 1"

        # ENG-139 "merges" -- the fake's state is mutated directly, exactly as
        # a poll would observe it. No event of any kind is delivered.
        linear_client.blockers_by_issue["ENG-142"] = [_make_issue("ENG-139", state_type="completed")]

        reconciler.run_once()
        assert calls == [("build", "ENG-142")], "blocker resolved -- build must start on pass 2"


# -- spec guard ----------------------------------------------------------------


def test_spec_guard_runs_when_no_prior_run(tmp_path):
    config = _make_config()
    issue = _make_issue("ENG-1")
    linear_client = FakeLinear()
    linear_client.issues_by_state[("ENG", config.states.todo)] = [issue]
    phase_funcs, calls = _fake_phase_funcs()

    with Store(tmp_path / "cairn.db") as store:
        reconcile.Reconciler(store, config, linear_client, phase_funcs=phase_funcs).run_once()

    assert calls == [("spec", "ENG-1")]


def test_spec_guard_skips_when_already_ok(tmp_path):
    config = _make_config()
    issue = _make_issue("ENG-1")
    linear_client = FakeLinear()
    linear_client.issues_by_state[("ENG", config.states.todo)] = [issue]
    phase_funcs, calls = _fake_phase_funcs()

    with Store(tmp_path / "cairn.db") as store:
        run = store.claim("ENG-1", "spec")
        store.start(run.id)
        store.finish(run.id, cost_micros=1000, session_id="s", exit_code=0)

        reconcile.Reconciler(store, config, linear_client, phase_funcs=phase_funcs).run_once()

    assert calls == []


# -- build guard: attempt limit -------------------------------------------------


def test_build_guard_skips_at_attempt_limit_and_logs_once(tmp_path, monkeypatch):
    config = _make_config(budget_max_review_iterations=1)
    issue = _make_issue("ENG-1")
    linear_client = FakeLinear()
    linear_client.issues_by_state[("ENG", config.states.development)] = [issue]
    phase_funcs, calls = _fake_phase_funcs()
    # No PR on the branch -- the at-the-cap PR-feedback escape hatch (see
    # test_build_guard_reopens_at_the_cap_for_unworked_human_pr_feedback)
    # must not fire here, so this exercises the plain "stays stopped" path.
    monkeypatch.setattr(reconcile.worktree, "ensure", lambda issue, path, base: "/fake/wt")
    monkeypatch.setattr(reconcile.worktree, "current_branch", lambda path: "cairn/eng-1")
    monkeypatch.setattr(reconcile.github, "pr_for_branch", lambda path, branch: None)

    with Store(tmp_path / "cairn.db") as store:
        run = store.claim("ENG-1", "build")
        store.start(run.id)
        store.fail(run.id, error="boom", exit_code=1)  # attempt 1, failed -- at the limit of 1

        reconciler = reconcile.Reconciler(store, config, linear_client, phase_funcs=phase_funcs)
        reconciler.run_once()
        reconciler.run_once()

    assert calls == []
    assert len(reconciler._logged_at_limit) == 1  # deduped across both passes, not logged twice


def test_attempt_limit_tells_a_human_instead_of_stalling_silently(tmp_path, monkeypatch):
    """A stalled issue that only writes to a log file is the worst failure mode
    an unattended loop has: nothing runs, nothing spends, and nothing says so."""
    config = _make_config(budget_max_review_iterations=1)
    issue = _make_issue("ENG-1")
    linear_client = FakeLinear()
    linear_client.issues_by_state[("ENG", config.states.development)] = [issue]
    phase_funcs, calls = _fake_phase_funcs()
    monkeypatch.setattr(reconcile.worktree, "ensure", lambda issue, path, base: "/fake/wt")
    monkeypatch.setattr(reconcile.worktree, "current_branch", lambda path: "cairn/eng-1")
    monkeypatch.setattr(reconcile.github, "pr_for_branch", lambda path, branch: None)

    with Store(tmp_path / "cairn.db") as store:
        run = store.claim("ENG-1", "build")
        store.start(run.id)
        store.fail(run.id, error="boom", exit_code=1)

        reconciler = reconcile.Reconciler(store, config, linear_client, phase_funcs=phase_funcs)
        reconciler.run_once()
        reconciler.run_once()

    posted = [body for issue_id, body in linear_client.posted if issue_id == "ENG-1"]
    assert len(posted) == 1, "commented exactly once, not on every pass"
    assert "attempt limit" in posted[0]
    assert "cairn status ENG-1" in posted[0]  # tells them where to look
    assert linear_client.state_changes == [("ENG-1", config.states.blocked)]


def test_at_limit_comment_reports_the_per_issue_override_not_the_config_default(tmp_path, monkeypatch):
    """The limit actually enforced is _max_attempts_for's resolution (override
    > config), via _at_failed_limit -- the human-facing comment must name that
    same number, not config.budget_max_review_iterations, or it tells someone
    debugging a 5-attempt override that the issue stopped at "2"."""
    config = _make_config(budget_max_review_iterations=2)
    issue = _make_issue("ENG-1", description="```cairn\nmax_review_iterations = 5\n```")
    linear_client = FakeLinear()
    linear_client.issues_by_state[("ENG", config.states.development)] = [issue]
    phase_funcs, calls = _fake_phase_funcs()
    monkeypatch.setattr(reconcile.worktree, "ensure", lambda issue, path, base: "/fake/wt")
    monkeypatch.setattr(reconcile.worktree, "current_branch", lambda path: "cairn/eng-1")
    monkeypatch.setattr(reconcile.github, "pr_for_branch", lambda path, branch: None)

    with Store(tmp_path / "cairn.db") as store:
        for _ in range(4):
            run = store.claim("ENG-1", "build")
            store.start(run.id)
            store.finish(run.id, cost_micros=0, session_id=None, exit_code=0)
        run = store.claim("ENG-1", "build")  # attempt 5
        store.start(run.id)
        store.fail(run.id, error="boom", exit_code=1)  # failed, at the override's cap of 5

        reconcile.Reconciler(store, config, linear_client, phase_funcs=phase_funcs).run_once()

    assert calls == []
    posted = [body for issue_id, body in linear_client.posted if issue_id == "ENG-1"]
    assert len(posted) == 1
    assert "(5)" in posted[0]
    assert "(2)" not in posted[0]


def test_reporting_a_stall_never_stalls_the_pass(tmp_path):
    """If Linear is down, the other issues in the pass must still reconcile."""
    config = _make_config(budget_max_review_iterations=1)
    linear_client = FakeLinear()
    linear_client.issues_by_state[("ENG", config.states.development)] = [_make_issue("ENG-1")]
    linear_client.issues_by_state[("ENG", config.states.todo)] = [_make_issue("ENG-2")]

    def _explode(issue_id, body):
        raise reconcile.linear.LinearError([{"message": "Linear is down"}])

    linear_client.comment_if_new = _explode
    phase_funcs, calls = _fake_phase_funcs()

    with Store(tmp_path / "cairn.db") as store:
        run = store.claim("ENG-1", "build")
        store.start(run.id)
        store.fail(run.id, error="boom", exit_code=1)

        reconcile.Reconciler(store, config, linear_client, phase_funcs=phase_funcs).run_once()

    assert calls == [("spec", "ENG-2")]  # ENG-2 still got reconciled


def test_transport_level_linear_failure_does_not_crash_the_pass(tmp_path):
    """LinearClient raises the underlying httpx exception directly (not
    wrapped as LinearError) for a transport-level failure or a non-2xx HTTP
    status -- see linear.py's _execute(). run_once() must survive that the
    same way it survives a LinearError, or a rotated API key / brief network
    blip kills the whole unattended daemon (run_forever() catches only
    KeyboardInterrupt)."""
    import httpx

    config = _make_config(budget_max_review_iterations=1)
    linear_client = FakeLinear()
    linear_client.issues_by_state[("ENG", config.states.todo)] = [_make_issue("ENG-2")]

    def _explode(team_key, state_name):
        if state_name == config.states.development:
            raise httpx.ConnectError("connection refused")
        return linear_client.issues_by_state.get((team_key, state_name), [])

    linear_client.list_issues_in_state = _explode
    phase_funcs, calls = _fake_phase_funcs()

    with Store(tmp_path / "cairn.db") as store:
        reconcile.Reconciler(store, config, linear_client, phase_funcs=phase_funcs).run_once()

    assert calls == [("spec", "ENG-2")]  # other states still got reconciled, pass did not crash


def _at_build_cap_with_pr(tmp_path_db, monkeypatch, config, pr, worked_hash):
    """A store where build is at its attempt cap, having last recorded
    `worked_hash` as the PR feedback it acted on."""
    monkeypatch.setattr(reconcile.worktree, "ensure", lambda issue, path, base: "/fake/wt")
    monkeypatch.setattr(reconcile.worktree, "current_branch", lambda path: "cairn/eng-1")
    monkeypatch.setattr(reconcile.github, "pr_for_branch", lambda path, branch: pr)

    store = Store(tmp_path_db)
    build_run = store.claim("ENG-1", "build")
    store.start(build_run.id)
    store.finish(build_run.id, cost_micros=0, session_id=None, exit_code=0)
    if worked_hash is not None:
        store.set_pr_feedback_hash(build_run.id, worked_hash)
    return store


def test_build_guard_reopens_at_the_cap_for_unworked_human_pr_feedback(tmp_path, monkeypatch):
    """The attempt cap exists to stop cairn looping on its own rejections. A
    human leaving a new unresolved comment is not that, so it reopens."""
    config = _make_config(budget_max_review_iterations=1)
    issue = _make_issue("ENG-1")
    linear_client = FakeLinear()
    linear_client.issues_by_state[("ENG", config.states.development)] = [issue]
    phase_funcs, calls = _fake_phase_funcs()

    pr = _make_pr(feedback=[github.Feedback(kind="thread", author="alice", body="still broken", path="a.py")])
    with _at_build_cap_with_pr(tmp_path / "cairn.db", monkeypatch, config, pr, worked_hash="an-older-hash") as store:
        reconcile.Reconciler(store, config, linear_client, phase_funcs=phase_funcs).run_once()

    assert calls == [("build", "ENG-1")]


def test_build_guard_stays_shut_at_the_cap_when_the_pr_feedback_was_already_worked(tmp_path, monkeypatch):
    config = _make_config(budget_max_review_iterations=1)
    issue = _make_issue("ENG-1")
    linear_client = FakeLinear()
    linear_client.issues_by_state[("ENG", config.states.development)] = [issue]
    phase_funcs, calls = _fake_phase_funcs()

    pr = _make_pr(feedback=[github.Feedback(kind="thread", author="alice", body="still broken", path="a.py")])
    worked = github.feedback_hash(pr.feedback)
    with _at_build_cap_with_pr(tmp_path / "cairn.db", monkeypatch, config, pr, worked_hash=worked) as store:
        reconcile.Reconciler(store, config, linear_client, phase_funcs=phase_funcs).run_once()

    assert calls == []


def test_build_guard_reopens_when_the_failed_attempt_at_cap_has_unworked_pr_feedback(tmp_path, monkeypatch):
    """The at-failed-limit skip (which exists so cairn stops retrying its own
    repeated failures) must not also swallow the PR-feedback escape hatch:
    a human leaving new feedback reopens the cap even when the *last* build
    attempt failed, not just when it succeeded."""
    config = _make_config(budget_max_review_iterations=1)
    issue = _make_issue("ENG-1")
    linear_client = FakeLinear()
    linear_client.issues_by_state[("ENG", config.states.development)] = [issue]
    phase_funcs, calls = _fake_phase_funcs()

    pr = _make_pr(feedback=[github.Feedback(kind="thread", author="alice", body="still broken", path="a.py")])
    monkeypatch.setattr(reconcile.worktree, "ensure", lambda issue, path, base: "/fake/wt")
    monkeypatch.setattr(reconcile.worktree, "current_branch", lambda path: "cairn/eng-1")
    monkeypatch.setattr(reconcile.github, "pr_for_branch", lambda path, branch: pr)

    with Store(tmp_path / "cairn.db") as store:
        build_run = store.claim("ENG-1", "build")
        store.start(build_run.id)
        store.fail(build_run.id, error="boom", exit_code=1)  # failed, at the cap of 1

        reconcile.Reconciler(store, config, linear_client, phase_funcs=phase_funcs).run_once()

    assert calls == [("build", "ENG-1")]


def test_build_guard_stays_shut_at_the_cap_when_there_is_no_pr(tmp_path, monkeypatch):
    config = _make_config(budget_max_review_iterations=1)
    issue = _make_issue("ENG-1")
    linear_client = FakeLinear()
    linear_client.issues_by_state[("ENG", config.states.development)] = [issue]
    phase_funcs, calls = _fake_phase_funcs()

    with _at_build_cap_with_pr(tmp_path / "cairn.db", monkeypatch, config, None, worked_hash=None) as store:
        reconcile.Reconciler(store, config, linear_client, phase_funcs=phase_funcs).run_once()

    assert calls == []


# -- review guard: diff hash idempotency ----------------------------------------


def test_review_guard_skips_when_diff_hash_unchanged(tmp_path, monkeypatch):
    config = _make_config()
    issue = _make_issue("ENG-1")
    linear_client = FakeLinear()
    linear_client.issues_by_state[("ENG", config.states.review)] = [issue]
    phase_funcs, calls = _fake_phase_funcs()

    monkeypatch.setattr(reconcile.worktree, "ensure", lambda issue, path, base: "/fake/wt")
    monkeypatch.setattr(reconcile.worktree, "has_commits", lambda path, base: True)
    monkeypatch.setattr(reconcile.worktree, "diff_hash", lambda path, base: "same-hash")

    with Store(tmp_path / "cairn.db") as store:
        run = store.claim("ENG-1", "review")
        store.start(run.id)
        store.finish(run.id, cost_micros=1000, session_id="s", exit_code=0)
        store.set_diff_hash(run.id, "same-hash")

        reconcile.Reconciler(store, config, linear_client, phase_funcs=phase_funcs).run_once()

    assert calls == []


def test_review_guard_runs_when_diff_hash_changed(tmp_path, monkeypatch):
    config = _make_config()
    issue = _make_issue("ENG-1")
    linear_client = FakeLinear()
    linear_client.issues_by_state[("ENG", config.states.review)] = [issue]
    phase_funcs, calls = _fake_phase_funcs()

    monkeypatch.setattr(reconcile.worktree, "ensure", lambda issue, path, base: "/fake/wt")
    monkeypatch.setattr(reconcile.worktree, "has_commits", lambda path, base: True)
    monkeypatch.setattr(reconcile.worktree, "diff_hash", lambda path, base: "new-hash")

    with Store(tmp_path / "cairn.db") as store:
        run = store.claim("ENG-1", "review")
        store.start(run.id)
        store.finish(run.id, cost_micros=1000, session_id="s", exit_code=0)
        store.set_diff_hash(run.id, "old-hash")

        reconcile.Reconciler(store, config, linear_client, phase_funcs=phase_funcs).run_once()

    assert calls == [("review", "ENG-1")]


# -- ship guard: PR already open ------------------------------------------------


def test_ship_guard_skips_when_pr_already_exists(tmp_path, monkeypatch):
    config = _make_config()
    issue = _make_issue("ENG-1")
    linear_client = FakeLinear()
    linear_client.issues_by_state[("ENG", config.states.ready_to_merge)] = [issue]
    phase_funcs, calls = _fake_phase_funcs()

    monkeypatch.setattr(reconcile.worktree, "ensure", lambda issue, path, base: "/fake/wt")
    monkeypatch.setattr(reconcile.worktree, "current_branch", lambda path: "cairn/eng-1")
    monkeypatch.setattr(reconcile.worktree, "head_sha", lambda path: "sha-1")
    monkeypatch.setattr(
        reconcile.github, "pr_for_branch", lambda path, branch: _make_pr(head_sha="sha-1")
    )

    with Store(tmp_path / "cairn.db") as store:
        reconcile.Reconciler(store, config, linear_client, phase_funcs=phase_funcs).run_once()

    assert calls == []


def test_ship_guard_fires_again_when_the_pr_is_behind_the_branch(tmp_path, monkeypatch):
    """A rework round moved the branch on. Without this, the guard would fire
    once ever and the human's feedback would be answered by commits that never
    reached the PR they're reading."""
    config = _make_config()
    issue = _make_issue("ENG-1")
    linear_client = FakeLinear()
    linear_client.issues_by_state[("ENG", config.states.ready_to_merge)] = [issue]
    phase_funcs, calls = _fake_phase_funcs()

    monkeypatch.setattr(reconcile.worktree, "ensure", lambda issue, path, base: "/fake/wt")
    monkeypatch.setattr(reconcile.worktree, "current_branch", lambda path: "cairn/eng-1")
    monkeypatch.setattr(reconcile.worktree, "head_sha", lambda path: "sha-NEW")
    monkeypatch.setattr(
        reconcile.github, "pr_for_branch", lambda path, branch: _make_pr(head_sha="sha-OLD")
    )

    with Store(tmp_path / "cairn.db") as store:
        reconcile.Reconciler(store, config, linear_client, phase_funcs=phase_funcs).run_once()

    assert calls == [("ship", "ENG-1")]


# -- budget over: comment once, idle, never exits -------------------------------


def test_over_budget_comments_once_and_idles_instead_of_executing(tmp_path):
    config = _make_config(budget_monthly_usd=10.0)
    issue = _make_issue("ENG-1")
    linear_client = FakeLinear()
    linear_client.issues_by_state[("ENG", config.states.todo)] = [issue]
    phase_funcs, calls = _fake_phase_funcs()

    with Store(tmp_path / "cairn.db") as store:
        prior = store.claim("ENG-OTHER", "build")
        store.start(prior.id)
        store.finish(prior.id, cost_micros=10_000_000, session_id="s", exit_code=0)  # $10, at the limit

        reconciler = reconcile.Reconciler(store, config, linear_client, phase_funcs=phase_funcs)
        reconciler.run_once()
        reconciler.run_once()  # a second pass must not double-comment or exit the process

    assert calls == []
    assert linear_client.posted == [("ENG-1", reconcile._OVER_BUDGET_COMMENT)]  # posted exactly once


def test_reporting_over_budget_never_stalls_the_pass(tmp_path):
    """If Linear rejects the over-budget comment (e.g. the issue was archived
    since this pass started listing), the other issues in the pass -- and the
    daemon itself -- must still keep going."""
    config = _make_config(budget_monthly_usd=10.0)
    linear_client = FakeLinear()
    linear_client.issues_by_state[("ENG", config.states.todo)] = [_make_issue("ENG-1"), _make_issue("ENG-2")]
    phase_funcs, calls = _fake_phase_funcs()

    def _explode(issue_id, body):
        raise reconcile.linear.LinearError([{"message": "issue not found"}])

    linear_client.comment_if_new = _explode

    with Store(tmp_path / "cairn.db") as store:
        prior = store.claim("ENG-OTHER", "build")
        store.start(prior.id)
        store.finish(prior.id, cost_micros=10_000_000, session_id="s", exit_code=0)  # $10, at the limit

        reconcile.Reconciler(store, config, linear_client, phase_funcs=phase_funcs).run_once()

    assert calls == []  # still over budget, so neither issue executed


# -- active issues are skipped without even evaluating the guard -----------------


def test_active_issue_is_skipped(tmp_path):
    config = _make_config()
    issue = _make_issue("ENG-1")
    linear_client = FakeLinear()
    linear_client.issues_by_state[("ENG", config.states.todo)] = [issue]
    phase_funcs, calls = _fake_phase_funcs()

    with Store(tmp_path / "cairn.db") as store:
        store.claim("ENG-1", "spec")  # simulates a run already in flight

        reconcile.Reconciler(store, config, linear_client, phase_funcs=phase_funcs).run_once()

    assert calls == []


# -- recover.sweep() is called at the start of every pass -----------------------


def test_run_once_sweeps_stuck_running_rows_first(tmp_path):
    from datetime import datetime, timedelta, timezone

    config = _make_config()
    linear_client = FakeLinear()
    phase_funcs, calls = _fake_phase_funcs()

    with Store(tmp_path / "cairn.db") as store:
        run = store.claim("ENG-1", "build")
        store.start(run.id)
        old = (datetime.now(timezone.utc) - timedelta(days=1)).strftime("%Y-%m-%dT%H:%M:%SZ")
        store._conn.execute("UPDATE runs SET started_at = ? WHERE id = ?", (old, run.id))

        reconcile.Reconciler(store, config, linear_client, phase_funcs=phase_funcs).run_once()

        assert store.runs_for_issue("ENG-1")[0].state == "failed"  # swept


def test_sweep_failure_does_not_abort_the_pass(tmp_path, monkeypatch):
    """A StoreError from sweep() (e.g. a row it read as stuck was legitimately
    transitioned by another process in the window before sweep's own
    store.fail() ran -- a narrow but real race) must not crash run_once(), or
    a transient race on one issue would take down the whole unattended
    daemon (run_forever() catches only KeyboardInterrupt)."""
    config = _make_config()
    linear_client = FakeLinear()
    linear_client.issues_by_state[("ENG", config.states.todo)] = [_make_issue("ENG-1")]
    phase_funcs, calls = _fake_phase_funcs()

    def _explode(store, phase_timeout_s):
        raise reconcile.StoreError("run 7 is in state 'ok', expected one of ['running']")

    monkeypatch.setattr(reconcile.recover, "sweep", _explode)

    with Store(tmp_path / "cairn.db") as store:
        reconcile.Reconciler(store, config, linear_client, phase_funcs=phase_funcs).run_once()

    assert calls == [("spec", "ENG-1")]  # the rest of the pass still ran
