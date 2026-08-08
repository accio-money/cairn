"""Recovery sweep: find rows stuck in 'running' and mark them 'failed'.

run.py's invoke() guarantees finish()/fail() via a `finally`, but that only
covers crashes *inside* the Python process running invoke(). If the whole cairn
process is killed (OOM, `kill -9`, machine restart, power loss) between
store.start() and the finally, the row is left in 'running' forever -- which,
per store.claim()'s own lock, permanently blocks that (issue, phase) from ever
being claimed again. sweep() is the cleanup for that case: call it once before
the reconciler starts evaluating guards, so a crash on the *previous* run
doesn't wedge the issue on this one.

Only 'running' rows are swept, not 'claimed' ones -- matching the task's
literal scope. A crash between claim() and start() (i.e. a row stuck in
'claimed') isn't covered here; that's a narrower window (claim() and start()
are adjacent calls with no work in between) but it is a real gap worth noting
if it turns out to matter in practice.
"""

from __future__ import annotations

from datetime import datetime, timedelta, timezone

from .store import Store


def sweep(store: Store, phase_timeout_s: int) -> list[int]:
    """Fail every 'running' row whose started_at is older than phase_timeout_s
    seconds ago. Returns the ids of the runs marked failed."""
    cutoff = (datetime.now(timezone.utc) - timedelta(seconds=phase_timeout_s)).strftime("%Y-%m-%dT%H:%M:%SZ")

    stuck = store.running_older_than(cutoff)
    for run in stuck:
        store.fail(
            run.id,
            error=f"swept: still 'running' {phase_timeout_s}s after it started (worker process presumed dead)",
            exit_code=None,
            cost_micros=0,  # unknowable -- the process that would have reported it never finished
        )
    return [run.id for run in stuck]
