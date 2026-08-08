"""Tests for cairn.run. Subprocess execution is always faked via the
`run_subprocess_fn` injection point on invoke() -- the one exception is
test_run_subprocess_kills_full_process_group_on_timeout, which deliberately
exercises the real run_subprocess() against a real (harmless) shell script to
prove the process-group kill isn't just asserted but actually works.
"""

from __future__ import annotations

import dataclasses
import json
import os
import subprocess
import time
from pathlib import Path

import pytest

from cairn import run
from cairn.config import Config, ModelPricing, RepoConfig, States, WorkerConfig
from cairn.store import Store


# -- fixtures / helpers -------------------------------------------------------


def _make_config(*, workers_sandbox=None, monthly_usd=100.0, per_issue_usd=20.0) -> Config:
    worker = WorkerConfig(cmd="claude", model="model-a")
    return Config(
        linear_api_key="key",
        linear_bot_user_id="bot",
        linear_team_key="ENG",
        budget_monthly_usd=monthly_usd,
        budget_per_issue_usd=per_issue_usd,
        budget_max_review_iterations=3,
        workers={"spec": worker, "build": worker, "review": worker},
        workers_sandbox=workers_sandbox,
        models_allowlist=["model-a"],
        # Round numbers on purpose: the codex cost assertions below are exact,
        # and a rate that lands the total on a half-microdollar would make them
        # depend on Python's round-half-to-even.
        models_pricing={
            "model-a": ModelPricing(
                input_per_mtok_usd=1.0, cached_input_per_mtok_usd=0.125, output_per_mtok_usd=10.0
            )
        },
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


def _make_spec(**overrides) -> run.RunSpec:
    defaults = dict(
        issue_id="ENG-1",
        phase="build",
        worker="claude",
        model="model-a",
        prompt="do the thing",
        cwd=Path("/tmp/worktree"),
        allowed_tools=["Bash", "Edit", "Read"],
        timeout_s=60,
        read_only=False,
    )
    defaults.update(overrides)
    return run.RunSpec(**defaults)


def _claude_json(
    *, cost_usd=0.05, session_id="sess-abc", num_turns=3, is_error=False, result_text="done"
) -> str:
    # Shape confirmed against a real `claude -p ... --output-format json` call.
    return json.dumps(
        {
            "type": "result",
            "subtype": "success",
            "is_error": is_error,
            "duration_ms": 1500,
            "duration_api_ms": 1200,
            "num_turns": num_turns,
            "result": result_text,
            "stop_reason": "stop_sequence",
            "session_id": session_id,
            "total_cost_usd": cost_usd,
            "usage": {"input_tokens": 100, "output_tokens": 50},
            "permission_denials": [],
            "uuid": "abc-123",
        }
    )


# Real captured JSONL from `codex exec --json` (success case).
CODEX_SUCCESS_JSONL = "\n".join(
    [
        '{"type":"thread.started","thread_id":"019fde30-19ee-7c22-9325-217c84237ab6"}',
        '{"type":"turn.started"}',
        '{"type":"item.completed","item":{"id":"item_0","type":"agent_message","text":"Hi!"}}',
        '{"type":"turn.completed","usage":{"input_tokens":14250,"cached_input_tokens":9984,'
        '"cache_write_input_tokens":0,"output_tokens":6,"reasoning_output_tokens":0}}',
    ]
)

# Real captured JSONL from `codex exec --json` with a bogus --model (failure case).
CODEX_FAILURE_JSONL = "\n".join(
    [
        '{"type":"thread.started","thread_id":"019fde30-a0aa-7fc0-9f4f-3ce754cc0f37"}',
        '{"type":"item.completed","item":{"id":"item_0","type":"error","message":"Model metadata '
        'for `bogus` not found."}}',
        '{"type":"turn.started"}',
        '{"type":"error","message":"{\\"type\\":\\"error\\",\\"status\\":400}"}',
        '{"type":"turn.failed","error":{"message":"the model is not supported"}}',
    ]
)


def _completed(argv, stdout, returncode=0) -> subprocess.CompletedProcess:
    return subprocess.CompletedProcess(argv, returncode, stdout, "")


class _RecordingFakeSubprocess:
    """A run_subprocess_fn stand-in that records the argv it was called with
    and returns/raises whatever was configured."""

    def __init__(self, outcome):
        self.outcome = outcome  # CompletedProcess, or an Exception instance/class
        self.calls: list[list[str]] = []

    def __call__(self, argv, stdin_data, cwd, timeout_s, env=None):
        self.calls.append(list(argv))
        self.env = env
        self.stdin_data = stdin_data
        self.cwd = cwd
        self.timeout_s = timeout_s
        if isinstance(self.outcome, BaseException):
            raise self.outcome
        if isinstance(self.outcome, type) and issubclass(self.outcome, BaseException):
            raise self.outcome()
        return self.outcome


# -- budget preflight -----------------------------------------------------------


def test_invoke_raises_budget_exceeded_when_monthly_spent(tmp_path):
    with Store(tmp_path / "cairn.db") as store:
        prior = store.claim("ENG-OTHER", "build")
        store.start(prior.id)
        store.finish(prior.id, cost_micros=100_000_000, session_id="s", exit_code=0)  # $100

        config = _make_config(monthly_usd=100.0)
        spec = _make_spec()
        fake = _RecordingFakeSubprocess(_completed(["x"], _claude_json()))

        with pytest.raises(run.BudgetExceeded, match="monthly"):
            run.invoke(spec, store, config, run_subprocess_fn=fake)

        assert fake.calls == []  # never even tried to run
        assert store.active_issues() == []  # no row claimed for ENG-1


def test_invoke_raises_budget_exceeded_when_issue_spent(tmp_path):
    with Store(tmp_path / "cairn.db") as store:
        prior = store.claim("ENG-1", "spec")
        store.start(prior.id)
        store.finish(prior.id, cost_micros=20_000_000, session_id="s", exit_code=0)  # $20

        config = _make_config(monthly_usd=1000.0, per_issue_usd=20.0)
        spec = _make_spec(issue_id="ENG-1")
        fake = _RecordingFakeSubprocess(_completed(["x"], _claude_json()))

        with pytest.raises(run.BudgetExceeded, match="ENG-1"):
            run.invoke(spec, store, config, run_subprocess_fn=fake)

        assert fake.calls == []


def test_invoke_allows_run_when_under_budget(tmp_path):
    with Store(tmp_path / "cairn.db") as store:
        config = _make_config(monthly_usd=1000.0, per_issue_usd=20.0)
        spec = _make_spec(read_only=True, allowed_tools=["Read"])
        fake = _RecordingFakeSubprocess(_completed(["x"], _claude_json(cost_usd=1.0)))

        result = run.invoke(spec, store, config, run_subprocess_fn=fake)

        assert result.cost_micros == 1_000_000
        assert fake.calls  # it actually ran


# -- claim lock -----------------------------------------------------------------


def test_invoke_raises_already_running_when_claim_held(tmp_path):
    with Store(tmp_path / "cairn.db") as store:
        store.claim("ENG-1", "build")  # simulates another process holding the lock

        config = _make_config()
        # read_only=True keeps this isolated to the claim-lock behavior --
        # read_only=False (the _make_spec default) would trip the skip-permissions
        # guard first, since preflight guards intentionally run before claim().
        spec = _make_spec(read_only=True, allowed_tools=["Read"])
        fake = _RecordingFakeSubprocess(_completed(["x"], _claude_json()))

        with pytest.raises(run.AlreadyRunning):
            run.invoke(spec, store, config, run_subprocess_fn=fake)

        assert fake.calls == []


# -- read-only tool allowlist assertion ------------------------------------------


def test_invoke_read_only_with_bash_raises_and_never_claims(tmp_path):
    with Store(tmp_path / "cairn.db") as store:
        config = _make_config()
        spec = _make_spec(read_only=True, allowed_tools=["Read", "Bash"])
        fake = _RecordingFakeSubprocess(_completed(["x"], _claude_json()))

        with pytest.raises(run.UnsafeReadOnlyTools, match="Bash"):
            run.invoke(spec, store, config, run_subprocess_fn=fake)

        assert fake.calls == []
        assert store.active_issues() == []


@pytest.mark.parametrize("safe_tools", [[], ["Read"], ["Read", "Glob", "Grep"]])
def test_invoke_read_only_with_only_safe_tools_succeeds(tmp_path, safe_tools):
    with Store(tmp_path / "cairn.db") as store:
        config = _make_config()
        spec = _make_spec(read_only=True, allowed_tools=safe_tools)
        fake = _RecordingFakeSubprocess(_completed(["x"], _claude_json()))

        result = run.invoke(spec, store, config, run_subprocess_fn=fake)
        assert not result.is_error


def test_check_read_only_tools_rejects_unknown_tool_name_by_default():
    """Allowlist, not a blocklist: an unrecognised tool name must not pass
    through just because it isn't on a known-dangerous list."""
    spec = _make_spec(read_only=True, allowed_tools=["SomeFutureToolNobodyClassifiedYet"])
    with pytest.raises(run.UnsafeReadOnlyTools):
        run._check_read_only_tools(spec)


# -- skip-permissions / sandbox gate ----------------------------------------------


def test_invoke_claude_write_without_docker_sandbox_raises(tmp_path):
    with Store(tmp_path / "cairn.db") as store:
        config = _make_config(workers_sandbox=None)
        spec = _make_spec(worker="claude", read_only=False)
        fake = _RecordingFakeSubprocess(_completed(["x"], _claude_json()))

        with pytest.raises(run.SkipPermissionsNotAllowed, match="docker"):
            run.invoke(spec, store, config, run_subprocess_fn=fake)

        assert fake.calls == []
        assert store.active_issues() == []


def test_invoke_claude_write_with_docker_sandbox_passes_skip_permissions_flag(tmp_path):
    with Store(tmp_path / "cairn.db") as store:
        config = _make_config(workers_sandbox="docker")
        spec = _make_spec(worker="claude", read_only=False)
        fake = _RecordingFakeSubprocess(_completed(["x"], _claude_json()))

        result = run.invoke(spec, store, config, run_subprocess_fn=fake)

        assert not result.is_error
        assert "--dangerously-skip-permissions" in fake.calls[0]


def test_invoke_claude_read_only_never_passes_skip_permissions_flag(tmp_path):
    with Store(tmp_path / "cairn.db") as store:
        config = _make_config(workers_sandbox=None)  # no docker sandbox at all
        spec = _make_spec(worker="claude", read_only=True, allowed_tools=["Read"])
        fake = _RecordingFakeSubprocess(_completed(["x"], _claude_json()))

        result = run.invoke(spec, store, config, run_subprocess_fn=fake)

        assert not result.is_error  # must succeed -- no docker sandbox needed for read-only
        assert "--dangerously-skip-permissions" not in fake.calls[0]


def test_invoke_codex_write_without_docker_sandbox_succeeds_via_workspace_write(tmp_path):
    """Codex never needs the docker gate: --sandbox workspace-write covers
    non-interactive write access without the dangerous bypass flag."""
    with Store(tmp_path / "cairn.db") as store:
        config = _make_config(workers_sandbox=None)
        spec = _make_spec(worker="codex", read_only=False)
        fake = _RecordingFakeSubprocess(_completed(["x"], CODEX_SUCCESS_JSONL))

        result = run.invoke(spec, store, config, run_subprocess_fn=fake)

        assert not result.is_error
        argv = fake.calls[0]
        assert "--sandbox" in argv and argv[argv.index("--sandbox") + 1] == "workspace-write"
        assert "--dangerously-bypass-approvals-and-sandbox" not in argv


# -- claude success / failure parsing --------------------------------------------


def test_invoke_claude_success_records_cost_and_finishes(tmp_path):
    with Store(tmp_path / "cairn.db") as store:
        config = _make_config()
        spec = _make_spec(read_only=True, allowed_tools=["Read"])
        fake = _RecordingFakeSubprocess(
            _completed(["x"], _claude_json(cost_usd=0.1234, session_id="sess-1", num_turns=4))
        )

        result = run.invoke(spec, store, config, run_subprocess_fn=fake)

        assert result.cost_micros == 123_400
        assert result.session_id == "sess-1"
        assert result.exit_code == 0
        assert result.is_error is False
        assert result.error is None
        assert result.parsed["num_turns"] == 4

        row = store.runs_for_issue("ENG-1")[0]
        assert row.state == "ok"
        assert row.cost_micros == 123_400
        assert row.session_id == "sess-1"


def test_invoke_claude_is_error_true_marks_failed_but_still_records_cost(tmp_path):
    """A worker can burn real money and still report is_error=true (e.g. hit
    max turns) -- that spend must not be dropped from the ledger."""
    with Store(tmp_path / "cairn.db") as store:
        config = _make_config()
        spec = _make_spec(read_only=True, allowed_tools=["Read"])
        fake = _RecordingFakeSubprocess(
            _completed(["x"], _claude_json(cost_usd=2.5, is_error=True, result_text="hit max turns"))
        )

        result = run.invoke(spec, store, config, run_subprocess_fn=fake)

        assert result.is_error is True
        assert result.cost_micros == 2_500_000

        row = store.runs_for_issue("ENG-1")[0]
        assert row.state == "failed"
        assert row.cost_micros == 2_500_000  # not dropped
        assert "max turns" in row.error


def test_invoke_unparseable_output_fails_with_stdout_tail_not_salvaged_prose(tmp_path):
    with Store(tmp_path / "cairn.db") as store:
        config = _make_config()
        spec = _make_spec(read_only=True, allowed_tools=["Read"])
        garbage = "I am not JSON, I am prose that looks like it might be a helpful answer."
        fake = _RecordingFakeSubprocess(_completed(["x"], garbage, returncode=0))

        result = run.invoke(spec, store, config, run_subprocess_fn=fake)

        assert result.is_error is True
        assert result.cost_micros == 0
        assert result.parsed is None
        assert "unparseable" in result.error
        assert garbage in result.error  # the raw tail, not a summary

        row = store.runs_for_issue("ENG-1")[0]
        assert row.state == "failed"
        assert row.cost_micros == 0


# -- codex success / failure parsing ----------------------------------------------


def test_invoke_codex_success_parses_jsonl_and_uses_thread_id_as_session(tmp_path):
    with Store(tmp_path / "cairn.db") as store:
        config = _make_config()
        spec = _make_spec(worker="codex", read_only=True, allowed_tools=[])
        fake = _RecordingFakeSubprocess(_completed(["x"], CODEX_SUCCESS_JSONL))

        result = run.invoke(spec, store, config, run_subprocess_fn=fake)

        assert result.is_error is False
        assert result.session_id == "019fde30-19ee-7c22-9325-217c84237ab6"
        assert isinstance(result.parsed, list)

        # codex reports no dollar cost, so it's reconstructed from the token
        # counts on turn.completed. The fixture's usage is input=14250 of which
        # cached=9984, output=6, so at 1.0/0.125/10.0 USD per Mtok:
        #   (14250-9984)*1.0 + 9984*0.125 + 6*10.0 = 5574.0 microdollars
        assert result.cost_micros == 5574
        assert store.issue_cost_micros("ENG-1") == 5574  # and the budget guard can see it


def test_invoke_codex_without_pricing_is_rejected_before_claiming(tmp_path):
    """The whole point of the pricing table: a codex run that cannot be priced
    must not run at all, rather than run and record $0."""
    with Store(tmp_path / "cairn.db") as store:
        config = dataclasses.replace(_make_config(), models_pricing={})
        spec = _make_spec(worker="codex", read_only=True, allowed_tools=[])
        fake = _RecordingFakeSubprocess(_completed(["x"], CODEX_SUCCESS_JSONL))

        with pytest.raises(run.MissingPricing, match="model-a"):
            run.invoke(spec, store, config, run_subprocess_fn=fake)

        assert fake.calls == []  # never spawned
        assert store.runs_for_issue("ENG-1") == []  # and never took the claim lock


def test_codex_cost_treats_cached_tokens_as_a_subset_of_input():
    pricing = ModelPricing(
        input_per_mtok_usd=10.0, cached_input_per_mtok_usd=1.0, output_per_mtok_usd=100.0
    )
    totals = {"input_tokens": 1_000_000, "cached_input_tokens": 400_000, "output_tokens": 10_000}
    # 600k uncached @ $10/Mtok + 400k cached @ $1/Mtok + 10k output @ $100/Mtok
    assert run.codex_cost_micros(totals, pricing) == run.usd_to_micros(6.0 + 0.4 + 1.0)


def test_codex_cost_never_goes_negative_if_cached_exceeds_input():
    pricing = ModelPricing(
        input_per_mtok_usd=10.0, cached_input_per_mtok_usd=1.0, output_per_mtok_usd=0.0
    )
    totals = {"input_tokens": 100, "cached_input_tokens": 500, "output_tokens": 0}
    assert run.codex_cost_micros(totals, pricing) >= 0


def test_invoke_codex_failure_jsonl_marks_failed(tmp_path):
    with Store(tmp_path / "cairn.db") as store:
        config = _make_config()
        spec = _make_spec(worker="codex", read_only=True, allowed_tools=[])
        fake = _RecordingFakeSubprocess(_completed(["x"], CODEX_FAILURE_JSONL))

        result = run.invoke(spec, store, config, run_subprocess_fn=fake)

        assert result.is_error is True
        assert "not supported" in result.error

        row = store.runs_for_issue("ENG-1")[0]
        assert row.state == "failed"


# -- timeout handling ------------------------------------------------------------


def test_invoke_timeout_marks_failed_with_no_cost(tmp_path):
    with Store(tmp_path / "cairn.db") as store:
        config = _make_config()
        spec = _make_spec(read_only=True, allowed_tools=["Read"], timeout_s=5)
        timeout_exc = subprocess.TimeoutExpired(cmd=["claude"], timeout=5, output="partial output before kill")
        fake = _RecordingFakeSubprocess(timeout_exc)

        result = run.invoke(spec, store, config, run_subprocess_fn=fake)

        assert result.is_error is True
        assert result.cost_micros == 0
        assert "timed out" in result.error
        assert "partial output before kill" in result.error

        row = store.runs_for_issue("ENG-1")[0]
        assert row.state == "failed"


def test_invoke_codex_timeout_still_books_cost_from_completed_turns(tmp_path):
    """codex streams JSONL as it goes, so a run killed mid-turn (the second
    turn, say) can still have complete, priced turn.completed events in its
    partial stdout. Booking that at $0 -- the pre-fix behavior -- would make
    the budget guard blind to spend that already happened, on exactly the
    runs most likely to be retried."""
    with Store(tmp_path / "cairn.db") as store:
        config = _make_config()
        spec = _make_spec(worker="codex", read_only=True, allowed_tools=[], timeout_s=5)
        timeout_exc = subprocess.TimeoutExpired(cmd=["codex"], timeout=5, output=CODEX_SUCCESS_JSONL)
        fake = _RecordingFakeSubprocess(timeout_exc)

        result = run.invoke(spec, store, config, run_subprocess_fn=fake)

        assert result.is_error is True
        assert "timed out" in result.error
        # Same math as test_invoke_codex_success_parses_jsonl_and_uses_thread_id_as_session.
        assert result.cost_micros == 5574
        assert store.issue_cost_micros("ENG-1") == 5574  # so the budget guard actually sees it


def test_invoke_claude_timeout_with_unparseable_partial_json_books_no_cost(tmp_path):
    """claude's --output-format json is a single object written only once the
    whole run finishes, so a truncated partial write is never valid JSON --
    confirming the salvage path is a genuine no-op for claude's format rather
    than silently swallowing a parse error."""
    with Store(tmp_path / "cairn.db") as store:
        config = _make_config()
        spec = _make_spec(read_only=True, allowed_tools=["Read"], timeout_s=5)
        timeout_exc = subprocess.TimeoutExpired(cmd=["claude"], timeout=5, output='{"result": "partial, no closing')
        fake = _RecordingFakeSubprocess(timeout_exc)

        result = run.invoke(spec, store, config, run_subprocess_fn=fake)

        assert result.cost_micros == 0


def _pid_alive(pid: int) -> bool:
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    return True


def test_run_subprocess_kills_full_process_group_on_timeout(tmp_path):
    """Exercises the *real* run_subprocess() (not the fake) against a real
    shell script that spawns a grandchild, proving the timeout kill reaches
    the whole process group -- not just the direct child."""
    script = tmp_path / "spawn_grandchild.sh"
    marker = tmp_path / "grandchild.pid"
    script.write_text(
        "#!/bin/sh\n"
        "sleep 30 &\n"
        f"echo $! > {marker}\n"
        "wait\n"
    )
    script.chmod(0o755)

    with pytest.raises(subprocess.TimeoutExpired):
        run.run_subprocess([str(script)], None, tmp_path, timeout_s=1)

    deadline = time.time() + 3
    while not marker.exists() and time.time() < deadline:
        time.sleep(0.05)
    grandchild_pid = int(marker.read_text().strip())

    time.sleep(0.3)  # let the OS finish reaping after SIGKILL
    assert not _pid_alive(grandchild_pid), "grandchild (sleep) must die with its parent's process group"


# -- prompt placement: argv vs stdin ------------------------------------------------


def test_prompt_placement_small_prompt_goes_in_argv():
    argv_extra, stdin_data = run._prompt_placement("short prompt")
    assert argv_extra == ["short prompt"]
    assert stdin_data is None


def test_prompt_placement_large_prompt_goes_via_stdin():
    big = "x" * (run.STDIN_THRESHOLD_BYTES + 1)
    argv_extra, stdin_data = run._prompt_placement(big)
    assert argv_extra == []
    assert stdin_data == big


def test_invoke_large_prompt_passed_via_stdin_not_argv(tmp_path):
    with Store(tmp_path / "cairn.db") as store:
        config = _make_config()
        big_prompt = "y" * (run.STDIN_THRESHOLD_BYTES + 500)
        spec = _make_spec(read_only=True, allowed_tools=["Read"], prompt=big_prompt)
        fake = _RecordingFakeSubprocess(_completed(["x"], _claude_json()))

        run.invoke(spec, store, config, run_subprocess_fn=fake)

        assert big_prompt not in fake.calls[0]
        assert fake.stdin_data == big_prompt


# -- unexpected crash still marks the row failed and re-raises --------------------


def test_invoke_unexpected_exception_marks_row_failed_and_reraises(tmp_path):
    with Store(tmp_path / "cairn.db") as store:
        config = _make_config()
        spec = _make_spec(read_only=True, allowed_tools=["Read"])

        def _boom(argv, stdin_data, cwd, timeout_s, env=None):
            raise RuntimeError("totally unexpected bug")

        with pytest.raises(RuntimeError, match="totally unexpected bug"):
            run.invoke(spec, store, config, run_subprocess_fn=_boom)

        row = store.runs_for_issue("ENG-1")[0]
        assert row.state == "failed"
        assert "totally unexpected bug" in row.error


# -- --max-budget-usd is passed to claude -----------------------------------------


def test_third_party_endpoint_run_is_not_rejected_as_unparseable(tmp_path):
    """The `claude` CLI has no price list for a model behind a third-party
    ANTHROPIC_BASE_URL, so it omits total_cost_usd. Requiring that field
    rejected a perfectly good response *after* the work was already done."""
    payload = json.dumps(
        {
            "type": "result",
            "is_error": False,
            "session_id": "sess-kimi",
            "result": "done",
            "usage": {"input_tokens": 1_000_000, "output_tokens": 100_000},
        }
    )
    with Store(tmp_path / "cairn.db") as store:
        config = _make_config()
        spec = _make_spec(
            read_only=True,
            allowed_tools=["Read"],
            env={"ANTHROPIC_BASE_URL": "https://api.moonshot.ai/anthropic"},
        )
        fake = _RecordingFakeSubprocess(_completed(["x"], payload))

        result = run.invoke(spec, store, config, run_subprocess_fn=fake)

    assert result.is_error is False
    # Priced from models.pricing instead: 1M input @ $1 + 100k output @ $10.
    assert result.cost_micros == 2_000_000
    assert result.session_id == "sess-kimi"


def test_third_party_endpoint_env_reaches_the_subprocess(tmp_path):
    """Without this the CLI talks to the default vendor no matter what the
    config says, and one phase cannot use a different provider than another."""
    env = {"ANTHROPIC_BASE_URL": "https://api.moonshot.ai/anthropic", "ANTHROPIC_AUTH_TOKEN": "sk-x"}
    with Store(tmp_path / "cairn.db") as store:
        config = _make_config()
        spec = _make_spec(read_only=True, allowed_tools=["Read"], env=env)
        fake = _RecordingFakeSubprocess(_completed(["x"], _claude_json()))

        run.invoke(spec, store, config, run_subprocess_fn=fake)

    assert fake.env == env


def test_third_party_endpoint_without_pricing_is_rejected_before_claiming(tmp_path):
    """Same rule codex lives under: a worker whose spend cannot be measured is
    refused in the preflight rather than run and booked at $0."""
    with Store(tmp_path / "cairn.db") as store:
        config = _make_config()
        spec = _make_spec(
            model="unpriced-model",
            read_only=True,
            allowed_tools=["Read"],
            env={"ANTHROPIC_BASE_URL": "https://api.moonshot.ai/anthropic"},
        )
        fake = _RecordingFakeSubprocess(_completed(["x"], _claude_json()))

        with pytest.raises(run.MissingPricing, match="third-party endpoint"):
            run.invoke(spec, store, config, run_subprocess_fn=fake)

        assert fake.calls == []
        assert store.active_issues() == []


def test_first_party_claude_still_uses_its_own_reported_cost(tmp_path):
    """No env override means the vendor's own CLI priced it -- trust that over
    the local table, which may not track promotional or plan pricing."""
    with Store(tmp_path / "cairn.db") as store:
        config = _make_config()
        spec = _make_spec(read_only=True, allowed_tools=["Read"])
        fake = _RecordingFakeSubprocess(_completed(["x"], _claude_json(cost_usd=0.42)))

        result = run.invoke(spec, store, config, run_subprocess_fn=fake)

    assert result.cost_micros == 420_000
    assert fake.env == {}


def test_invoke_claude_argv_includes_remaining_budget(tmp_path):
    with Store(tmp_path / "cairn.db") as store:
        prior = store.claim("ENG-1", "spec")
        store.start(prior.id)
        store.finish(prior.id, cost_micros=5_000_000, session_id="s", exit_code=0)  # $5 spent

        config = _make_config(monthly_usd=1000.0, per_issue_usd=20.0)  # $15 left on this issue
        spec = _make_spec(read_only=True, allowed_tools=["Read"])
        fake = _RecordingFakeSubprocess(_completed(["x"], _claude_json()))

        run.invoke(spec, store, config, run_subprocess_fn=fake)

        argv = fake.calls[0]
        assert "--max-budget-usd" in argv
        budget_value = float(argv[argv.index("--max-budget-usd") + 1])
        assert budget_value == pytest.approx(15.0)
