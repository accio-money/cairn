"""cairn: a personal orchestrator that drives Linear issues through spec -> build -> review -> ship.

This package holds no agent loop. It shells out to `claude -p` and `codex exec` and
tracks the resulting runs in sqlite; Linear is a display surface, not a source of truth.
"""

__version__ = "0.1.0"
