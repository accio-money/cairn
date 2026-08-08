# cairn — Spec-Driven Development orchestrator

## What this is
A personal CLI that drives Linear issues through spec → build → review → ship.
It does NOT contain an agent loop. It shells out to `claude -p` and `codex exec`,
which are the agent loops. This tool is orchestration, state, and guards only.

## Non-negotiable design rules
- **sqlite is the source of truth for run state.** Linear is a display surface.
  Never infer "is a coder already running" from Linear status.
- **The reconciler is level-triggered.** It polls Linear and evaluates guards over
  current state. Webhooks only wake it early; they are never the sole trigger.
- **Never self-trigger.** Any Linear event whose actor is our bot user is dropped.
  Phase transitions are enqueued by our own code, not by observing our own writes.
- **Every model invocation checks the budget before it runs**, not after — and
  every model invocation must be *recordable*. A worker whose spend cannot be
  measured is rejected in the preflight rather than run and booked at $0.
- **Deterministic checks run before model ones.** If a compiler, test runner,
  linter, or line count can answer the question, no model may be invoked to
  answer it. New checks belong in `gates.py`, not in a review prompt.
- **A human owns two gates and neither is optional**: approving the spec, and
  reviewing the PR. Nothing here ever merges, and no code path may call
  `gh pr merge` or its equivalent.
- **One task, one PR.** A branch with no PR means new work; a branch with one
  means rework of that PR's unresolved comments. Ship pushes to the existing PR
  rather than opening a second.
- **Rejections must reach the next builder.** Anything that rejects work —
  a review verdict or a gate — records its reasons where the next build reads
  them. Posting to Linear alone is not delivery; nothing reads Linear comments.
- **Fail loud.** Unrecognised config, unknown model string, missing spec file → exit
  non-zero with a clear message. Never silently default.

## Stack
Python 3.12. stdlib + `httpx` only. `argparse`, not click. `sqlite3`, not an ORM.
`pytest` for tests. No LangChain, no agent framework, no async unless a prompt says so.

## Conventions
- Every module gets a docstring stating its single responsibility.
- Every function that touches the network or a subprocess is injectable for tests
  (pass the client/runner in, don't import a global).
- Costs are stored as integer microdollars, never floats.
- Timestamps are UTC ISO-8601 strings.
- Anything under `prompts/` other than its README is sent verbatim to a model.
  `Template.substitute` passes comments through, so documentation kept in a
  template is billed on every call and read as context. Notes go in
  `prompts/README.md`; templates hold payload only.
- Prose that explains the system to a person goes in `README.md`. Rules that
  constrain how it is built go here. Rationale for a specific decision goes in
  the module docstring next to the code it justifies.