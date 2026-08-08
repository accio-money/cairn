"""Tests for cairn.recover. Real sqlite Store, no mocks needed."""

from __future__ import annotations

from datetime import datetime, timedelta, timezone

from cairn import recover
from cairn.store import Store


def _iso(dt) -> str:
    return dt.strftime("%Y-%m-%dT%H:%M:%SZ")


def _backdate(store: Store, run_id: int, when: datetime) -> None:
    store._conn.execute("UPDATE runs SET started_at = ? WHERE id = ?", (_iso(when), run_id))


def test_sweep_marks_stale_running_rows_failed(tmp_path):
    db = tmp_path / "cairn.db"
    with Store(db) as store:
        run = store.claim("ENG-1", "build")
        store.start(run.id)
        _backdate(store, run.id, datetime.now(timezone.utc) - timedelta(hours=2))

        swept = recover.sweep(store, phase_timeout_s=3600)

        assert swept == [run.id]
        row = store.runs_for_issue("ENG-1")[0]
        assert row.state == "failed"
        assert "swept" in row.error
        assert store.active_issues() == []  # the lock on (ENG-1, build) is freed


def test_sweep_leaves_recent_running_rows_alone(tmp_path):
    db = tmp_path / "cairn.db"
    with Store(db) as store:
        run = store.claim("ENG-2", "build")
        store.start(run.id)

        swept = recover.sweep(store, phase_timeout_s=3600)

        assert swept == []
        assert store.runs_for_issue("ENG-2")[0].state == "running"


def test_sweep_ignores_claimed_ok_and_failed_rows(tmp_path):
    db = tmp_path / "cairn.db"
    with Store(db) as store:
        stuck_old = datetime.now(timezone.utc) - timedelta(hours=5)

        claimed = store.claim("ENG-3", "spec")  # never started -- stays 'claimed'
        _backdate(store, claimed.id, stuck_old)

        ok_run = store.claim("ENG-3", "build")
        store.start(ok_run.id)
        store.finish(ok_run.id, cost_micros=100, session_id="s1", exit_code=0)
        _backdate(store, ok_run.id, stuck_old)

        already_failed = store.claim("ENG-3", "review")
        store.start(already_failed.id)
        store.fail(already_failed.id, error="boom", exit_code=1)
        _backdate(store, already_failed.id, stuck_old)

        swept = recover.sweep(store, phase_timeout_s=60)

        assert swept == []
        states = {r.phase: r.state for r in store.runs_for_issue("ENG-3")}
        assert states == {"spec": "claimed", "build": "ok", "review": "failed"}
