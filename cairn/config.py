"""Load and validate ~/.config/cairn/config.toml.

Unrecognised top-level keys, missing required keys, and worker models outside
the allowlist are all hard errors: this module never silently defaults.
"""

from __future__ import annotations

import tomllib
from dataclasses import dataclass, field, field
from pathlib import Path

DEFAULT_CONFIG_PATH = Path.home() / ".config" / "cairn" / "config.toml"

_TOP_LEVEL_KEYS = {"linear", "budget", "workers", "models", "repos", "states", "gates"}
_LINEAR_KEYS = {"api_key", "bot_user_id", "team_key"}
_BUDGET_KEYS = {"monthly_usd", "per_issue_usd", "max_review_iterations"}
_WORKER_ROLES = {"spec", "build", "review"}
_WORKER_REQUIRED_KEYS = {"cmd", "model"}
_WORKER_KEYS = _WORKER_REQUIRED_KEYS | {"env"}
_WORKERS_TOP_KEYS = _WORKER_ROLES | {"sandbox"}
_MODELS_REQUIRED_KEYS = {"allowlist"}
_MODELS_KEYS = {"allowlist", "pricing"}
_PRICING_KEYS = {"input_per_mtok_usd", "cached_input_per_mtok_usd", "output_per_mtok_usd"}
_REPO_REQUIRED_KEYS = {"path", "base_branch", "check_cmd"}
_REPO_KEYS = _REPO_REQUIRED_KEYS | {"setup_cmd"}
_GATES_KEYS = {"max_diff_lines", "check_timeout_s"}
# Linear workflow-state names each phase transitions an issue to/through --
# see cairn/phases.py for exactly where each one is used, and cairn/reconcile.py
# for the guard table that reads FROM these states.
_STATE_KEYS = {"todo", "human_review", "review", "ready_to_merge", "development", "blocked", "post_pr"}


class ConfigError(Exception):
    """Raised when config is missing, malformed, or fails validation."""


@dataclass(frozen=True)
class WorkerConfig:
    cmd: str
    model: str
    # Extra environment for this worker's subprocess only, merged over the
    # parent environment. This is what lets one phase run against a different
    # provider than another: the `claude` CLI speaks to whatever
    # ANTHROPIC_BASE_URL points at, so a per-worker env is the difference
    # between "every phase uses one vendor" and the cross-vendor review this
    # project is built around. Empty by default -- the worker inherits the
    # parent environment unchanged.
    env: dict[str, str] = field(default_factory=dict)

    @property
    def is_third_party(self) -> bool:
        """Whether this worker points the CLI at a non-vendor endpoint.

        Such a worker cannot report a dollar cost the way the vendor's own CLI
        does, so run.py requires a pricing entry for it -- see _check_pricing.
        """
        return "ANTHROPIC_BASE_URL" in self.env


@dataclass(frozen=True)
class RepoConfig:
    path: str
    base_branch: str
    # Compile / test / lint / typecheck, run in the worktree before the review
    # model is invoked (see cairn/gates.py). Required, and deliberately so: a repo
    # with no deterministic checks makes the reviewer do a compiler's job at a
    # model's price. A repo that genuinely has none must say `check_cmd = "true"`
    # and mean it, rather than get there by omission.
    check_cmd: str
    # Optional. Installs dependencies into the issue's worktree before checks
    # run -- a fresh worktree has only tracked files, so no .venv, node_modules,
    # or target/. Its failure is an environment error, never a verdict on the
    # diff; see cairn/gates.py.
    setup_cmd: str | None = None


@dataclass(frozen=True)
class ModelPricing:
    """USD per million tokens, as published by the model's vendor.

    Only ever consulted for workers whose CLI does not report a dollar cost
    itself -- see cairn/run.py. `claude -p --output-format json` returns a real
    `total_cost_usd`, so a Claude run never reads these numbers even when they
    are configured; `codex exec --json` reports token counts only, which is the
    entire reason this table exists.
    """

    input_per_mtok_usd: float
    cached_input_per_mtok_usd: float
    output_per_mtok_usd: float


@dataclass(frozen=True)
class States:
    todo: str
    human_review: str
    review: str
    ready_to_merge: str
    # reconcile.py's guard table calls this state "Ready to Develop" -- it's
    # the same Linear state a human moves an issue to after approving its
    # spec, and the one phases.review() moves a failed review back to for
    # rework (see phases.py). Kept as `development` (its original field name)
    # rather than renamed, since nothing about its behavior actually changed.
    development: str
    blocked: str
    post_pr: str


@dataclass(frozen=True)
class Config:
    linear_api_key: str
    linear_bot_user_id: str
    linear_team_key: str
    budget_monthly_usd: float
    budget_per_issue_usd: float
    budget_max_review_iterations: int
    workers: dict[str, WorkerConfig]
    workers_sandbox: str | None
    models_allowlist: list[str]
    repos: dict[str, RepoConfig]
    states: States
    gates_max_diff_lines: int
    gates_check_timeout_s: int
    # Keyed by model string. Required for every allowlisted model as soon as
    # any worker runs on codex (see _validate_pricing); empty otherwise.
    models_pricing: dict[str, ModelPricing] = field(default_factory=dict)


def load(path: str | Path | None = None) -> Config:
    path = Path(path) if path is not None else DEFAULT_CONFIG_PATH

    if not path.is_file():
        raise ConfigError(f"config file not found: {path}")

    try:
        with path.open("rb") as f:
            raw = tomllib.load(f)
    except tomllib.TOMLDecodeError as e:
        raise ConfigError(f"config file {path} is not valid TOML: {e}") from e

    _reject_unknown(raw.keys(), _TOP_LEVEL_KEYS, "top level")
    for key in _TOP_LEVEL_KEYS:
        if key not in raw:
            raise ConfigError(f"missing required top-level key: {key}")

    linear = _validate_table(raw["linear"], _LINEAR_KEYS, _LINEAR_KEYS, "linear")
    budget = _validate_table(raw["budget"], _BUDGET_KEYS, _BUDGET_KEYS, "budget")
    workers, workers_sandbox = _load_workers(raw["workers"])
    models = _validate_table(raw["models"], _MODELS_REQUIRED_KEYS, _MODELS_KEYS, "models")
    repos = _load_repos(raw["repos"])
    gates = _validate_table(raw["gates"], _GATES_KEYS, _GATES_KEYS, "gates")
    for key in _GATES_KEYS:
        value = gates[key]
        if not isinstance(value, int) or isinstance(value, bool) or value <= 0:
            raise ConfigError(f"gates.{key} must be a positive integer")

    states_table = _validate_table(raw["states"], _STATE_KEYS, _STATE_KEYS, "states")
    for key in _STATE_KEYS:
        if not isinstance(states_table[key], str) or not states_table[key]:
            raise ConfigError(f"states.{key} must be a non-empty string")

    for key in _LINEAR_KEYS:
        if not isinstance(linear[key], str) or not linear[key]:
            raise ConfigError(f"linear.{key} must be a non-empty string")

    allowlist = models["allowlist"]
    if not isinstance(allowlist, list) or not allowlist or not all(
        isinstance(m, str) and m for m in allowlist
    ):
        raise ConfigError("models.allowlist must be a non-empty list of strings")

    for role, worker in workers.items():
        if worker.model not in allowlist:
            raise ConfigError(
                f"workers.{role}.model {worker.model!r} is not in models.allowlist {allowlist}"
            )

    pricing = _load_pricing(models.get("pricing"))
    _validate_pricing_coverage(pricing, workers, allowlist)

    team_key = linear["team_key"]
    if team_key not in repos:
        raise ConfigError(
            f"repos.{team_key} is required (matches linear.team_key) but missing"
        )

    max_review_iterations = budget["max_review_iterations"]
    if not isinstance(max_review_iterations, int) or isinstance(max_review_iterations, bool):
        raise ConfigError("budget.max_review_iterations must be an integer")

    for numeric_key in ("monthly_usd", "per_issue_usd"):
        value = budget[numeric_key]
        if not isinstance(value, (int, float)) or isinstance(value, bool):
            raise ConfigError(f"budget.{numeric_key} must be a number")

    return Config(
        linear_api_key=linear["api_key"],
        linear_bot_user_id=linear["bot_user_id"],
        linear_team_key=team_key,
        budget_monthly_usd=float(budget["monthly_usd"]),
        budget_per_issue_usd=float(budget["per_issue_usd"]),
        budget_max_review_iterations=max_review_iterations,
        workers=workers,
        workers_sandbox=workers_sandbox,
        models_allowlist=list(allowlist),
        repos=repos,
        states=States(**{key: states_table[key] for key in _STATE_KEYS}),
        gates_max_diff_lines=gates["max_diff_lines"],
        gates_check_timeout_s=gates["check_timeout_s"],
        models_pricing=pricing,
    )


def _reject_unknown(actual_keys, allowed_keys: set[str], context: str) -> None:
    unknown = set(actual_keys) - allowed_keys
    if unknown:
        raise ConfigError(f"unknown key(s) in {context}: {', '.join(sorted(unknown))}")


def _validate_table(table, required_keys: set[str], allowed_keys: set[str], context: str) -> dict:
    if not isinstance(table, dict):
        raise ConfigError(f"{context} must be a table")
    _reject_unknown(table.keys(), allowed_keys, context)
    for key in required_keys:
        if key not in table:
            raise ConfigError(f"missing required key: {context}.{key}")
    return table


def _load_workers(table) -> tuple[dict[str, WorkerConfig], str | None]:
    if not isinstance(table, dict):
        raise ConfigError("workers must be a table")
    _reject_unknown(table.keys(), _WORKERS_TOP_KEYS, "workers")
    for role in _WORKER_ROLES:
        if role not in table:
            raise ConfigError(f"missing required key: workers.{role}")

    workers: dict[str, WorkerConfig] = {}
    for role in _WORKER_ROLES:
        entry = _validate_table(table[role], _WORKER_REQUIRED_KEYS, _WORKER_KEYS, f"workers.{role}")
        if not isinstance(entry["cmd"], str) or not entry["cmd"]:
            raise ConfigError(f"workers.{role}.cmd must be a non-empty string")
        if not isinstance(entry["model"], str) or not entry["model"]:
            raise ConfigError(f"workers.{role}.model must be a non-empty string")
        workers[role] = WorkerConfig(
            cmd=entry["cmd"], model=entry["model"], env=_load_worker_env(entry.get("env"), role)
        )

    # Optional. Gates cairn/run.py's `--dangerously-skip-permissions` guard: that
    # flag is only ever passed when workers.sandbox == "docker". Absent means
    # "not sandboxed" -- the guard treats None the same as any other non-docker
    # value (fails loud rather than silently permitting the bypass).
    sandbox = table.get("sandbox")
    if sandbox is not None and (not isinstance(sandbox, str) or not sandbox):
        raise ConfigError("workers.sandbox must be a non-empty string if set")

    return workers, sandbox


def _load_pricing(table) -> dict[str, ModelPricing]:
    if table is None:
        return {}
    if not isinstance(table, dict):
        raise ConfigError("models.pricing must be a table")

    pricing: dict[str, ModelPricing] = {}
    for model, entry in table.items():
        context = f"models.pricing.{model}"
        entry = _validate_table(entry, _PRICING_KEYS, _PRICING_KEYS, context)
        values: dict[str, float] = {}
        for key in _PRICING_KEYS:
            value = entry[key]
            if not isinstance(value, (int, float)) or isinstance(value, bool):
                raise ConfigError(f"{context}.{key} must be a number")
            if value < 0:
                raise ConfigError(f"{context}.{key} must not be negative")
            values[key] = float(value)
        pricing[model] = ModelPricing(**values)
    return pricing


def _validate_pricing_coverage(
    pricing: dict[str, ModelPricing], workers: dict[str, WorkerConfig], allowlist: list[str]
) -> None:
    """Fail at config load, not mid-run, if a worker that cannot report its own
    cost could ever run a model cairn cannot price.

    Two kinds of worker can't: `codex exec --json` reports token counts but no
    dollar cost, and the `claude` CLI pointed at a third-party
    ANTHROPIC_BASE_URL (WorkerConfig.is_third_party) has no price list for
    whatever model is on the other end -- run.py's `_self_reports_cost` draws
    this exact line, and this check must draw it the same way, or a
    third-party claude worker with a pricing gap loads clean here and only
    dies with MissingPricing on its first real run, contradicting run.py's own
    docstring ("config.py already refuses to load a config that could hit
    this").

    The check covers the whole allowlist rather than just the configured
    worker models because a per-issue ```cairn override can point a worker at any
    allowlisted model, and discovering the gap then would mean discovering it
    after the money was already spent.
    """
    if not any(worker.cmd == "codex" or worker.is_third_party for worker in workers.values()):
        return
    missing = [model for model in allowlist if model not in pricing]
    if missing:
        raise ConfigError(
            f"models.pricing is missing entries for {missing}: a worker cannot report its own "
            "cost (codex reports token counts but no dollar cost; a third-party ANTHROPIC_BASE_URL "
            "has no price list of its own), so every allowlisted model needs a price for the "
            "budget guard to see its spend"
        )


def _load_worker_env(raw, role: str) -> dict[str, str]:
    """`workers.<role>.env` -- a flat table of string environment variables.

    Deliberately strict about types: a TOML integer or bare boolean here would
    silently become the string "1"/"True" in the subprocess environment, and a
    mistyped API key or base URL fails at the worst possible moment (mid-run,
    as an auth error from a third-party endpoint) rather than at config load.
    """
    if raw is None:
        return {}
    if not isinstance(raw, dict):
        raise ConfigError(f"workers.{role}.env must be a table of string keys to string values")
    env: dict[str, str] = {}
    for key, value in raw.items():
        if not isinstance(value, str) or not value:
            raise ConfigError(f"workers.{role}.env.{key} must be a non-empty string")
        env[key] = value
    return env


def _load_repos(table) -> dict[str, RepoConfig]:
    if not isinstance(table, dict):
        raise ConfigError("repos must be a table")
    if not table:
        raise ConfigError("repos must define at least one team")

    repos: dict[str, RepoConfig] = {}
    for team_key, entry in table.items():
        entry = _validate_table(entry, _REPO_REQUIRED_KEYS, _REPO_KEYS, f"repos.{team_key}")
        for key in _REPO_REQUIRED_KEYS:
            if not isinstance(entry[key], str) or not entry[key]:
                raise ConfigError(f"repos.{team_key}.{key} must be a non-empty string")
        setup_cmd = entry.get("setup_cmd")
        if setup_cmd is not None and (not isinstance(setup_cmd, str) or not setup_cmd):
            raise ConfigError(f"repos.{team_key}.setup_cmd must be a non-empty string if set")
        repos[team_key] = RepoConfig(
            path=entry["path"],
            base_branch=entry["base_branch"],
            check_cmd=entry["check_cmd"],
            setup_cmd=setup_cmd,
        )
    return repos
