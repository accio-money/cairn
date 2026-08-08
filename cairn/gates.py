"""Deterministic checks that run before the review model is ever invoked.

Single responsibility: decide, without spending a token, whether a diff is even
worth a reviewer's attention. Everything here is a compiler, a test runner, or
arithmetic -- three things a model does worse and bills for.

The three gates, cheapest first:

  1. **scope** -- every changed file must appear in SPEC.md's `## Technical
     Contract` table. A build that edited files the spec never named has either
     misunderstood the spec or outgrown it, and both are cheaper to catch here.
  2. **size** -- the diff must be under `gates.max_diff_lines`. Ticket size is
     the largest single predictor of both cost and failure, and nothing else in
     the pipeline bounds it.
  3. **check** -- the repo's own `repos.<TEAM>.check_cmd` (compile, tests,
     lint, types) must exit 0.

Gates 1 and 2 need only git output already computed by the caller, so they run
first and short-circuit: there is no point spending ten minutes in a test suite
on a diff that is already out of scope, and the scope failure is the one the
builder must fix first anyway. Gate 3 runs only if they both pass.

Failures come back in the same shape as review findings -- a list of strings --
so phases.py can record and replay them through exactly the path a model
review's findings take. The builder should not be able to tell, or need to,
whether a rejection came from a model or from `make test`.

check_cmd runs through `shell=True`. That is deliberate: it is a command the
repo's owner wrote in their own config file to run against their own checkout,
and it needs shell features (`&&`, pipes) to chain the checks a real project
has. It is not attacker-controlled input, and nothing in a worktree can change
it. It runs in its own process group so a hung test runner's children are
killed with it, the same way run.py treats a worker.

--------------------------------------------------------------------------
Why `setup_cmd` exists, and why its failure is not a gate failure
--------------------------------------------------------------------------

Checks run in the issue's **git worktree**, which contains only tracked files.
Everything .gitignore'd is absent: no `.venv`, no `node_modules`, no `target/`,
no `.env`. A `check_cmd` of `pytest` therefore fails on a fresh worktree with
ModuleNotFoundError -- for every issue, forever, for a reason that has nothing
to do with the diff. Anyone who tests their `check_cmd` in the main checkout
and then watches every ticket fail is hitting exactly this.

`setup_cmd` (optional, per repo) is the hook that installs dependencies into
the worktree -- `uv sync`, `npm ci`, `mvn -q dependency:go-offline`. Worktrees
persist per issue, so it usually costs something only on the first attempt.

The important part is the **error classification**, not the extra key:

  - `setup_cmd` failing raises GateError. That is infrastructure -- a broken
    lockfile, no network, a missing toolchain. The phase fails loudly and the
    issue stays where it is.
  - `check_cmd` failing returns a GateResult. That is the code being wrong,
    which bounces the issue back to build with the output attached.

Collapsing the two would be expensive in exactly the way this module exists to
prevent: a `uv sync` that cannot reach the network would be reported to the
build agent as "your code fails its tests", and the build agent -- which cannot
fix a network -- would burn every remaining attempt rewriting correct code.
Three full builds, at build prices, to fix nothing.
"""

from __future__ import annotations

import os
import re
import signal
import subprocess
from dataclasses import dataclass
from pathlib import Path
from typing import Callable

# SPEC.md is written and committed by the spec phase, so it is in every diff by
# construction and is never a scope violation. BLOCKED.md is the build phase's
# stop-condition report (see prompts/build.md); a builder that correctly refused
# to guess must not then be failed for scope for having said so.
ALWAYS_IN_SCOPE = frozenset({"SPEC.md", "BLOCKED.md"})

_CONTRACT_HEADING_RE = re.compile(r"^##\s+Technical Contract\s*$", re.MULTILINE)
_HEADING_RE = re.compile(r"^##\s+", re.MULTILINE)
_SEPARATOR_CELL_RE = re.compile(r"^:?-{2,}:?$")
_HEADER_CELLS = {"file", "files", "path", "file path", "filename"}


class GateError(Exception):
    """A gate could not be evaluated at all (an unparseable contract table, a
    check command that could not be spawned). Distinct from a gate *failing*,
    which is a normal result, not an exception."""


@dataclass(frozen=True)
class GateResult:
    passed: bool
    failures: tuple[str, ...]


def contract_files(spec_text: str) -> list[str]:
    """Repo-relative paths from SPEC.md's `## Technical Contract` table.

    The expected shape is a markdown table whose first column is a path:

        ## Technical Contract

        | File | Change |
        |---|---|
        | `cairn/gates.py` | new module |

    Raises rather than returning [] when no rows parse. An empty list would
    make the scope gate reject every file in the diff, which reads as a
    catastrophic scope violation when the real problem is a malformed spec --
    and silently skipping the gate instead would let a bad spec disable it.
    """
    match = _CONTRACT_HEADING_RE.search(spec_text)
    if match is None:
        raise GateError("SPEC.md has no '## Technical Contract' section")

    next_heading = _HEADING_RE.search(spec_text, match.end())
    section = spec_text[match.end(): next_heading.start() if next_heading else len(spec_text)]

    files: list[str] = []
    for line in section.splitlines():
        line = line.strip()
        if not line.startswith("|"):
            continue
        cell = line.strip("|").split("|")[0].strip().strip("`").strip()
        if not cell or _SEPARATOR_CELL_RE.match(cell) or cell.lower() in _HEADER_CELLS:
            continue
        files.append(cell)

    if not files:
        raise GateError(
            "SPEC.md's '## Technical Contract' has no parseable file table; expected rows like "
            "`| path/to/file.py | what changes |`"
        )
    return files


def check_scope(changed: list[str], spec_text: str) -> list[str]:
    allowed = set(contract_files(spec_text)) | ALWAYS_IN_SCOPE
    out_of_scope = sorted(set(changed) - allowed)
    if not out_of_scope:
        return []
    return [
        f"Out of scope: {path} was changed but is not listed in SPEC.md's "
        f"'## Technical Contract' table."
        for path in out_of_scope
    ]


def diff_line_count(diff_text: str) -> int:
    """Added + removed lines, excluding the `---`/`+++` file headers."""
    count = 0
    for line in diff_text.splitlines():
        if line.startswith("+++") or line.startswith("---"):
            continue
        if line.startswith("+") or line.startswith("-"):
            count += 1
    return count


def check_size(diff_text: str, max_diff_lines: int) -> list[str]:
    lines = diff_line_count(diff_text)
    if lines <= max_diff_lines:
        return []
    return [
        f"Diff is {lines} changed lines, over the {max_diff_lines}-line limit. "
        "This ticket is too large to review as one change and should be split."
    ]


CheckRunner = Callable[[str, Path, int], subprocess.CompletedProcess]


def run_check_cmd(command: str, cwd: Path, timeout_s: int) -> subprocess.CompletedProcess:
    """The one place the repo's check command is spawned. Own process group, so
    a hung test runner's children die with it rather than outliving the sweep."""
    process = subprocess.Popen(
        command,
        shell=True,
        cwd=str(cwd),
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,  # interleaved: a failing build's stderr is the useful half
        text=True,
        start_new_session=True,
    )
    try:
        stdout, _ = process.communicate(timeout=timeout_s)
    except subprocess.TimeoutExpired:
        try:
            os.killpg(os.getpgid(process.pid), signal.SIGKILL)
        except ProcessLookupError:
            pass
        stdout, _ = process.communicate()
        raise subprocess.TimeoutExpired(command, timeout_s, output=stdout)
    return subprocess.CompletedProcess(command, process.returncode, stdout, "")


_OUTPUT_TAIL_CHARS = 4000


def _tail(text: str, n: int = _OUTPUT_TAIL_CHARS) -> str:
    return text if len(text) <= n else f"...[truncated]...{text[-n:]}"


def check_command(
    command: str, cwd: Path, timeout_s: int, runner: CheckRunner = run_check_cmd
) -> list[str]:
    try:
        completed = runner(command, cwd, timeout_s)
    except subprocess.TimeoutExpired as e:
        return [f"Check command `{command}` timed out after {timeout_s}s. Output tail:\n{_tail(e.output or '')}"]
    except OSError as e:
        raise GateError(f"could not run check command {command!r} in {cwd}: {e}") from e

    if completed.returncode == 0:
        return []
    return [
        f"Check command `{command}` failed (exit {completed.returncode}). Output tail:\n"
        f"{_tail(completed.stdout or '')}"
    ]


def run_setup_cmd(
    command: str, cwd: Path, timeout_s: int, runner: CheckRunner = run_check_cmd
) -> None:
    """Install the worktree's dependencies. Raises GateError on any failure --
    see the module docstring on why this must never be reported as a gate
    failure."""
    try:
        completed = runner(command, cwd, timeout_s)
    except subprocess.TimeoutExpired as e:
        raise GateError(
            f"setup command `{command}` timed out after {timeout_s}s in {cwd}. "
            f"Output tail:\n{_tail(e.output or '')}"
        ) from e
    except OSError as e:
        raise GateError(f"could not run setup command {command!r} in {cwd}: {e}") from e

    if completed.returncode != 0:
        raise GateError(
            f"setup command `{command}` failed (exit {completed.returncode}) in {cwd}. "
            f"This is an environment problem, not a problem with the diff -- the worktree's "
            f"dependencies are not installed, so no check can be trusted. Output tail:\n"
            f"{_tail(completed.stdout or '')}"
        )


def evaluate(
    *,
    changed: list[str],
    diff_text: str,
    spec_text: str,
    check_cmd: str,
    max_diff_lines: int,
    check_timeout_s: int,
    cwd: Path,
    setup_cmd: str | None = None,
    runner: CheckRunner = run_check_cmd,
) -> GateResult:
    """Run the gates in order and return the first stage that failed.

    Not "collect every failure": scope and size are structural problems that
    change what the fix even is, and a test suite's output on an out-of-scope
    diff describes a build that should not exist. The builder gets one coherent
    reason at a time.

    setup_cmd runs only once the cheap gates have passed, so an out-of-scope
    diff is rejected without paying to install anything.
    """
    cheap = check_scope(changed, spec_text) + check_size(diff_text, max_diff_lines)
    if cheap:
        return GateResult(passed=False, failures=tuple(cheap))

    if setup_cmd:
        run_setup_cmd(setup_cmd, cwd, check_timeout_s, runner)  # raises GateError

    failures = check_command(check_cmd, cwd, check_timeout_s, runner)
    return GateResult(passed=not failures, failures=tuple(failures))
