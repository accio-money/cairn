"""Light tests for cairn.phases -- the branches that must not get wrong
(contract checks, guard skips, idempotency, verdict parsing), not exhaustive
coverage. worktree.* and run.invoke are monkeypatched (no real git/subprocess);
Linear is a small fake; Store is real sqlite (cheap, and it's the thing
guaranteeing the claim lock, so worth exercising for real).
"""

from __future__ import annotations

import json

import pytest

from cairn import github, phases, run
from cairn.config import Config, RepoConfig, States, WorkerConfig
from cairn.linear import Issue
from cairn.store import Store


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
        models_allowlist=["model-a", "model-b"],
        repos={"ENG": RepoConfig(path="/tmp/repo", base_branch="main", check_cmd="true")},
        states=States(
            todo="Todo",
            human_review="Spec Review",
            review="Review",
            ready_to_merge="Ready to Merge",
            development="In Development",
            blocked="Blocked",
            post_pr="In Review (PR)",
        ),
        gates_max_diff_lines=800,
        gates_check_timeout_s=900,
    )
    defaults.update(overrides)
    return Config(**defaults)


def _make_issue(**overrides) -> Issue:
    defaults = dict(
        id="uuid-1",
        identifier="ENG-1",
        title="Do the thing",
        description=None,
        state_name="Todo",
        state_type="unstarted",
        assignee_name=None,
        labels=(),
        branch_name="cairn/eng-1",
        url="https://linear.app/x/ENG-1",
    )
    defaults.update(overrides)
    return Issue(**defaults)


class FakeLinear:
    def __init__(self, issue):
        self.issue = issue
        self.posted: list[str] = []
        self.states: list[str] = []

    def get_issue(self, issue_id):
        return self.issue

    def list_comments(self, issue_id):
        return []

    def comment_if_new(self, issue_id, body):
        if self.posted and self.posted[-1] == body:
            return False
        self.posted.append(body)
        return True

    def set_state(self, issue_id, state_name):
        self.states.append(state_name)


def _claude_result(text, cost_usd=0.01, is_error=False):
    return run.RunResult(
        cost_micros=int(cost_usd * 1_000_000),
        session_id="s1",
        exit_code=0,
        stdout="",
        parsed={"result": text, "total_cost_usd": cost_usd, "is_error": is_error, "session_id": "s1"},
        is_error=is_error,
        error=None if not is_error else "worker reported an error",
    )


# A SPEC.md satisfying every structural contract phases.py enforces: a Summary
# for ship()'s PR body, and a Technical Contract table for gates.py's scope
# check. `a.py` is the file the review tests report as changed.
_VALID_SPEC = """## Problem
Ships a thing.

## Context Pack

Mirrors `b.py`. See `a.py:1`.

## Technical Contract

| File | Change |
|---|---|
| `a.py` | the thing |
"""


def _patch_gates_pass(monkeypatch):
    """Stub the deterministic gate to pass. Tests that care about the gate
    itself live in test_gates.py and in the gate-rejection tests below; the
    rest are about what the *model* review does afterwards."""
    monkeypatch.setattr(
        phases.gates, "evaluate", lambda **kwargs: phases.gates.GateResult(passed=True, failures=())
    )


def _make_pr(feedback=(), number=42, head_sha="deadbeefcafe0000"):
    return github.PullRequest(
        number=number, url=f"https://github.com/x/y/pull/{number}", head_sha=head_sha, feedback=tuple(feedback)
    )


def _patch_worktree_basics(monkeypatch, wt_path, pr=None):
    monkeypatch.setattr(phases.worktree, "ensure", lambda issue, path, base: wt_path)
    monkeypatch.setattr(phases.worktree, "tracked_files", lambda path: [])
    monkeypatch.setattr(phases.worktree, "current_branch", lambda path: "cairn/eng-1")
    monkeypatch.setattr(phases.worktree, "head_sha", lambda path: "localsha00000000")
    # Defaults: a committed SPEC.md and no other changes on the branch yet.
    # Tests that care about a different shape (missing SPEC.md, prior
    # non-spec commits) override these themselves.
    monkeypatch.setattr(phases.worktree, "committed_files", lambda path: ["SPEC.md"])
    monkeypatch.setattr(phases.worktree, "changed_files", lambda path, base: [])
    # Default: no PR on the branch, i.e. "this is new work". Tests that care
    # about the rework path pass one in.
    monkeypatch.setattr(phases.github, "pr_for_branch", lambda wt, branch: pr)


# -- spec --------------------------------------------------------------------


def test_spec_rejects_output_missing_technical_contract(tmp_path, monkeypatch):
    wt = tmp_path / "wt"
    wt.mkdir()
    _patch_worktree_basics(monkeypatch, wt)
    monkeypatch.setattr(phases.run, "invoke", lambda spec, store, config: _claude_result("just prose, no heading"))
    commit_calls = []
    monkeypatch.setattr(phases.worktree, "dirty", lambda path, paths=None: True)
    monkeypatch.setattr(phases.worktree, "commit", lambda *a, **k: commit_calls.append(a))

    linear_client = FakeLinear(_make_issue())
    config = _make_config()
    with Store(tmp_path / "cairn.db") as store:
        with pytest.raises(phases.PhaseError, match="Technical Contract"):
            phases.spec(phases.PhaseContext(store, config, linear_client), "ENG-1")

    assert commit_calls == []  # never committed garbage
    assert linear_client.states == []  # never moved to human_review


def test_spec_rejects_output_missing_context_pack(tmp_path, monkeypatch):
    """Checked rather than trusted, because its absence is invisible later: a
    build with no excerpts to read does not fail, it just quietly re-explores
    the repository and bills for it."""
    wt = tmp_path / "wt"
    wt.mkdir()
    _patch_worktree_basics(monkeypatch, wt)
    no_pack = _VALID_SPEC.replace("## Context Pack", "## Something Else")
    monkeypatch.setattr(phases.run, "invoke", lambda spec, store, config: _claude_result(no_pack))
    commit_calls = []
    monkeypatch.setattr(phases.worktree, "dirty", lambda path, paths=None: True)
    monkeypatch.setattr(phases.worktree, "commit", lambda *a, **k: commit_calls.append(a))

    linear_client = FakeLinear(_make_issue())
    config = _make_config()
    with Store(tmp_path / "cairn.db") as store:
        with pytest.raises(phases.PhaseError, match="Context Pack"):
            phases.spec(phases.PhaseContext(store, config, linear_client), "ENG-1")

    assert commit_calls == []
    assert linear_client.states == []


def test_spec_success_writes_commits_and_moves_to_human_review(tmp_path, monkeypatch):
    wt = tmp_path / "wt"
    wt.mkdir()
    _patch_worktree_basics(monkeypatch, wt)
    spec_body = _VALID_SPEC
    monkeypatch.setattr(phases.run, "invoke", lambda spec, store, config: _claude_result(spec_body))
    monkeypatch.setattr(phases.worktree, "dirty", lambda path, paths=None: True)
    commit_calls = []
    monkeypatch.setattr(phases.worktree, "commit", lambda *a, **k: commit_calls.append(a))

    linear_client = FakeLinear(_make_issue())
    config = _make_config()
    with Store(tmp_path / "cairn.db") as store:
        phases.spec(phases.PhaseContext(store, config, linear_client), "ENG-1")

    assert (wt / "SPEC.md").read_text() == spec_body
    assert commit_calls  # committed
    assert linear_client.states == ["Spec Review"]
    assert linear_client.posted  # commented


def test_spec_skips_commit_when_output_unchanged(tmp_path, monkeypatch):
    """Re-running spec with byte-identical output must not crash on
    'nothing to commit' -- worktree.dirty(paths=["SPEC.md"]) gates the commit."""
    wt = tmp_path / "wt"
    wt.mkdir()
    _patch_worktree_basics(monkeypatch, wt)
    spec_body = _VALID_SPEC
    monkeypatch.setattr(phases.run, "invoke", lambda spec, store, config: _claude_result(spec_body))
    monkeypatch.setattr(phases.worktree, "dirty", lambda path, paths=None: False)
    commit_calls = []
    monkeypatch.setattr(phases.worktree, "commit", lambda *a, **k: commit_calls.append(a))

    linear_client = FakeLinear(_make_issue())
    config = _make_config()
    with Store(tmp_path / "cairn.db") as store:
        phases.spec(phases.PhaseContext(store, config, linear_client), "ENG-1")

    assert commit_calls == []


# -- build ---------------------------------------------------------------------


def test_build_requires_committed_spec(tmp_path, monkeypatch):
    wt = tmp_path / "wt"
    wt.mkdir()
    _patch_worktree_basics(monkeypatch, wt)
    monkeypatch.setattr(phases.worktree, "committed_files", lambda path: [])  # no SPEC.md

    linear_client = FakeLinear(_make_issue())
    config = _make_config()
    with Store(tmp_path / "cairn.db") as store:
        with pytest.raises(phases.PhaseError, match="run 'cairn spec"):
            phases.build(phases.PhaseContext(store, config, linear_client), "ENG-1")


def test_build_no_commits_raises_and_comments(tmp_path, monkeypatch):
    wt = tmp_path / "wt"
    wt.mkdir()
    (wt / "SPEC.md").write_text(_VALID_SPEC)
    _patch_worktree_basics(monkeypatch, wt)
    monkeypatch.setattr(phases.worktree, "committed_files", lambda path: ["SPEC.md"])
    monkeypatch.setattr(phases.worktree, "diff", lambda path, base: "")
    monkeypatch.setattr(phases.worktree, "has_commits", lambda path, base: False)
    monkeypatch.setattr(phases.run, "invoke", lambda spec, store, config: _claude_result("did stuff"))

    linear_client = FakeLinear(_make_issue())
    config = _make_config()
    with Store(tmp_path / "cairn.db") as store:
        with pytest.raises(phases.PhaseError, match="no commits"):
            phases.build(phases.PhaseContext(store, config, linear_client), "ENG-1")

    assert any("no commits" in p.lower() for p in linear_client.posted)
    assert linear_client.states == []  # never moved to Review


def test_build_success_moves_to_review_and_model_override_applies(tmp_path, monkeypatch):
    wt = tmp_path / "wt"
    wt.mkdir()
    (wt / "SPEC.md").write_text(_VALID_SPEC)
    _patch_worktree_basics(monkeypatch, wt)
    monkeypatch.setattr(phases.worktree, "committed_files", lambda path: ["SPEC.md"])
    monkeypatch.setattr(phases.worktree, "diff", lambda path, base: "")
    monkeypatch.setattr(phases.worktree, "has_commits", lambda path, base: True)

    seen_specs = []

    def fake_invoke(run_spec, store, config):
        seen_specs.append(run_spec)
        return _claude_result("built it")

    monkeypatch.setattr(phases.run, "invoke", fake_invoke)

    issue = _make_issue(description="```cairn\nmodel = \"model-b\"\n```")
    linear_client = FakeLinear(issue)
    config = _make_config()
    with Store(tmp_path / "cairn.db") as store:
        phases.build(phases.PhaseContext(store, config, linear_client), "ENG-1")

    assert linear_client.states == ["Review"]
    assert seen_specs[0].model == "model-b"  # override applied
    assert seen_specs[0].worker == "claude"  # worker is NOT override-aware for build (see phases.py docstring)


def test_build_success_with_no_extractable_summary_still_moves_to_review(tmp_path, monkeypatch):
    """Recording the worker's closing summary is a best-effort side note, not
    a contract on the run's output shape -- a build that committed real,
    billed work must not be stranded (no state transition, no
    pr_feedback_hash) just because a codex stream's last item happens not to
    be an agent_message."""
    wt = tmp_path / "wt"
    wt.mkdir()
    (wt / "SPEC.md").write_text(_VALID_SPEC)
    _patch_worktree_basics(monkeypatch, wt)
    monkeypatch.setattr(phases.worktree, "committed_files", lambda path: ["SPEC.md"])
    monkeypatch.setattr(phases.worktree, "diff", lambda path, base: "")
    monkeypatch.setattr(phases.worktree, "has_commits", lambda path, base: True)

    # A codex-shaped result whose events carry no agent_message item at all --
    # _worker_text() cannot extract anything from this and raises PhaseError.
    no_text_result = run.RunResult(
        cost_micros=10_000,
        session_id="s1",
        exit_code=0,
        stdout="",
        parsed=[{"type": "turn.completed", "usage": {"input_tokens": 1, "output_tokens": 1}}],
        is_error=False,
        error=None,
    )

    def fake_invoke(run_spec, store, config):
        # Mirrors _recording_invoke: create the store row the real run.invoke
        # would, so build()'s later store.latest_run() lookup finds it.
        row = store.claim(run_spec.issue_id, run_spec.phase)
        store.start(row.id)
        store.finish(row.id, cost_micros=0, session_id=None, exit_code=0)
        return no_text_result

    monkeypatch.setattr(phases.run, "invoke", fake_invoke)

    linear_client = FakeLinear(_make_issue())
    config = _make_config()
    with Store(tmp_path / "cairn.db") as store:
        phases.build(phases.PhaseContext(store, config, linear_client), "ENG-1")
        latest_build = store.latest_run("ENG-1", "build")

    assert linear_client.states == ["Review"]  # not stranded
    assert latest_build.summary is None  # best-effort write silently skipped
    assert latest_build.pr_feedback_hash == github.feedback_hash(())  # rest of the phase still ran


def _recording_invoke(seen, text="built"):
    """A run.invoke stand-in that still creates the run row the real one does,
    so store.latest_run() reflects the phase having run."""

    def _invoke(run_spec, store, config):
        seen.append(run_spec)
        row = store.claim(run_spec.issue_id, run_spec.phase)
        store.start(row.id)
        store.finish(row.id, cost_micros=0, session_id=None, exit_code=0)
        return _claude_result(text)

    return _invoke


def _build_render_vars(tmp_path, monkeypatch, *, pr=None, seed_findings=None):
    """Run build() and return (the variables it rendered build.md with, the
    build's store row).

    Asserting on render *inputs* rather than the rendered prompt on purpose:
    the prompt templates are still unwritten, so a rendered prompt would prove
    nothing today and would have to be rewritten the moment they land.
    """
    wt = tmp_path / "wt"
    wt.mkdir(exist_ok=True)
    (wt / "SPEC.md").write_text(_VALID_SPEC)
    _patch_worktree_basics(monkeypatch, wt, pr=pr)
    monkeypatch.setattr(phases.worktree, "committed_files", lambda path: ["SPEC.md"])
    monkeypatch.setattr(phases.worktree, "diff", lambda path, base: "")
    monkeypatch.setattr(phases.worktree, "has_commits", lambda path, base: True)
    monkeypatch.setattr(phases.run, "invoke", _recording_invoke([]))

    rendered = {}

    def fake_render(template_name, **variables):
        rendered.update(variables)
        return "prompt"

    monkeypatch.setattr(phases, "_render", fake_render)

    linear_client = FakeLinear(_make_issue())
    config = _make_config()
    with Store(tmp_path / "cairn.db") as store:
        if seed_findings is not None:
            review_run = store.claim("ENG-1", "review")
            store.start(review_run.id)
            store.finish(review_run.id, cost_micros=0, session_id=None, exit_code=0)
            store.set_findings(review_run.id, json.dumps(seed_findings))
        phases.build(phases.PhaseContext(store, config, linear_client), "ENG-1")
        latest_build = store.latest_run("ENG-1", "build")
    return rendered, latest_build


def test_build_is_told_why_the_last_review_rejected_it(tmp_path, monkeypatch):
    """The blind-rework fix: findings recorded by review() must reach the
    builder, not just the Linear comment thread it never reads."""
    rendered, _ = _build_render_vars(
        tmp_path, monkeypatch, seed_findings=["missing null check in parse()", "no test for the empty case"]
    )

    assert "missing null check in parse()" in rendered["rework_block"]
    assert "no test for the empty case" in rendered["rework_block"]
    assert rendered["mode"] == "rework"


def test_build_with_no_pr_and_no_findings_is_told_this_is_new_work(tmp_path, monkeypatch):
    rendered, latest_build = _build_render_vars(tmp_path, monkeypatch, pr=None)

    assert rendered["mode"] == "new"
    assert "no prior work to amend" in rendered["rework_block"]
    # The empty-feedback hash is still recorded, so a first human comment
    # arriving later reads as new rather than as already worked.
    assert latest_build.pr_feedback_hash == github.feedback_hash(())


def test_build_with_a_pr_receives_its_unresolved_feedback(tmp_path, monkeypatch):
    pr = _make_pr(
        feedback=[
            github.Feedback(
                kind="thread",
                author="alice",
                body="@alice: this leaks a file handle",
                path="src/io.py",
                line=88,
            ),
            github.Feedback(kind="changes_requested", author="bob", body="please split this function"),
        ]
    )
    rendered, latest_build = _build_render_vars(tmp_path, monkeypatch, pr=pr)

    assert rendered["mode"] == "rework"
    assert "this leaks a file handle" in rendered["rework_block"]
    assert "src/io.py:88" in rendered["rework_block"]
    assert "please split this function" in rendered["rework_block"]
    assert "pull/42" in rendered["rework_block"]
    # And the build records exactly which feedback it acted on.
    assert latest_build.pr_feedback_hash == github.feedback_hash(pr.feedback)


def test_build_marks_an_outdated_thread_as_such(tmp_path, monkeypatch):
    pr = _make_pr(
        feedback=[github.Feedback(kind="thread", author="a", body="b", path="x.py", line=1, outdated=True)]
    )
    rendered, _ = _build_render_vars(tmp_path, monkeypatch, pr=pr)
    assert "[outdated" in rendered["rework_block"]


def test_build_does_not_mark_pr_feedback_worked_when_it_made_no_commits(tmp_path, monkeypatch):
    """Otherwise a build that produced nothing would look like it had answered
    the human, and reconcile.py's guard would never reopen for that feedback."""
    wt = tmp_path / "wt"
    wt.mkdir()
    (wt / "SPEC.md").write_text(_VALID_SPEC)
    pr = _make_pr(feedback=[github.Feedback(kind="thread", author="alice", body="fix it", path="a.py", line=1)])
    _patch_worktree_basics(monkeypatch, wt, pr=pr)
    monkeypatch.setattr(phases.worktree, "committed_files", lambda path: ["SPEC.md"])
    monkeypatch.setattr(phases.worktree, "diff", lambda path, base: "")
    monkeypatch.setattr(phases.worktree, "has_commits", lambda path, base: False)
    monkeypatch.setattr(phases.run, "invoke", _recording_invoke([], text="did nothing"))

    linear_client = FakeLinear(_make_issue())
    config = _make_config()
    with Store(tmp_path / "cairn.db") as store:
        with pytest.raises(phases.PhaseError, match="no commits"):
            phases.build(phases.PhaseContext(store, config, linear_client), "ENG-1")
        assert store.latest_run("ENG-1", "build").pr_feedback_hash is None


# -- review ----------------------------------------------------------------------


def test_review_requires_commits(tmp_path, monkeypatch):
    wt = tmp_path / "wt"
    wt.mkdir()
    _patch_worktree_basics(monkeypatch, wt)
    monkeypatch.setattr(phases.worktree, "has_commits", lambda path, base: False)

    linear_client = FakeLinear(_make_issue())
    config = _make_config()
    with Store(tmp_path / "cairn.db") as store:
        with pytest.raises(phases.PhaseError, match="run 'cairn build"):
            phases.review(phases.PhaseContext(store, config, linear_client), "ENG-1")


def test_review_at_iteration_limit_still_runs_and_blocks_only_on_a_fail(tmp_path, monkeypatch):
    """The build this review covers is the last one the build guard will ever
    allow -- but it might still pass, so the reviewer must run regardless.
    Only a *rejection* here has nowhere left to go, so it blocks for a human
    instead of bouncing back to development where no guard would ever revisit
    it."""
    wt = tmp_path / "wt"
    wt.mkdir()
    (wt / "SPEC.md").write_text(_VALID_SPEC)
    _patch_worktree_basics(monkeypatch, wt)
    monkeypatch.setattr(phases.worktree, "has_commits", lambda path, base: True)
    monkeypatch.setattr(phases.worktree, "diff", lambda path, base: "diff --git a b")
    monkeypatch.setattr(phases.worktree, "changed_files", lambda path, base: ["a.py"])
    _patch_gates_pass(monkeypatch)

    invoked = []

    def fake_invoke(spec, store, config):
        invoked.append(spec)
        return _claude_result('{"verdict": "fail", "findings": ["issue A"]}')

    monkeypatch.setattr(phases.run, "invoke", fake_invoke)

    linear_client = FakeLinear(_make_issue())
    config = _make_config(budget_max_review_iterations=1)
    with Store(tmp_path / "cairn.db") as store:
        store.claim("ENG-1", "build")  # attempts("build") == 1, at the limit
        phases.review(phases.PhaseContext(store, config, linear_client), "ENG-1")

    assert len(invoked) == 1  # the reviewer DID run -- it might have passed
    assert linear_client.states == ["Blocked"]
    assert any("iteration limit" in p for p in linear_client.posted)


def test_review_at_iteration_limit_ships_normally_on_a_pass(tmp_path, monkeypatch):
    wt = tmp_path / "wt"
    wt.mkdir()
    (wt / "SPEC.md").write_text(_VALID_SPEC)
    _patch_worktree_basics(monkeypatch, wt)
    monkeypatch.setattr(phases.worktree, "has_commits", lambda path, base: True)
    monkeypatch.setattr(phases.worktree, "diff", lambda path, base: "diff --git a b")
    monkeypatch.setattr(phases.worktree, "changed_files", lambda path, base: ["a.py"])
    _patch_gates_pass(monkeypatch)
    monkeypatch.setattr(
        phases.run, "invoke", lambda spec, store, config: _claude_result('{"verdict": "pass", "findings": []}')
    )

    linear_client = FakeLinear(_make_issue())
    config = _make_config(budget_max_review_iterations=1)
    with Store(tmp_path / "cairn.db") as store:
        store.claim("ENG-1", "build")  # attempts("build") == 1, at the limit
        phases.review(phases.PhaseContext(store, config, linear_client), "ENG-1")

    assert linear_client.states == ["Ready to Merge"]


def test_review_unparseable_json_raises_without_state_change(tmp_path, monkeypatch):
    wt = tmp_path / "wt"
    wt.mkdir()
    (wt / "SPEC.md").write_text(_VALID_SPEC)
    _patch_worktree_basics(monkeypatch, wt)
    monkeypatch.setattr(phases.worktree, "has_commits", lambda path, base: True)
    monkeypatch.setattr(phases.worktree, "diff", lambda path, base: "diff --git a b")
    monkeypatch.setattr(phases.worktree, "changed_files", lambda path, base: ["a.py"])
    _patch_gates_pass(monkeypatch)
    monkeypatch.setattr(phases.run, "invoke", lambda spec, store, config: _claude_result("not json at all"))

    linear_client = FakeLinear(_make_issue())
    config = _make_config()
    with Store(tmp_path / "cairn.db") as store:
        with pytest.raises(phases.PhaseError, match="not valid JSON"):
            phases.review(phases.PhaseContext(store, config, linear_client), "ENG-1")

    assert linear_client.states == []


@pytest.mark.parametrize(
    "verdict,expected_state",
    [("pass", "Ready to Merge"), ("fail", "In Development")],
)
def test_review_verdict_drives_state_transition(tmp_path, monkeypatch, verdict, expected_state):
    wt = tmp_path / "wt"
    wt.mkdir()
    (wt / "SPEC.md").write_text(_VALID_SPEC)
    _patch_worktree_basics(monkeypatch, wt)
    monkeypatch.setattr(phases.worktree, "has_commits", lambda path, base: True)
    monkeypatch.setattr(phases.worktree, "diff", lambda path, base: "diff --git a b")
    monkeypatch.setattr(phases.worktree, "changed_files", lambda path, base: ["a.py"])
    _patch_gates_pass(monkeypatch)

    body = f'{{"verdict": "{verdict}", "findings": ["issue A"]}}'
    monkeypatch.setattr(phases.run, "invoke", _recording_invoke([], text=body))

    linear_client = FakeLinear(_make_issue())
    config = _make_config()
    with Store(tmp_path / "cairn.db") as store:
        phases.review(phases.PhaseContext(store, config, linear_client), "ENG-1")

        latest_review = store.latest_run("ENG-1", "review")
        # Findings are persisted only on a rejection: on a pass there is
        # nothing outstanding, and storing them would make an already-accepted
        # nitpick look like a live rejection to a later rework round.
        if verdict == "fail":
            assert json.loads(latest_review.findings) == ["issue A"]
        else:
            assert latest_review.findings is None

    assert linear_client.states == [expected_state]
    if verdict == "fail":
        assert any("issue A" in p for p in linear_client.posted)


def test_review_gate_failure_never_invokes_the_model(tmp_path, monkeypatch):
    """The whole point of the gate: a diff that fails a deterministic check
    costs $0.00 to reject, not a full-diff model call."""
    wt = tmp_path / "wt"
    wt.mkdir()
    (wt / "SPEC.md").write_text(_VALID_SPEC)
    _patch_worktree_basics(monkeypatch, wt)
    monkeypatch.setattr(phases.worktree, "has_commits", lambda path, base: True)
    monkeypatch.setattr(phases.worktree, "diff", lambda path, base: "diff --git a b")
    monkeypatch.setattr(phases.worktree, "diff_hash", lambda path, base: "hash-1")
    monkeypatch.setattr(phases.worktree, "changed_files", lambda path, base: ["a.py"])
    monkeypatch.setattr(
        phases.gates,
        "evaluate",
        lambda **kwargs: phases.gates.GateResult(passed=False, failures=("tests failed: 3 errors",)),
    )

    invoked = []
    monkeypatch.setattr(phases.run, "invoke", lambda *a, **k: invoked.append(a))

    linear_client = FakeLinear(_make_issue())
    config = _make_config()
    with Store(tmp_path / "cairn.db") as store:
        phases.review(phases.PhaseContext(store, config, linear_client), "ENG-1")

        assert invoked == []  # no model call
        row = store.latest_run("ENG-1", "review")
        assert (row.state, row.verdict, row.cost_micros) == ("failed", "fail", 0)
        # Recorded through the same channel a model rejection uses, so the next
        # build is told why -- and the diff hash stops a pointless re-review.
        assert json.loads(row.findings) == ["tests failed: 3 errors"]
        assert row.diff_hash == "hash-1"

    assert linear_client.states == ["In Development"]  # straight back to build
    assert any("3 errors" in p for p in linear_client.posted)


def test_gate_rejection_reaches_the_next_build_as_rework_context(tmp_path, monkeypatch):
    """End to end for the gate: its failure text must arrive in build's prompt
    exactly as a model reviewer's findings would."""
    wt = tmp_path / "wt"
    wt.mkdir()
    (wt / "SPEC.md").write_text(_VALID_SPEC)
    _patch_worktree_basics(monkeypatch, wt)
    monkeypatch.setattr(phases.worktree, "has_commits", lambda path, base: True)
    monkeypatch.setattr(phases.worktree, "diff", lambda path, base: "d")
    monkeypatch.setattr(phases.worktree, "diff_hash", lambda path, base: "hash-1")
    monkeypatch.setattr(phases.worktree, "changed_files", lambda path, base: ["a.py"])
    monkeypatch.setattr(phases.worktree, "committed_files", lambda path: ["SPEC.md"])
    monkeypatch.setattr(
        phases.gates,
        "evaluate",
        lambda **kwargs: phases.gates.GateResult(passed=False, failures=("check `make test` failed",)),
    )
    monkeypatch.setattr(phases.run, "invoke", _recording_invoke([]))

    rendered = {}
    monkeypatch.setattr(phases, "_render", lambda name, **kw: rendered.update(kw) or "prompt")

    linear_client = FakeLinear(_make_issue())
    config = _make_config()
    with Store(tmp_path / "cairn.db") as store:
        ctx = phases.PhaseContext(store, config, linear_client)
        phases.review(ctx, "ENG-1")
        phases.build(ctx, "ENG-1")

    assert "make test" in rendered["rework_block"]
    assert rendered["mode"] == "rework"


# -- ship: idempotency ---------------------------------------------------------


def test_ship_pushes_rework_onto_an_existing_pr_without_creating_a_second_one(tmp_path, monkeypatch):
    """The rework round: a PR already exists, so ship must NOT create another,
    but it must still push -- otherwise the human keeps reviewing the commits
    the builder already replaced."""
    wt = tmp_path / "wt"
    wt.mkdir()
    (wt / "SPEC.md").write_text(_VALID_SPEC)
    _patch_worktree_basics(monkeypatch, wt, pr=_make_pr())
    monkeypatch.setattr(phases.worktree, "has_commits", lambda path, base: True)
    monkeypatch.setattr(phases.worktree, "committed_files", lambda path: ["SPEC.md"])

    push_calls = []
    create_calls = []
    monkeypatch.setattr(phases, "_push_branch", lambda *a, **k: push_calls.append(a))
    monkeypatch.setattr(phases, "_gh_pr_create", lambda *a, **k: create_calls.append(a) or "unused")

    linear_client = FakeLinear(_make_issue())
    config = _make_config()
    with Store(tmp_path / "cairn.db") as store:
        phases.ship(phases.PhaseContext(store, config, linear_client), "ENG-1")

    assert len(push_calls) == 1
    assert create_calls == []
    assert linear_client.states == ["In Review (PR)"]
    assert "pull/42" in linear_client.posted[0]
    # The head sha is in the comment so successive rework rounds don't collapse
    # into one under comment_if_new's byte-identical check.
    assert "localsha0000" in linear_client.posted[0]


def test_ship_creates_the_pr_when_the_branch_has_none(tmp_path, monkeypatch):
    wt = tmp_path / "wt"
    wt.mkdir()
    (wt / "SPEC.md").write_text(_VALID_SPEC)
    _patch_worktree_basics(monkeypatch, wt, pr=None)
    monkeypatch.setattr(phases.worktree, "has_commits", lambda path, base: True)
    monkeypatch.setattr(phases.worktree, "committed_files", lambda path: ["SPEC.md"])

    push_calls = []
    monkeypatch.setattr(phases, "_push_branch", lambda *a, **k: push_calls.append(a))
    monkeypatch.setattr(phases, "_gh_pr_create", lambda *a, **k: "https://github.com/x/y/pull/7")

    linear_client = FakeLinear(_make_issue())
    config = _make_config()
    with Store(tmp_path / "cairn.db") as store:
        phases.ship(phases.PhaseContext(store, config, linear_client), "ENG-1")

    assert len(push_calls) == 1
    assert "Opened PR" in linear_client.posted[0]


def test_ship_requires_problem_section(tmp_path, monkeypatch):
    wt = tmp_path / "wt"
    wt.mkdir()
    (wt / "SPEC.md").write_text("## Technical Contract\n\n| File |\n|---|\n| a.py |\n")  # no ## Summary
    _patch_worktree_basics(monkeypatch, wt)
    monkeypatch.setattr(phases.worktree, "has_commits", lambda path, base: True)
    monkeypatch.setattr(phases.worktree, "committed_files", lambda path: ["SPEC.md"])

    linear_client = FakeLinear(_make_issue())
    config = _make_config()
    with Store(tmp_path / "cairn.db") as store:
        with pytest.raises(phases.PhaseError, match="Problem"):
            phases.ship(phases.PhaseContext(store, config, linear_client), "ENG-1")
