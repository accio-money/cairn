"""argparse entrypoint for cairn.

Registers all subcommands up front. `spec`/`build`/`review`/`ship` dispatch to
cairn/phases.py; `reconcile` dispatches to cairn/reconcile.py; `status` is
implemented directly here since it's a store (and, for --all, Linear) read
with no phase logic involved.
"""

from __future__ import annotations

import argparse
import sys
from datetime import datetime, timezone

import httpx

from . import config as config_module
from . import linear as linear_module
from . import gates, github, phases, reconcile, run, store, worktree

PHASE_FUNCS = {
    "spec": phases.spec,
    "build": phases.build,
    "review": phases.review,
    "ship": phases.ship,
}

# Exceptions that represent an expected, actionable failure (bad config, a
# guard rejecting the request, a git/Linear/worker-level problem) rather than
# a bug in cairn itself -- caught in main() and reported as a clean one-line
# error instead of a traceback.
_EXPECTED_ERRORS = (
    store.StoreError,
    config_module.ConfigError,
    linear_module.LinearError,
    linear_module.OverrideError,
    worktree.WorktreeError,
    github.GitHubError,
    gates.GateError,
    run.RunError,
    phases.PhaseError,
    # See reconcile.py's _KNOWN_ERRORS: LinearClient raises this directly
    # (not wrapped as LinearError) for a transport-level failure or a non-2xx
    # HTTP status -- see linear.py's _execute().
    httpx.HTTPError,
)


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="cairn", description="Spec-driven development orchestrator")
    subparsers = parser.add_subparsers(dest="command", required=True)

    for name, phase_func in PHASE_FUNCS.items():
        sub = subparsers.add_parser(name, help=f"run the {name} phase for an issue")
        sub.add_argument("issue_id", help="Linear issue identifier, e.g. ENG-142")
        sub.set_defaults(func=_make_phase_command(phase_func))

    reconcile_parser = subparsers.add_parser(
        "reconcile", help="poll Linear and advance every issue whose guard passes"
    )
    reconcile_parser.add_argument("--once", action="store_true", help="run a single pass and exit")
    reconcile_parser.add_argument(
        "--interval", type=int, default=60, help="seconds between passes (default: 60)"
    )
    reconcile_parser.set_defaults(func=cmd_reconcile)

    status_parser = subparsers.add_parser("status", help="show run history for an issue, or --all for a dashboard")
    status_parser.add_argument("issue_id", nargs="?", help="Linear issue identifier, e.g. ENG-142")
    status_parser.add_argument("--all", action="store_true", help="show every issue cairn has ever touched")
    status_parser.set_defaults(func=cmd_status)

    metrics_parser = subparsers.add_parser(
        "metrics", help="the three numbers that say whether the pipeline is working"
    )
    metrics_parser.set_defaults(func=cmd_metrics)

    return parser


def _make_phase_command(phase_func):
    def _run(args: argparse.Namespace) -> None:
        cfg = config_module.load()
        with store.Store(store.DEFAULT_DB_PATH) as db, linear_module.LinearClient(cfg.linear_api_key) as client:
            ctx = phases.PhaseContext(store=db, config=cfg, linear_client=client)
            phase_func(ctx, args.issue_id)

    return _run


def cmd_reconcile(args: argparse.Namespace) -> None:
    cfg = config_module.load()
    with store.Store(store.DEFAULT_DB_PATH) as db, linear_module.LinearClient(cfg.linear_api_key) as client:
        reconciler = reconcile.Reconciler(db, cfg, client)
        if args.once:
            reconciler.run_once()
        else:
            reconciler.run_forever(args.interval)


def cmd_status(args: argparse.Namespace) -> None:
    if args.all:
        _print_status_all()
        return

    if not args.issue_id:
        print("error: 'cairn status' requires an issue_id, or use --all", file=sys.stderr)
        raise SystemExit(1)

    with store.Store(store.DEFAULT_DB_PATH) as db:
        runs = db.runs_for_issue(args.issue_id)

    if not runs:
        print(f"no runs recorded for {args.issue_id}")
        return

    headers = ("phase", "attempt", "state", "cost", "duration")
    rows = [
        (
            r.phase,
            str(r.attempt),
            r.state,
            _format_cost(r.cost_micros),
            _format_duration(r.started_at, r.ended_at),
        )
        for r in runs
    ]
    _print_table(headers, rows)


def _print_status_all() -> None:
    """The dashboard: one row per issue cairn has ever touched. 'state' is the
    issue's current Linear workflow state (a live fetch per issue); 'phase'/
    'attempts'/'last error' summarize its most recent run row, not every run
    it's ever had -- use `cairn status <issue-id>` for the full per-attempt
    history of one issue."""
    cfg = config_module.load()
    with store.Store(store.DEFAULT_DB_PATH) as db, linear_module.LinearClient(cfg.linear_api_key) as client:
        issue_ids = db.all_issue_ids()
        if not issue_ids:
            print("no runs recorded yet")
            return

        headers = ("issue", "state", "phase", "attempts", "spend", "last error")
        rows = []
        for issue_id in issue_ids:
            try:
                linear_state = client.get_issue(issue_id).state_name
            except linear_module.LinearError:
                linear_state = "?"

            latest = db.latest_run_for_issue(issue_id)
            phase = latest.phase if latest else "-"
            attempts = str(latest.attempt) if latest else "0"
            last_error = latest.error or "" if latest and latest.state == "failed" else ""
            spend = _format_cost(db.issue_cost_micros(issue_id))

            rows.append((issue_id, linear_state, phase, attempts, spend, last_error))

    _print_table(headers, rows)


def cmd_metrics(args: argparse.Namespace) -> None:
    """Pure store reads -- no Linear, no network, safe to run mid-pipeline.

    Deliberately three numbers and not a dashboard. Each one localises a
    different failure to a different file, which is the only reason to measure
    anything here:

      - first-pass review rate diagnoses the *spec* prompt. Under ~40% means
        specs are too vague to build from, and no amount of coder tuning fixes
        that.
      - cost per shipped ticket diagnoses *ticket size* -- the largest single
        predictor of both spend and failure.
      - build attempts per shipped ticket diagnoses the *rework loop*: if it
        is climbing, findings are not landing usefully on the builder.
      - prefix cache hit rate diagnoses *prompt ordering*. It is the largest
        lever on input spend and it fails silently: a prefix that is not
        actually stable keeps paying the cache-write premium and never earns a
        read back, which looks identical to a big bill. Anything under ~20%
        after a week of real tickets is a prompt-ordering problem, not a model
        problem -- something volatile is sitting in front of something stable.

    "Shipped" means a PR was opened, not merged. cairn never merges, so that is
    the furthest point it can honestly observe.
    """
    del args
    with store.Store(store.DEFAULT_DB_PATH) as db:
        passed, reviewed = db.first_pass_review_outcomes()
        shipped = db.shipped_issue_ids()
        by_phase = db.cost_micros_by_phase()
        build_attempts = db.attempts_by_issue("build")
        total_micros = sum(by_phase.values())
        shipped_micros = sum(db.issue_cost_micros(issue_id) for issue_id in shipped)
        cache_tokens = db.cache_token_totals()

    if not by_phase:
        print("no runs recorded yet -- nothing to measure")
        return

    print(f"first-pass review rate   {_ratio(passed, reviewed)}   ({passed}/{reviewed} issues)")
    if shipped:
        print(f"cost per shipped ticket  {_format_cost(shipped_micros // len(shipped))}   "
              f"({len(shipped)} shipped, {_format_cost(shipped_micros)} total)")
        attempts = [build_attempts.get(issue_id, 0) for issue_id in shipped]
        print(f"build attempts / ticket  {sum(attempts) / len(attempts):.2f}")
    else:
        print("cost per shipped ticket  n/a   (nothing shipped yet)")
        print("build attempts / ticket  n/a")

    cache_reads, uncached = cache_tokens
    print(f"prefix cache hit rate    {_ratio(cache_reads, cache_reads + uncached)}   "
          f"({cache_reads:,} cached / {cache_reads + uncached:,} input tokens)")

    print(f"\ntotal spend              {_format_cost(total_micros)}")
    for phase, micros in sorted(by_phase.items(), key=lambda kv: -kv[1]):
        share = f"{micros / total_micros * 100:.0f}%" if total_micros else "-"
        print(f"  {phase:<8} {_format_cost(micros):>12}  {share:>4}")


def _ratio(numerator: int, denominator: int) -> str:
    return "n/a" if denominator == 0 else f"{numerator / denominator * 100:.0f}%"


def _format_cost(cost_micros: int) -> str:
    return f"${cost_micros / 1_000_000:.4f}"


def _format_duration(started_at: str, ended_at: str | None) -> str:
    if ended_at is None:
        return "running"
    start = datetime.strptime(started_at, "%Y-%m-%dT%H:%M:%SZ").replace(tzinfo=timezone.utc)
    end = datetime.strptime(ended_at, "%Y-%m-%dT%H:%M:%SZ").replace(tzinfo=timezone.utc)
    total_seconds = int((end - start).total_seconds())
    hours, remainder = divmod(total_seconds, 3600)
    minutes, seconds = divmod(remainder, 60)
    if hours:
        return f"{hours}h{minutes}m{seconds}s"
    if minutes:
        return f"{minutes}m{seconds}s"
    return f"{seconds}s"


def _print_table(headers: tuple[str, ...], rows: list[tuple[str, ...]]) -> None:
    widths = [len(h) for h in headers]
    for row in rows:
        for i, cell in enumerate(row):
            widths[i] = max(widths[i], len(cell))

    def fmt_row(cells) -> str:
        return "  ".join(cell.ljust(widths[i]) for i, cell in enumerate(cells))

    print(fmt_row(headers))
    print(fmt_row("-" * w for w in widths))
    for row in rows:
        print(fmt_row(row))


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    try:
        args.func(args)
    except _EXPECTED_ERRORS as e:
        print(f"error: {e}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
