"""Invoke a worker (claude or codex) on an issue's worktree. This is the module
that spends money, so its guards run before its features: budget preflight,
the claim lock, and the read-only/skip-permissions assertions all happen
before a single subprocess starts, and a `finally` guarantees the run's store
row is never left dangling in 'running' even if something above us crashes.

--------------------------------------------------------------------------
Flags confirmed at build time (2026-08-07), not assumed:

claude -- confirmed via the real, locally installed `claude --help`
(version 2.1.215) *and* a real `claude -p ... --output-format json` call:
  - `-p, --print` is a boolean flag; the prompt is a separate positional arg
    (or read from stdin if omitted -- see --input-format).
  - `--output-format json` is a real, valid choice ("text"|"json"|"stream-json").
  - `--model <model>`, confirmed.
  - `--allowedTools, --allowed-tools <tools...>` is real and variadic (accepts
    multiple following tokens) -- passed here as separate argv items rather
    than one comma-joined string, since tool patterns like "Bash(git *)"
    contain spaces that a naive CSV join could mis-split.
  - `--dangerously-skip-permissions` is real and exact (distinct from
    `--allow-dangerously-skip-permissions`, which only enables the *option*
    rather than bypassing directly -- not what we want).
  - `--max-budget-usd <amount>` is real ("only works with --print"). Not asked
    for by the task, but it's a second, independent circuit breaker against
    cairn's own store-based budget accounting having a bug, so it's included.
  - There is **no** `--cwd` flag and **no** `--max-turns` flag in this
    version, despite the task text assuming both. Confirmed by grepping the
    full --help output for "cwd" and "turn" -- neither names a flag. Working
    directory is instead set via the subprocess's own `cwd`, which is what
    claude actually reads from (host OS cwd). There is no turn cap flag to
    pass; wall-clock `timeout_s` plus `--max-budget-usd` are what bound cost
    instead.
  - A real invocation confirms the exact JSON envelope: top-level keys
    `type`, `subtype`, `is_error`, `num_turns`, `session_id`, `total_cost_usd`,
    `result`, `usage`, etc. -- exactly the fields the task named.

codex -- confirmed via `npx --yes @openai/codex exec --help` (no `codex` was
preinstalled) *and* two real `codex exec --json` calls (one success, one
induced failure via a bogus --model):
  - The non-interactive subcommand is `codex exec`, not a flag on `codex`.
  - `-m, --model <MODEL>` and `-C, --cd <DIR>` ("working root") are real.
  - `-s, --sandbox <SANDBOX_MODE>` takes exactly `read-only | workspace-write
    | danger-full-access` -- codex's own tool-permission tiers, distinct from
    claude's tool-allowlist model.
  - `--dangerously-bypass-approvals-and-sandbox` is codex's equivalent of
    claude's `--dangerously-skip-permissions` ("Skip all confirmation prompts
    and execute commands without sandboxing. EXTREMELY DANGEROUS.").
  - **This module never passes that flag.** Unlike claude, whose fixed
    `--allowedTools` list can't practically cover a build agent's open-ended
    Bash usage, codex's `--sandbox workspace-write` tier already grants
    full non-interactive write access within the workspace without needing
    the "dangerous" bypass. So the docker-sandbox gate (see
    `_check_skip_permissions`) only ever fires for claude.
  - `--json` prints **JSONL events**, not one final object like claude. A real
    run showed: `{"type":"thread.started","thread_id":"..."}`,
    `{"type":"turn.started"}`,
    `{"type":"item.completed","item":{"type":"agent_message","text":"..."}}`,
    `{"type":"turn.completed","usage":{"input_tokens":N,"output_tokens":N,...}}`.
    A real failure (bogus --model) showed `{"type":"error","message":"..."}`
    and `{"type":"turn.failed","error":{"message":"..."}}`.
  - **codex's JSONL stream never reports a dollar cost anywhere -- only token
    counts.** There is no `--cost`/`--price`/`--usage` flag either (grepped
    --help). Dollars are therefore reconstructed here from the token counts on
    `turn.completed` and the per-model rates in `config.models_pricing`
    (`[models.pricing.<model>]`, USD per million tokens). config.py refuses to
    load a config where any worker runs on codex and an allowlisted model has
    no price, and `_check_pricing` re-checks before the process is spawned, so
    a codex run can never silently record 0 and hide its spend from the budget
    guard. `cached_input_tokens` is treated as a *subset* of `input_tokens`
    (codex reports it that way) and billed at the cached rate.
--------------------------------------------------------------------------
"""

from __future__ import annotations

import json
import logging
import os
import signal
import subprocess
import threading
from dataclasses import dataclass, field
from logging.handlers import RotatingFileHandler
from pathlib import Path
from typing import Any, Callable, Optional

from .config import Config, ModelPricing
from .store import Store

LOG_DIR = Path.home() / ".local" / "state" / "cairn"
LOG_FILE = LOG_DIR / "run.log"
_LOG_ARG_TRUNCATE = 200

STDIN_THRESHOLD_BYTES = 8 * 1024
SAFE_READ_ONLY_TOOLS = frozenset({"Read", "Glob", "Grep"})

_STDOUT_TAIL_CHARS = 2000


class RunError(Exception):
    """Base for run.py's own guard failures. Subprocess/parsing failures are
    *not* raised as exceptions -- they're folded into a failed RunResult
    instead (see invoke()'s docstring)."""


class BudgetExceeded(RunError):
    pass


class AlreadyRunning(RunError):
    pass


class UnsafeReadOnlyTools(RunError):
    pass


class SkipPermissionsNotAllowed(RunError):
    pass


class MissingPricing(RunError):
    pass


@dataclass(frozen=True)
class RunSpec:
    issue_id: str
    phase: str
    worker: str  # "claude" | "codex"
    model: str
    prompt: str
    cwd: Path
    allowed_tools: list[str]
    timeout_s: int
    read_only: bool
    # Per-worker environment, merged over the parent's. Carries
    # ANTHROPIC_BASE_URL / ANTHROPIC_AUTH_TOKEN when this phase runs the
    # `claude` CLI against a third-party Anthropic-compatible endpoint.
    env: dict[str, str] = field(default_factory=dict)


@dataclass(frozen=True)
class RunResult:
    cost_micros: int
    session_id: str | None
    exit_code: int | None
    stdout: str
    parsed: Any  # dict for claude (raw JSON envelope); list[dict] for codex (raw JSONL events); None if unparseable
    is_error: bool
    error: str | None
    cache_read_tokens: int = 0
    uncached_input_tokens: int = 0


def usd_to_micros(usd: float) -> int:
    return round(usd * 1_000_000)


def _tail(text: str, n: int = _STDOUT_TAIL_CHARS) -> str:
    return text if len(text) <= n else f"...[truncated]...{text[-n:]}"


# -- logging -----------------------------------------------------------------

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
        logger = logging.getLogger("cairn.run")
        logger.setLevel(logging.INFO)
        logger.propagate = False
        if not logger.handlers:
            handler = RotatingFileHandler(LOG_FILE, maxBytes=10 * 1024 * 1024, backupCount=5)
            handler.setFormatter(logging.Formatter("%(asctime)s %(levelname)s %(message)s"))
            logger.addHandler(handler)
        _logger = logger
        return logger


def _log_invocation(spec: RunSpec, argv: list[str]) -> None:
    logged_argv = [
        arg if len(arg) <= _LOG_ARG_TRUNCATE else f"{arg[:_LOG_ARG_TRUNCATE]}...[{len(arg)} chars total]"
        for arg in argv
    ]
    _get_logger().info(
        "invoke issue=%s phase=%s worker=%s model=%s read_only=%s argv=%s",
        spec.issue_id, spec.phase, spec.worker, spec.model, spec.read_only, logged_argv,
    )


def _log_codex_usage_gap(spec: RunSpec) -> None:
    _get_logger().warning(
        "issue=%s phase=%s: codex run reported no token usage on any "
        "turn.completed event -- cost_micros recorded as 0. This run's spend is "
        "invisible to the budget guard.",
        spec.issue_id, spec.phase,
    )


# -- preflight guards ----------------------------------------------------------


def _check_budget(store: Store, config: Config, issue_id: str) -> None:
    # store.*_cost_micros() are integer microdollars; config budgets are USD
    # floats -- compare in the same unit rather than the raw values.
    month_spent = store.month_cost_micros()
    month_budget = usd_to_micros(config.budget_monthly_usd)
    if month_spent >= month_budget:
        raise BudgetExceeded(
            f"monthly budget exceeded: spent ${month_spent / 1_000_000:.2f} of "
            f"${config.budget_monthly_usd:.2f} budgeted this month"
        )

    issue_spent = store.issue_cost_micros(issue_id)
    issue_budget = usd_to_micros(config.budget_per_issue_usd)
    if issue_spent >= issue_budget:
        raise BudgetExceeded(
            f"per-issue budget exceeded for {issue_id}: spent ${issue_spent / 1_000_000:.2f} of "
            f"${config.budget_per_issue_usd:.2f} budgeted for this issue"
        )


def _check_read_only_tools(spec: RunSpec) -> None:
    """read_only=True must never carry a write/network tool -- checked here
    regardless of what the caller intended, per the task's explicit
    "don't rely on the caller" requirement. Deliberately an allowlist (only
    Read/Glob/Grep pass), not a blocklist: an unrecognised tool name is
    rejected by default rather than assumed safe."""
    if not spec.read_only:
        return
    disallowed = [t for t in spec.allowed_tools if t not in SAFE_READ_ONLY_TOOLS]
    if disallowed:
        raise UnsafeReadOnlyTools(
            f"{spec.issue_id}/{spec.phase}: read_only=True run requested disallowed tools "
            f"{disallowed}; read-only runs may only use {sorted(SAFE_READ_ONLY_TOOLS)}"
        )


def _self_reports_cost(spec: RunSpec) -> bool:
    """Whether this worker's CLI will report a dollar cost of its own.

    Two kinds of worker cannot: `codex exec --json` emits token counts and no
    price at all, and the `claude` CLI pointed at a third-party
    Anthropic-compatible endpoint has no price list for the model it is talking
    to. Both are priced from config.models_pricing instead.
    """
    return spec.worker == "claude" and "ANTHROPIC_BASE_URL" not in spec.env


def _check_pricing(spec: RunSpec, config: Config) -> None:
    """A worker that cannot report its own cost must be priceable before it is
    allowed to spend anything.

    config.py already refuses to load a config that could hit this, so reaching
    it means the Config was built some other way (a test, a caller constructing
    one directly). Checked here anyway, in the preflight next to the budget
    check, because the failure mode it prevents -- a run silently recording
    cost_micros=0 -- is exactly the kind the budget guard cannot recover from.
    """
    if _self_reports_cost(spec):
        return
    if spec.model not in config.models_pricing:
        raise MissingPricing(
            f"{spec.issue_id}/{spec.phase}: no models.pricing entry for {spec.model!r}. "
            f"The {spec.worker!r} worker cannot report its own cost "
            f"({'third-party endpoint' if spec.env.get('ANTHROPIC_BASE_URL') else 'codex reports tokens only'}), "
            f"so its spend could not be recorded"
        )


def _needs_full_bypass(spec: RunSpec) -> bool:
    """Whether this invocation would need claude's --dangerously-skip-permissions.
    See module docstring: codex's --sandbox workspace-write covers the same
    need without a dangerous bypass, so this is claude-only."""
    return spec.worker == "claude" and not spec.read_only


def _check_skip_permissions(spec: RunSpec, config: Config) -> None:
    """The one place --dangerously-skip-permissions eligibility is decided."""
    if _needs_full_bypass(spec) and config.workers_sandbox != "docker":
        raise SkipPermissionsNotAllowed(
            f"{spec.issue_id}/{spec.phase}: claude run needs --dangerously-skip-permissions "
            f"(read_only=False) but workers.sandbox is {config.workers_sandbox!r}, not 'docker'"
        )


# -- argv building --------------------------------------------------------------


def _prompt_placement(prompt: str) -> tuple[list[str], str | None]:
    """(extra argv for an inline prompt, stdin payload) -- exactly one is non-empty."""
    if len(prompt.encode("utf-8")) > STDIN_THRESHOLD_BYTES:
        return [], prompt
    return [prompt], None


def _remaining_budget_usd(store: Store, config: Config, issue_id: str) -> float:
    month_remaining = config.budget_monthly_usd - store.month_cost_micros() / 1_000_000
    issue_remaining = config.budget_per_issue_usd - store.issue_cost_micros(issue_id) / 1_000_000
    return max(0.0, min(month_remaining, issue_remaining))


def _build_claude_argv(spec: RunSpec, remaining_budget_usd: float) -> tuple[list[str], str | None]:
    argv = [spec.worker, "-p", "--output-format", "json", "--model", spec.model]
    if spec.allowed_tools:
        argv += ["--allowedTools", *spec.allowed_tools]
    if _needs_full_bypass(spec):
        argv.append("--dangerously-skip-permissions")
    argv += ["--max-budget-usd", f"{remaining_budget_usd:.4f}"]

    inline_prompt, stdin_data = _prompt_placement(spec.prompt)
    argv += inline_prompt
    return argv, stdin_data


def _build_codex_argv(spec: RunSpec, remaining_budget_usd: float) -> tuple[list[str], str | None]:
    del remaining_budget_usd  # codex exec has no dollar-budget flag (confirmed via --help)
    sandbox_mode = "read-only" if spec.read_only else "workspace-write"
    argv = [
        spec.worker, "exec",
        "--json",
        "--model", spec.model,
        "--sandbox", sandbox_mode,
        "--cd", str(spec.cwd),
    ]
    inline_prompt, stdin_data = _prompt_placement(spec.prompt)
    argv += inline_prompt
    return argv, stdin_data


def _build_argv(spec: RunSpec, store: Store, config: Config) -> tuple[list[str], str | None]:
    remaining_budget_usd = _remaining_budget_usd(store, config, spec.issue_id)
    if spec.worker == "claude":
        return _build_claude_argv(spec, remaining_budget_usd)
    if spec.worker == "codex":
        return _build_codex_argv(spec, remaining_budget_usd)
    raise ValueError(f"unknown worker {spec.worker!r}; expected 'claude' or 'codex'")


# -- subprocess execution --------------------------------------------------------


def run_subprocess(
    argv: list[str],
    stdin_data: str | None,
    cwd: Path,
    timeout_s: int,
    env: dict[str, str] | None = None,
) -> subprocess.CompletedProcess:
    """The one place a worker process is actually spawned. Starts it in its own
    process group (`start_new_session=True`) so that on timeout we can kill
    everything it spawned (e.g. a test runner it shelled out to), not just the
    direct child -- `subprocess.run(timeout=...)` alone only kills the direct
    child and would leave such descendants running.

    `env` is *merged over* the parent environment rather than replacing it: a
    worker still needs PATH, HOME, and the rest to run at all. It exists so one
    phase can point the CLI at a different provider than another."""
    process = subprocess.Popen(
        argv,
        cwd=str(cwd),
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        start_new_session=True,
        env={**os.environ, **env} if env else None,
    )
    try:
        stdout, stderr = process.communicate(input=stdin_data, timeout=timeout_s)
    except subprocess.TimeoutExpired:
        _kill_process_group(process)
        try:
            stdout, stderr = process.communicate(timeout=5)
        except subprocess.TimeoutExpired:
            process.kill()
            stdout, stderr = process.communicate()
        raise subprocess.TimeoutExpired(argv, timeout_s, output=stdout, stderr=stderr)
    return subprocess.CompletedProcess(argv, process.returncode, stdout, stderr)


def _kill_process_group(process: subprocess.Popen) -> None:
    try:
        pgid = os.getpgid(process.pid)
        os.killpg(pgid, signal.SIGKILL)
    except ProcessLookupError:
        pass  # already gone


RunSubprocess = Callable[
    [list[str], Optional[str], Path, int, Optional[dict]], subprocess.CompletedProcess
]


# -- result parsing ---------------------------------------------------------------


def _parse_claude_json(stdout: str) -> dict | None:
    """Parse the `claude -p --output-format json` envelope.

    Deliberately does *not* require `total_cost_usd`. The CLI computes that
    field from its vendor's own price list, so it is absent (or zero) whenever
    ANTHROPIC_BASE_URL points at a third-party Anthropic-compatible endpoint --
    Moonshot, Z.ai, MiniMax and the rest. Requiring it here rejected those runs
    as "unparseable output" even though the response was perfectly well-formed
    and the work had already been done and paid for. Cost for those workers is
    reconstructed from `usage` and the configured price table instead; see
    _summarize_claude.
    """
    try:
        data = json.loads(stdout)
    except json.JSONDecodeError:
        return None
    if not isinstance(data, dict) or "result" not in data:
        return None
    return data


def _parse_codex_jsonl(stdout: str) -> list[dict] | None:
    events: list[dict] = []
    for line in stdout.splitlines():
        line = line.strip()
        if not line:
            continue
        try:
            event = json.loads(line)
        except json.JSONDecodeError:
            continue  # tolerate stray non-JSON lines (e.g. "Reading additional input from stdin...")
        if isinstance(event, dict) and "type" in event:
            events.append(event)
    return events or None


@dataclass
class _Summary:
    cost_micros: int
    session_id: str | None
    is_error: bool
    message: str | None
    # False only when a codex run reported no token usage at all, so
    # cost_micros=0 means "unknown" rather than "free" -- worth a loud warning.
    priced: bool = True
    cache_read_tokens: int = 0
    uncached_input_tokens: int = 0


def _claude_cost_micros(data: dict, pricing: ModelPricing | None) -> tuple[int, bool]:
    """(cost, was_priced) for a claude-CLI run.

    Prefers the CLI's own `total_cost_usd`. When that is missing or zero -- the
    normal case against a third-party endpoint, where the CLI has no price list
    for the model -- falls back to the configured per-model rates applied to the
    reported token usage, exactly as the codex path does. Returns priced=False
    only when neither source can produce a number, so the caller can warn rather
    than silently book the run at $0.
    """
    reported = data.get("total_cost_usd")
    if isinstance(reported, (int, float)) and reported > 0:
        return usd_to_micros(reported), True

    usage = data.get("usage") or {}
    if pricing is None or not usage:
        return 0, False

    cached = int(usage.get("cache_read_input_tokens") or 0)
    uncached = int(usage.get("input_tokens") or 0) + int(usage.get("cache_creation_input_tokens") or 0)
    output = int(usage.get("output_tokens") or 0)
    usd = (
        uncached * pricing.input_per_mtok_usd
        + cached * pricing.cached_input_per_mtok_usd
        + output * pricing.output_per_mtok_usd
    ) / 1_000_000
    return usd_to_micros(usd), True


def _summarize_claude(data: dict, pricing: ModelPricing | None = None) -> _Summary:
    usage = data.get("usage") or {}
    cost_micros, priced = _claude_cost_micros(data, pricing)
    return _Summary(
        priced=priced,
        cost_micros=cost_micros,
        session_id=data.get("session_id"),
        is_error=bool(data.get("is_error", False)),
        message=data.get("result"),
        # Cache accounting. Prefix-cache hit rate is the single largest lever on
        # input spend, and the failure mode is silent: a prefix that is not
        # actually stable keeps paying the cache *write* premium and never earns
        # a read back. That is invisible in a dollar total and obvious in this
        # ratio, so it is recorded per run and reported by `cairn metrics`.
        cache_read_tokens=int(usage.get("cache_read_input_tokens") or 0),
        uncached_input_tokens=int(usage.get("input_tokens") or 0)
        + int(usage.get("cache_creation_input_tokens") or 0),
    )


def _codex_token_totals(events: list[dict]) -> dict[str, int] | None:
    """Summed token usage across every turn.completed event, or None if the
    stream carried no usage at all (a run that failed before its first turn
    finished, or a codex version that stopped reporting it)."""
    totals = {"input_tokens": 0, "cached_input_tokens": 0, "output_tokens": 0}
    seen = False
    for event in events:
        if event.get("type") != "turn.completed":
            continue
        usage = event.get("usage")
        if not isinstance(usage, dict):
            continue
        seen = True
        for key in totals:
            value = usage.get(key)
            if isinstance(value, int) and not isinstance(value, bool):
                totals[key] += value
    return totals if seen else None


def codex_cost_micros(totals: dict[str, int], pricing: ModelPricing) -> int:
    """Token counts -> integer microdollars.

    `cached_input_tokens` is a subset of `input_tokens` in codex's reporting,
    so the uncached remainder is what gets billed at the full input rate;
    clamped at 0 so a codex version that ever reported them as disjoint
    produces an over-estimate rather than a negative cost.
    """
    cached = totals["cached_input_tokens"]
    uncached = max(0, totals["input_tokens"] - cached)
    usd = (
        uncached * pricing.input_per_mtok_usd
        + cached * pricing.cached_input_per_mtok_usd
        + totals["output_tokens"] * pricing.output_per_mtok_usd
    ) / 1_000_000
    return usd_to_micros(usd)


def _summarize_codex(events: list[dict], pricing: ModelPricing) -> _Summary:
    session_id = None
    is_error = False
    messages: list[str] = []
    for event in events:
        event_type = event.get("type")
        if event_type == "thread.started":
            session_id = event.get("thread_id")
        elif event_type in ("turn.failed", "error"):
            is_error = True
            err = event.get("error")
            message = err.get("message") if isinstance(err, dict) else event.get("message")
            if message:
                messages.append(str(message))
        elif event_type == "item.completed":
            item = event.get("item")
            if isinstance(item, dict) and item.get("type") == "error":
                is_error = True
                if item.get("message"):
                    messages.append(str(item["message"]))
    # See module docstring: codex never reports a dollar cost, so it is
    # reconstructed from token counts and the configured per-model rates.
    totals = _codex_token_totals(events)
    cost_micros = codex_cost_micros(totals, pricing) if totals is not None else 0
    return _Summary(
        cost_micros=cost_micros,
        session_id=session_id,
        is_error=is_error,
        message="; ".join(messages) or None,
        priced=totals is not None,
        cache_read_tokens=(totals or {}).get("cached_input_tokens", 0),
        uncached_input_tokens=max(
            0, (totals or {}).get("input_tokens", 0) - (totals or {}).get("cached_input_tokens", 0)
        ),
    )


def _salvage_timeout_cost(spec: RunSpec, stdout: str, config: Config) -> tuple[int, int, int]:
    """(cost_micros, cache_read_tokens, uncached_input_tokens) recoverable from
    whatever a killed worker had flushed to stdout before the timeout.

    A timed-out run still billed real tokens for whatever it completed before
    the kill, and booking that at $0 -- the alternative -- makes the budget
    guard blind to exactly the runs most likely to be retried (see
    store.fail()'s own docstring on this). codex's `--json` mode is JSONL, one
    event per line as it happens, so a run killed mid-turn can still have
    several complete, priced `turn.completed` events in its partial output.
    claude's `--output-format json` is a single object written only once the
    whole run finishes, so a claude timeout almost never yields anything
    parseable here -- that's an inherent limit of the CLI's output format, not
    a bug in this function.
    """
    if spec.worker == "codex":
        events = _parse_codex_jsonl(stdout)
        if events is None:
            return 0, 0, 0
        totals = _codex_token_totals(events)
        if totals is None:
            return 0, 0, 0
        pricing = config.models_pricing.get(spec.model)
        if pricing is None:
            return 0, 0, 0
        cached = totals["cached_input_tokens"]
        return (
            codex_cost_micros(totals, pricing),
            cached,
            max(0, totals["input_tokens"] - cached),
        )

    data = _parse_claude_json(stdout)
    if data is None:
        return 0, 0, 0
    summary = _summarize_claude(data, config.models_pricing.get(spec.model))
    return summary.cost_micros, summary.cache_read_tokens, summary.uncached_input_tokens


def _execute(
    spec: RunSpec,
    argv: list[str],
    stdin_data: str | None,
    run_subprocess_fn: RunSubprocess,
    config: Config,
) -> RunResult:
    """Never raises for anticipated failure modes (timeout, unparseable
    output, non-zero exit, worker-reported error) -- always returns a
    RunResult describing what happened, so invoke()'s finally can always
    decide finish vs fail from it."""
    try:
        completed = run_subprocess_fn(argv, stdin_data, spec.cwd, spec.timeout_s, spec.env)
    except (FileNotFoundError, PermissionError) as e:
        # The worker CLI is not installed or not executable. An anticipated
        # failure with an obvious fix, so it gets a RunResult with a readable
        # message rather than a traceback out of invoke() -- `codex` in
        # particular is commonly only reachable via npx, never on PATH.
        return RunResult(
            cost_micros=0,
            session_id=None,
            exit_code=None,
            stdout="",
            parsed=None,
            is_error=True,
            error=f"could not run worker {spec.worker!r}: {e}. Is it installed and on PATH?",
        )
    except subprocess.TimeoutExpired as e:
        stdout = e.output or ""
        cost_micros, cache_read, uncached = _salvage_timeout_cost(spec, stdout, config)
        return RunResult(
            cost_micros=cost_micros,
            session_id=None,
            exit_code=None,
            stdout=stdout,
            parsed=None,
            is_error=True,
            error=f"timed out after {spec.timeout_s}s (process group killed); stdout tail: {_tail(stdout)}",
            cache_read_tokens=cache_read,
            uncached_input_tokens=uncached,
        )

    stdout = completed.stdout or ""
    if spec.worker == "claude":
        parsed = _parse_claude_json(stdout)
        summary = (
            _summarize_claude(parsed, config.models_pricing.get(spec.model))
            if parsed is not None
            else None
        )
    else:
        parsed = _parse_codex_jsonl(stdout)
        summary = _summarize_codex(parsed, config.models_pricing[spec.model]) if parsed is not None else None

    if parsed is None or summary is None:
        # "that is a failure -- record the raw stdout tail in the error field,
        # do not try to salvage prose."
        return RunResult(
            cost_micros=0,
            session_id=None,
            exit_code=completed.returncode,
            stdout=stdout,
            parsed=None,
            is_error=True,
            error=f"unparseable {spec.worker} output (exit {completed.returncode}); stdout tail: {_tail(stdout)}",
        )

    if not summary.priced:
        _log_codex_usage_gap(spec)

    is_error = summary.is_error or completed.returncode != 0
    return RunResult(
        cost_micros=summary.cost_micros,
        session_id=summary.session_id,
        exit_code=completed.returncode,
        stdout=stdout,
        parsed=parsed,
        is_error=is_error,
        error=summary.message if is_error else None,
        cache_read_tokens=summary.cache_read_tokens,
        uncached_input_tokens=summary.uncached_input_tokens,
    )


# -- the entry point --------------------------------------------------------------


def invoke(
    spec: RunSpec,
    store: Store,
    config: Config,
    run_subprocess_fn: RunSubprocess = run_subprocess,
) -> RunResult:
    """1) budget preflight (raises BudgetExceeded / MissingPricing), 2) safety
    preflight (raises UnsafeReadOnlyTools / SkipPermissionsNotAllowed), 3) store.claim() (raises
    AlreadyRunning if None) + store.start(), 4) run the worker, 5) parse its
    output, 6) store.finish()/store.fail() in a finally so the row can never
    be left stuck in 'running', 7) return a RunResult.

    Guard exceptions (steps 1-2) are raised *before* claim(), so a rejected
    spec never occupies the issue+phase lock or touches the store at all.
    """
    _check_budget(store, config, spec.issue_id)
    _check_pricing(spec, config)
    _check_read_only_tools(spec)
    _check_skip_permissions(spec, config)

    run = store.claim(spec.issue_id, spec.phase)
    if run is None:
        raise AlreadyRunning(f"{spec.issue_id}/{spec.phase} is already claimed or running")
    store.start(run.id)

    result: RunResult | None = None
    unexpected: BaseException | None = None
    try:
        argv, stdin_data = _build_argv(spec, store, config)
        _log_invocation(spec, argv)
        result = _execute(spec, argv, stdin_data, run_subprocess_fn, config)
        return result
    except BaseException as exc:
        unexpected = exc
        raise
    finally:
        # Token accounting is recorded on both paths: a failed run's input was
        # still billed, and excluding it would flatter the cache hit rate on
        # exactly the runs most likely to be retried.
        if result is not None:
            store.set_tokens(run.id, result.cache_read_tokens, result.uncached_input_tokens)
        if result is not None and not result.is_error:
            store.finish(run.id, cost_micros=result.cost_micros, session_id=result.session_id, exit_code=result.exit_code)
        else:
            cost_micros = result.cost_micros if result is not None else 0
            exit_code = result.exit_code if result is not None else None
            if result is not None:
                error = result.error or "worker reported failure"
            else:
                error = f"unexpected {type(unexpected).__name__}: {unexpected}"
            store.fail(run.id, error=error, exit_code=exit_code, cost_micros=cost_micros)
