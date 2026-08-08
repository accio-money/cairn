"""Tests for the three numbers `cairn metrics` reports, and the store queries
behind them. Store is real sqlite; DEFAULT_DB_PATH is monkeypatched so the
command never reads the operator's real database.
"""

from __future__ import annotations

import pytest

from cairn import cli
from cairn import store as store_module
from cairn.store import Store


def _run(store: Store, issue_id: str, phase: str, *, cost_micros=0, ok=True, verdict=None):
    row = store.claim(issue_id, phase)
    store.start(row.id)
    if ok:
        store.finish(row.id, cost_micros=cost_micros, session_id=None, exit_code=0)
    else:
        store.fail(row.id, error="boom", exit_code=1, cost_micros=cost_micros)
    if verdict is not None:
        store.set_verdict(row.id, verdict)
    return row


# -- first-pass review rate ----------------------------------------------------


def test_first_pass_rate_counts_only_attempt_one(tmp_path):
    """A ticket that passed on its third try did not pass first-pass. The
    question is whether the spec was good enough to build from correctly."""
    with Store(tmp_path / "cairn.db") as store:
        _run(store, "ENG-1", "review", ok=True, verdict="pass")

        _run(store, "ENG-2", "review", ok=False, verdict="fail")  # attempt 1
        _run(store, "ENG-2", "review", ok=True, verdict="pass")  # attempt 2

        assert store.first_pass_review_outcomes() == (1, 2)


def test_reviews_without_a_verdict_are_not_counted_either_way(tmp_path):
    """An infra failure produced no verdict, so it is not evidence about the
    spec in either direction."""
    with Store(tmp_path / "cairn.db") as store:
        _run(store, "ENG-1", "review", ok=False)  # crashed, no verdict
        assert store.first_pass_review_outcomes() == (0, 0)


def test_a_gate_rejection_counts_as_a_first_pass_failure(tmp_path):
    """It is recorded as a failed review with verdict 'fail' precisely so it
    lands here -- the work was rejected on its first review either way."""
    with Store(tmp_path / "cairn.db") as store:
        _run(store, "ENG-1", "review", ok=False, cost_micros=0, verdict="fail")
        assert store.first_pass_review_outcomes() == (0, 1)


# -- shipped / cost ------------------------------------------------------------


def test_shipped_means_an_ok_ship_run(tmp_path):
    with Store(tmp_path / "cairn.db") as store:
        _run(store, "ENG-1", "ship", ok=True)
        _run(store, "ENG-2", "ship", ok=False)
        _run(store, "ENG-3", "build", ok=True)
        assert store.shipped_issue_ids() == ["ENG-1"]


def test_cost_by_phase_sums_every_attempt(tmp_path):
    with Store(tmp_path / "cairn.db") as store:
        _run(store, "ENG-1", "build", cost_micros=1_000_000)
        _run(store, "ENG-1", "build", cost_micros=500_000)
        _run(store, "ENG-1", "review", cost_micros=250_000)
        assert store.cost_micros_by_phase() == {"build": 1_500_000, "review": 250_000}


def test_attempts_by_issue_reports_the_highest_attempt(tmp_path):
    with Store(tmp_path / "cairn.db") as store:
        _run(store, "ENG-1", "build")
        _run(store, "ENG-1", "build")
        assert store.attempts_by_issue("build") == {"ENG-1": 2}


# -- the command ---------------------------------------------------------------


@pytest.fixture
def metrics_output(tmp_path, monkeypatch, capsys):
    def _render(populate):
        db_path = tmp_path / "cairn.db"
        with Store(db_path) as store:
            populate(store)
        monkeypatch.setattr(store_module, "DEFAULT_DB_PATH", db_path)
        cli.main(["metrics"])
        return capsys.readouterr().out

    return _render


def test_metrics_on_an_empty_database_says_so(metrics_output):
    out = metrics_output(lambda store: None)
    assert "nothing to measure" in out


def test_metrics_reports_all_three_numbers(metrics_output):
    def populate(store):
        _run(store, "ENG-1", "spec", cost_micros=100_000)
        _run(store, "ENG-1", "build", cost_micros=2_000_000)
        _run(store, "ENG-1", "review", cost_micros=400_000, verdict="pass")
        _run(store, "ENG-1", "ship")

    out = metrics_output(populate)

    assert "first-pass review rate   100%" in out
    assert "$2.5000" in out  # one shipped ticket, $2.50 all-in
    assert "build attempts / ticket  1.00" in out
    assert "build" in out and "80%" in out  # phase split: build dominates


def test_cache_token_totals_sum_across_runs(tmp_path):
    with Store(tmp_path / "cairn.db") as store:
        a = _run(store, "ENG-1", "build")
        b = _run(store, "ENG-1", "review")
        store.set_tokens(a.id, cache_read_tokens=9_000, uncached_input_tokens=1_000)
        store.set_tokens(b.id, cache_read_tokens=1_000, uncached_input_tokens=1_000)
        assert store.cache_token_totals() == (10_000, 2_000)


def test_metrics_reports_cache_hit_rate(metrics_output):
    """The number that says whether the prompts' stable prefixes are actually
    stable -- silently zero otherwise, and indistinguishable from a big bill."""

    def populate(store):
        row = _run(store, "ENG-1", "build", cost_micros=1_000_000)
        store.set_tokens(row.id, cache_read_tokens=8_000, uncached_input_tokens=2_000)

    out = metrics_output(populate)
    assert "prefix cache hit rate    80%" in out


def test_metrics_handles_nothing_shipped_yet(metrics_output):
    def populate(store):
        _run(store, "ENG-1", "build", cost_micros=1_000_000)

    out = metrics_output(populate)
    assert "cost per shipped ticket  n/a" in out
