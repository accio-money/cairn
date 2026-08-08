"""Tests for cairn.gates -- the deterministic checks that must reject a diff
before a review model is ever invoked. The check command is injected at every
call site, so nothing here spawns a real process except the two tests that
deliberately exercise the real runner.
"""

from __future__ import annotations

import subprocess
from pathlib import Path

import pytest

from cairn import gates

_SPEC = """## Summary
A thing.

## Technical Contract

| File | Change |
|---|---|
| `src/a.py` | rewrite |
| src/b.py | touch |
"""


def _ok(*_args, **_kwargs):
    return subprocess.CompletedProcess("cmd", 0, "", "")


def _fail(output="E: undefined name 'foo'"):
    def _runner(command, cwd, timeout_s):
        return subprocess.CompletedProcess(command, 1, output, "")

    return _runner


# -- contract table parsing ----------------------------------------------------


def test_contract_files_parses_paths_and_skips_header_and_separator():
    assert gates.contract_files(_SPEC) == ["src/a.py", "src/b.py"]


def test_contract_files_raises_when_the_section_is_missing():
    with pytest.raises(gates.GateError, match="no '## Technical Contract'"):
        gates.contract_files("## Summary\njust prose\n")


def test_contract_files_raises_rather_than_returning_empty():
    """An empty list would make the scope gate reject every file in the diff,
    which reads as a catastrophic scope violation when the real problem is a
    malformed spec."""
    with pytest.raises(gates.GateError, match="no parseable file table"):
        gates.contract_files("## Technical Contract\n\nWe'll change some files.\n")


def test_contract_table_stops_at_the_next_heading():
    spec = _SPEC + "\n## Notes\n\n| Other | Table |\n|---|---|\n| nope.py | x |\n"
    assert gates.contract_files(spec) == ["src/a.py", "src/b.py"]


# -- scope ---------------------------------------------------------------------


def test_scope_passes_when_every_changed_file_is_in_the_contract():
    assert gates.check_scope(["src/a.py"], _SPEC) == []


def test_scope_does_not_require_every_contract_file_to_be_touched():
    """A spec may name a file the build legitimately did not need."""
    assert gates.check_scope([], _SPEC) == []


def test_scope_flags_files_the_spec_never_named():
    failures = gates.check_scope(["src/a.py", "src/secret.py"], _SPEC)
    assert len(failures) == 1
    assert "src/secret.py" in failures[0]


def test_spec_md_itself_is_always_in_scope():
    """The spec phase commits it, so it is in every diff by construction."""
    assert gates.check_scope(["SPEC.md"], _SPEC) == []


# -- size ----------------------------------------------------------------------


_DIFF = """diff --git a/a.py b/a.py
--- a/a.py
+++ b/a.py
@@ -1,2 +1,3 @@
-old line
+new line
+another new line
"""


def test_diff_line_count_ignores_the_file_header_lines():
    assert gates.diff_line_count(_DIFF) == 3  # one -, two +, headers excluded


def test_size_passes_under_the_limit():
    assert gates.check_size(_DIFF, max_diff_lines=10) == []


def test_size_flags_an_oversized_diff_and_says_to_split():
    failures = gates.check_size(_DIFF, max_diff_lines=2)
    assert len(failures) == 1
    assert "split" in failures[0]


# -- check command -------------------------------------------------------------


def test_check_command_passes_on_exit_zero():
    assert gates.check_command("whatever", Path("/tmp"), 10, runner=_ok) == []


def test_check_command_reports_the_output_on_failure():
    failures = gates.check_command("make check", Path("/tmp"), 10, runner=_fail())
    assert len(failures) == 1
    assert "undefined name" in failures[0]
    assert "make check" in failures[0]


def test_check_command_timeout_is_a_failure_not_a_crash():
    def _timeout(command, cwd, timeout_s):
        raise subprocess.TimeoutExpired(command, timeout_s, output="ran 400 tests...")

    failures = gates.check_command("pytest", Path("/tmp"), 5, runner=_timeout)
    assert "timed out" in failures[0]
    assert "ran 400 tests" in failures[0]


def test_real_runner_captures_output_and_exit_code(tmp_path):
    completed = gates.run_check_cmd("echo hello && exit 3", tmp_path, timeout_s=10)
    assert completed.returncode == 3
    assert "hello" in completed.stdout


def test_real_runner_interleaves_stderr_because_that_is_the_useful_half(tmp_path):
    completed = gates.run_check_cmd("echo boom >&2; exit 1", tmp_path, timeout_s=10)
    assert "boom" in completed.stdout


# -- evaluate: ordering and short-circuiting -----------------------------------


def _evaluate(changed, diff_text, runner, max_diff_lines=1000):
    return gates.evaluate(
        changed=changed,
        diff_text=diff_text,
        spec_text=_SPEC,
        check_cmd="make check",
        max_diff_lines=max_diff_lines,
        check_timeout_s=10,
        cwd=Path("/tmp"),
        runner=runner,
    )


def test_evaluate_passes_when_everything_passes():
    assert _evaluate(["src/a.py"], _DIFF, _ok) == gates.GateResult(passed=True, failures=())


def test_evaluate_skips_the_expensive_check_when_a_cheap_gate_already_failed():
    """No point spending ten minutes in a test suite on a diff that is already
    out of scope."""
    ran = []

    def _tracking(command, cwd, timeout_s):
        ran.append(command)
        return subprocess.CompletedProcess(command, 0, "", "")

    result = _evaluate(["src/a.py", "unexpected.py"], _DIFF, _tracking)

    assert result.passed is False
    assert "unexpected.py" in result.failures[0]
    assert ran == []


def test_evaluate_reports_scope_and_size_together():
    result = _evaluate(["unexpected.py"], _DIFF, _ok, max_diff_lines=1)
    assert len(result.failures) == 2


def test_evaluate_runs_the_check_when_the_cheap_gates_pass():
    result = _evaluate(["src/a.py"], _DIFF, _fail())
    assert result.passed is False
    assert "undefined name" in result.failures[0]


# -- setup_cmd: environment failures are not verdicts on the diff --------------


def _evaluate_with_setup(runner, setup_cmd="uv sync"):
    return gates.evaluate(
        changed=["src/a.py"],
        diff_text=_DIFF,
        spec_text=_SPEC,
        check_cmd="make check",
        setup_cmd=setup_cmd,
        max_diff_lines=1000,
        check_timeout_s=10,
        cwd=Path("/tmp"),
        runner=runner,
    )


def test_setup_failure_raises_rather_than_failing_the_gate():
    """A broken venv is not the build agent's fault and it cannot fix one.
    Reporting it as a gate failure would bounce the issue back to build and burn
    every remaining attempt rewriting correct code."""
    with pytest.raises(gates.GateError, match="environment problem"):
        _evaluate_with_setup(_fail("Could not resolve dependencies"))


def test_setup_timeout_also_raises():
    def _timeout(command, cwd, timeout_s):
        raise subprocess.TimeoutExpired(command, timeout_s, output="downloading...")

    with pytest.raises(gates.GateError, match="timed out"):
        _evaluate_with_setup(_timeout)


def test_setup_runs_before_the_check_and_both_are_invoked():
    ran = []

    def _tracking(command, cwd, timeout_s):
        ran.append(command)
        return subprocess.CompletedProcess(command, 0, "", "")

    assert _evaluate_with_setup(_tracking).passed is True
    assert ran == ["uv sync", "make check"]


def test_setup_is_skipped_when_a_cheap_gate_already_failed():
    """No point installing dependencies for a diff that is already out of scope."""
    ran = []

    def _tracking(command, cwd, timeout_s):
        ran.append(command)
        return subprocess.CompletedProcess(command, 0, "", "")

    result = gates.evaluate(
        changed=["nope.py"],
        diff_text=_DIFF,
        spec_text=_SPEC,
        check_cmd="make check",
        setup_cmd="uv sync",
        max_diff_lines=1000,
        check_timeout_s=10,
        cwd=Path("/tmp"),
        runner=_tracking,
    )
    assert result.passed is False
    assert ran == []


def test_no_setup_cmd_configured_just_runs_the_check():
    ran = []

    def _tracking(command, cwd, timeout_s):
        ran.append(command)
        return subprocess.CompletedProcess(command, 0, "", "")

    assert _evaluate_with_setup(_tracking, setup_cmd=None).passed is True
    assert ran == ["make check"]


def test_blocked_md_is_always_in_scope():
    """A builder that correctly refused to guess must not then be failed for
    scope for having said so."""
    assert gates.check_scope(["BLOCKED.md"], _SPEC) == []
