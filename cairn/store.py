"""sqlite state layer: the single source of truth for run state.

Linear reflects what's in here; nothing is ever inferred back from Linear. Every
write goes through an explicit transaction so that concurrent callers (a webhook
handler and a reconciler tick, say) cannot both claim the same (issue, phase).
"""

from __future__ import annotations

import sqlite3
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path

DEFAULT_DB_PATH = Path.home() / ".config" / "cairn" / "cairn.db"

PHASES = {"spec", "build", "review", "ship", "roadmap"}
STATES = {"claimed", "running", "ok", "failed", "aborted"}
ACTIVE_STATES = ("claimed", "running")

_SCHEMA = """
CREATE TABLE IF NOT EXISTS runs (
    id            INTEGER PRIMARY KEY,
    issue_id      TEXT NOT NULL,
    phase         TEXT NOT NULL,
    attempt       INTEGER NOT NULL,
    model         TEXT,
    worker        TEXT,
    state         TEXT NOT NULL,
    cost_micros   INTEGER NOT NULL DEFAULT 0,
    session_id    TEXT,
    exit_code     INTEGER,
    error         TEXT,
    started_at    TEXT NOT NULL,
    ended_at      TEXT,
    UNIQUE(issue_id, phase, attempt)
);

CREATE INDEX IF NOT EXISTS idx_runs_issue_phase ON runs(issue_id, phase);
CREATE INDEX IF NOT EXISTS idx_runs_state ON runs(state);
CREATE INDEX IF NOT EXISTS idx_runs_started_at ON runs(started_at);
"""


class StoreError(Exception):
    """Raised on invalid run-state transitions or bad inputs."""


@dataclass(frozen=True)
class Run:
    id: int
    issue_id: str
    phase: str
    attempt: int
    model: str | None
    worker: str | None
    state: str
    cost_micros: int
    session_id: str | None
    exit_code: int | None
    error: str | None
    started_at: str
    ended_at: str | None
    diff_hash: str | None = None
    # Review findings, as the JSON array the reviewer emitted. Recorded only
    # on a 'fail' verdict -- see phases.review(). This is what phases.build()
    # reads to tell the next build *why* its last attempt was rejected.
    findings: str | None = None
    # github.feedback_hash() of the unresolved PR feedback a build acted on,
    # so reconcile.py can tell new human feedback from feedback already worked.
    pr_feedback_hash: str | None = None
    # 'pass' | 'fail' on review rows, NULL everywhere else. The only durable
    # record of a review's outcome -- without it, first-pass review rate (the
    # number that says whether the spec phase is working at all) is not
    # computable from anything cairn stores.
    verdict: str | None = None
    # The worker's own closing summary. Written on build rows and handed to the
    # reviewer as context -- the reviewer audits the diff, but knowing what the
    # builder believed it did is what makes a silent deviation visible.
    summary: str | None = None
    # Prefix-cache accounting. Their ratio is the cache hit rate, which is the
    # largest single lever on input spend and silently zero when a prompt's
    # "stable" prefix is not actually stable.
    cache_read_tokens: int = 0
    uncached_input_tokens: int = 0

    @classmethod
    def _from_row(cls, row: sqlite3.Row) -> "Run":
        return cls(**{key: row[key] for key in row.keys()})


def _utc_now() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _require_phase(phase: str) -> None:
    if phase not in PHASES:
        raise StoreError(f"unrecognised phase {phase!r}; expected one of {sorted(PHASES)}")


class Store:
    def __init__(self, path: str | Path = DEFAULT_DB_PATH):
        self.path = Path(path)
        self.path.parent.mkdir(parents=True, exist_ok=True)
        # isolation_level=None: autocommit off, we drive transactions explicitly
        # with BEGIN IMMEDIATE so claim() gets a real write lock instead of
        # sqlite3's deferred-begin racing another process.
        self._conn = sqlite3.connect(str(self.path), isolation_level=None, check_same_thread=False)
        self._conn.row_factory = sqlite3.Row
        # A concurrent process can hold the write lock (WAL pragma, a claim's
        # BEGIN IMMEDIATE, migration on first run); without a busy timeout
        # sqlite raises "database is locked" immediately instead of waiting.
        self._conn.execute("PRAGMA busy_timeout = 5000")
        self._conn.execute("PRAGMA journal_mode=WAL")
        self._conn.execute("PRAGMA foreign_keys=ON")
        self._migrate()

    def _migrate(self) -> None:
        self._conn.executescript(_SCHEMA)
        # Added after the initial schema -- ALTER TABLE rather than a CREATE
        # TABLE change, so existing databases pick them up too.
        self._add_column_if_missing("runs", "diff_hash", "TEXT")
        self._add_column_if_missing("runs", "findings", "TEXT")
        self._add_column_if_missing("runs", "pr_feedback_hash", "TEXT")
        self._add_column_if_missing("runs", "verdict", "TEXT")
        self._add_column_if_missing("runs", "summary", "TEXT")
        self._add_column_if_missing("runs", "cache_read_tokens", "INTEGER NOT NULL DEFAULT 0")
        self._add_column_if_missing("runs", "uncached_input_tokens", "INTEGER NOT NULL DEFAULT 0")

    def _add_column_if_missing(self, table: str, column: str, coltype: str) -> None:
        existing = {row[1] for row in self._conn.execute(f"PRAGMA table_info({table})")}
        if column not in existing:
            self._conn.execute(f"ALTER TABLE {table} ADD COLUMN {column} {coltype}")

    def close(self) -> None:
        self._conn.close()

    def __enter__(self) -> "Store":
        return self

    def __exit__(self, *exc_info) -> None:
        self.close()

    # -- lifecycle -----------------------------------------------------

    def claim(self, issue_id: str, phase: str) -> Run | None:
        """Atomically claim the next attempt for (issue_id, phase).

        Returns None if a row for this issue+phase is already claimed or running —
        that's the lock that stops a duplicate webhook from starting a second
        worker in the same worktree.
        """
        _require_phase(phase)
        conn = self._conn
        conn.execute("BEGIN IMMEDIATE")
        try:
            existing = conn.execute(
                """
                SELECT 1 FROM runs
                WHERE issue_id = ? AND phase = ? AND state IN ('claimed', 'running')
                LIMIT 1
                """,
                (issue_id, phase),
            ).fetchone()
            if existing is not None:
                conn.execute("ROLLBACK")
                return None

            next_attempt = conn.execute(
                "SELECT COALESCE(MAX(attempt), 0) + 1 FROM runs WHERE issue_id = ? AND phase = ?",
                (issue_id, phase),
            ).fetchone()[0]

            started_at = _utc_now()
            cursor = conn.execute(
                """
                INSERT INTO runs (issue_id, phase, attempt, state, cost_micros, started_at)
                VALUES (?, ?, ?, 'claimed', 0, ?)
                """,
                (issue_id, phase, next_attempt, started_at),
            )
            run_id = cursor.lastrowid
            conn.execute("COMMIT")
        except BaseException:
            conn.execute("ROLLBACK")
            raise

        return self._get(run_id)

    def start(self, run_id: int) -> None:
        self._transition(run_id, from_states={"claimed"}, to_state="running")

    def finish(self, run_id: int, cost_micros: int, session_id: str | None, exit_code: int) -> None:
        self._transition(
            run_id,
            from_states={"claimed", "running"},
            to_state="ok",
            extra={
                "cost_micros": cost_micros,
                "session_id": session_id,
                "exit_code": exit_code,
                "ended_at": _utc_now(),
            },
        )

    def fail(self, run_id: int, error: str, exit_code: int | None, cost_micros: int = 0) -> None:
        # cost_micros matters here: a run can fail *after* the worker already
        # spent money (e.g. it billed real tokens but returned unparseable
        # JSON, or reported is_error=true after a partial turn). Dropping that
        # spend on the floor would make the budget guard blind to exactly the
        # runs most likely to be retried. Defaults to 0 only for failures where
        # no cost is knowable at all (e.g. the process never produced output).
        self._transition(
            run_id,
            from_states={"claimed", "running"},
            to_state="failed",
            extra={
                "cost_micros": cost_micros,
                "error": error,
                "exit_code": exit_code,
                "ended_at": _utc_now(),
            },
        )

    def abort(self, run_id: int, reason: str) -> None:
        self._transition(
            run_id,
            from_states={"claimed", "running"},
            to_state="aborted",
            extra={"error": reason, "ended_at": _utc_now()},
        )

    def _transition(self, run_id: int, from_states: set[str], to_state: str, extra: dict | None = None) -> None:
        extra = extra or {}
        conn = self._conn
        conn.execute("BEGIN IMMEDIATE")
        try:
            row = conn.execute("SELECT state FROM runs WHERE id = ?", (run_id,)).fetchone()
            if row is None:
                raise StoreError(f"no run with id {run_id}")
            if row["state"] not in from_states:
                raise StoreError(
                    f"run {run_id} is in state {row['state']!r}, expected one of {sorted(from_states)}"
                )

            columns = ["state"] + list(extra.keys())
            values = [to_state] + list(extra.values())
            set_clause = ", ".join(f"{col} = ?" for col in columns)
            conn.execute(f"UPDATE runs SET {set_clause} WHERE id = ?", (*values, run_id))
            conn.execute("COMMIT")
        except BaseException:
            conn.execute("ROLLBACK")
            raise

    # -- reads -----------------------------------------------------------

    def _get(self, run_id: int) -> Run:
        row = self._conn.execute("SELECT * FROM runs WHERE id = ?", (run_id,)).fetchone()
        if row is None:
            raise StoreError(f"no run with id {run_id}")
        return Run._from_row(row)

    def runs_for_issue(self, issue_id: str) -> list[Run]:
        rows = self._conn.execute(
            "SELECT * FROM runs WHERE issue_id = ? ORDER BY phase, attempt", (issue_id,)
        ).fetchall()
        return [Run._from_row(row) for row in rows]

    def attempts(self, issue_id: str, phase: str) -> int:
        _require_phase(phase)
        row = self._conn.execute(
            "SELECT COALESCE(MAX(attempt), 0) FROM runs WHERE issue_id = ? AND phase = ?",
            (issue_id, phase),
        ).fetchone()
        return row[0]

    def issue_cost_micros(self, issue_id: str) -> int:
        row = self._conn.execute(
            "SELECT COALESCE(SUM(cost_micros), 0) FROM runs WHERE issue_id = ?", (issue_id,)
        ).fetchone()
        return row[0]

    def month_cost_micros(self) -> int:
        now = datetime.now(timezone.utc)
        start_of_month = now.strftime("%Y-%m-01T00:00:00Z")
        if now.month == 12:
            next_month = now.replace(year=now.year + 1, month=1, day=1)
        else:
            next_month = now.replace(month=now.month + 1, day=1)
        start_of_next_month = next_month.strftime("%Y-%m-%dT00:00:00Z")

        row = self._conn.execute(
            "SELECT COALESCE(SUM(cost_micros), 0) FROM runs WHERE started_at >= ? AND started_at < ?",
            (start_of_month, start_of_next_month),
        ).fetchone()
        return row[0]

    def active_issues(self) -> list[str]:
        rows = self._conn.execute(
            "SELECT DISTINCT issue_id FROM runs WHERE state IN ('claimed', 'running') ORDER BY issue_id"
        ).fetchall()
        return [row[0] for row in rows]

    def running_older_than(self, cutoff_iso: str) -> list[Run]:
        """Rows still 'running' with started_at before cutoff_iso -- used by
        recover.sweep() to find runs whose worker process died without ever
        reaching run.py's own finally-based finish/fail."""
        rows = self._conn.execute(
            "SELECT * FROM runs WHERE state = 'running' AND started_at < ? ORDER BY started_at",
            (cutoff_iso,),
        ).fetchall()
        return [Run._from_row(row) for row in rows]

    def set_diff_hash(self, run_id: int, diff_hash: str) -> None:
        """Metadata update, not a state transition -- callable on a run row
        that's already terminal (unlike finish()/fail()). Used by
        phases.review() to record which diff a review verdict covers, so
        reconcile.py's review guard can tell whether the code changed since."""
        self._conn.execute("UPDATE runs SET diff_hash = ? WHERE id = ?", (diff_hash, run_id))

    def set_findings(self, run_id: int, findings_json: str) -> None:
        """Metadata update (same contract as set_diff_hash): record the review
        findings this run produced, so the *next* build can be told why its
        last attempt was rejected instead of re-deriving it from the diff."""
        self._conn.execute("UPDATE runs SET findings = ? WHERE id = ?", (findings_json, run_id))

    def set_tokens(self, run_id: int, cache_read_tokens: int, uncached_input_tokens: int) -> None:
        """Metadata update (same contract as set_diff_hash): the run's input
        token split, for the cache hit rate in `cairn metrics`."""
        self._conn.execute(
            "UPDATE runs SET cache_read_tokens = ?, uncached_input_tokens = ? WHERE id = ?",
            (cache_read_tokens, uncached_input_tokens, run_id),
        )

    def cache_token_totals(self) -> tuple[int, int]:
        """(cache reads, uncached input) across every run."""
        row = self._conn.execute(
            "SELECT COALESCE(SUM(cache_read_tokens), 0), COALESCE(SUM(uncached_input_tokens), 0) FROM runs"
        ).fetchone()
        return row[0], row[1]

    def set_summary(self, run_id: int, summary: str) -> None:
        """Metadata update (same contract as set_diff_hash): the worker's own
        closing summary, kept so a later phase can be shown it."""
        self._conn.execute("UPDATE runs SET summary = ? WHERE id = ?", (summary, run_id))

    def set_verdict(self, run_id: int, verdict: str) -> None:
        """Metadata update (same contract as set_diff_hash): record whether a
        review passed or failed, for `cairn metrics`. Written for both outcomes,
        unlike findings, which only a rejection produces."""
        self._conn.execute("UPDATE runs SET verdict = ? WHERE id = ?", (verdict, run_id))

    def set_pr_feedback_hash(self, run_id: int, feedback_hash: str) -> None:
        """Metadata update (same contract as set_diff_hash): record which
        unresolved PR feedback this build acted on, so reconcile.py's build
        guard can tell a fresh human comment from one already worked."""
        self._conn.execute("UPDATE runs SET pr_feedback_hash = ? WHERE id = ?", (feedback_hash, run_id))

    def latest_run(self, issue_id: str, phase: str) -> Run | None:
        """Most recent attempt (by attempt number) for (issue_id, phase), or
        None if that phase has never been attempted."""
        row = self._conn.execute(
            "SELECT * FROM runs WHERE issue_id = ? AND phase = ? ORDER BY attempt DESC LIMIT 1",
            (issue_id, phase),
        ).fetchone()
        return Run._from_row(row) if row is not None else None

    def latest_run_for_issue(self, issue_id: str) -> Run | None:
        """Most recent run for this issue across all phases (by insertion
        order), for the `cairn status --all` dashboard."""
        row = self._conn.execute(
            "SELECT * FROM runs WHERE issue_id = ? ORDER BY id DESC LIMIT 1", (issue_id,)
        ).fetchone()
        return Run._from_row(row) if row is not None else None

    # -- metrics ---------------------------------------------------------
    #
    # Three numbers decide whether this pipeline is working, and none of them
    # is visible without being asked for. See `cairn metrics` in cli.py.

    def first_pass_review_outcomes(self) -> tuple[int, int]:
        """(issues whose *first* review passed, issues that had a first review).

        Attempt 1 specifically: the question is whether a spec was good enough
        to be built correctly the first time, which a later passing attempt
        does not answer.
        """
        row = self._conn.execute(
            """
            SELECT COALESCE(SUM(verdict = 'pass'), 0), COUNT(*)
            FROM runs
            WHERE phase = 'review' AND attempt = 1 AND verdict IS NOT NULL
            """
        ).fetchone()
        return row[0], row[1]

    def shipped_issue_ids(self) -> list[str]:
        """Issues that reached an opened PR. cairn never merges, so this is the
        furthest point it can observe -- 'shipped', not 'merged'."""
        rows = self._conn.execute(
            "SELECT DISTINCT issue_id FROM runs WHERE phase = 'ship' AND state = 'ok' ORDER BY issue_id"
        ).fetchall()
        return [row[0] for row in rows]

    def cost_micros_by_phase(self) -> dict[str, int]:
        rows = self._conn.execute(
            "SELECT phase, COALESCE(SUM(cost_micros), 0) FROM runs GROUP BY phase ORDER BY phase"
        ).fetchall()
        return {row[0]: row[1] for row in rows}

    def attempts_by_issue(self, phase: str) -> dict[str, int]:
        _require_phase(phase)
        rows = self._conn.execute(
            "SELECT issue_id, MAX(attempt) FROM runs WHERE phase = ? GROUP BY issue_id", (phase,)
        ).fetchall()
        return {row[0]: row[1] for row in rows}

    def all_issue_ids(self) -> list[str]:
        rows = self._conn.execute("SELECT DISTINCT issue_id FROM runs ORDER BY issue_id").fetchall()
        return [row[0] for row in rows]
