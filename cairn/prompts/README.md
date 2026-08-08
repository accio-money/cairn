# Prompt templates

Everything in this directory *except this file* is a prompt payload sent
verbatim to a model. This file is documentation and is never loaded.

That separation is the point. `phases._render()` reads a template and runs it
through `string.Template.substitute()`, which replaces `$variables` and passes
**everything else through untouched** — including HTML comments. Documentation
kept inside a template is therefore billed as input tokens on every single
invocation, and read by the model as context it was never meant to act on.
Notes about a prompt go here. The prompt file holds only what the model should
read.

## Authoring rules

**`$` is special.** `substitute()` raises on an unknown `$name` and on a bare
`$`. Any literal dollar sign in prompt text must be written `$$`. A shell
snippet or a regex in a prompt is the usual way this bites.

**Order the payload stable-prefix first.** Caching matches on a *prefix*, not a
substring, so anything that changes per invocation must come last or it
invalidates everything after it. Within each template:

    role + agents_md  ->  the spec  ->  all instructions  ->  the task
    (stable forever)      (per issue)     (stable forever)      (per attempt)

The templates are ordered this way deliberately: `spec.md` ends with the issue,
and `build.md` ends with the branch/attempt/rework block. That satisfies both
constraints at once — instructions stay in the cacheable prefix, and the
volatile task material lands last, where models follow it best.

Get this backwards and you pay the cache-write premium repeatedly with no reads
to amortise it, which looks identical to a large bill. `cairn metrics` reports the
prefix cache hit rate for exactly this reason; under ~20% after a week of real
tickets means something volatile has moved in front of something stable.

**Every output contract below is enforced in code.** A template that stops
producing the required shape fails the phase; it does not degrade quietly.

---

## `spec.md`

Run by the `spec` worker, read-only (`Read`/`Glob`/`Grep`), in the issue's
worktree. Its output is written to `SPEC.md` and committed.

| Variable | Contents |
|---|---|
| `issue_identifier` | e.g. `ENG-142` |
| `issue_title` | Linear issue title |
| `issue_description` | Linear issue description (markdown, may be empty) |
| `issue_url` | Linear issue URL |
| `comments` | Issue comments, pre-formatted, most recent first |
| `repo_tree` | Repo file tree summary (capped at 300 entries) |
| `agents_md` | `AGENTS.md` at repo root, or `""` |
| `conventions_md` | `CONVENTIONS.md` at repo root, or `""` |

**Output contract** — `phases._validate_spec()` rejects the run and commits
nothing unless the output has all of:

- `## Problem` — becomes the PR body verbatim at ship time
  (`phases._extract_summary_section()`).
- `## Context Pack` — the excerpts, analogous feature, and gotchas the spec
  agent learned while exploring. Checked rather than trusted, because its
  absence is invisible downstream: a build with no excerpts to read does not
  fail, it just quietly re-explores the repository and bills for it.
- `## Technical Contract` — must contain a markdown table whose **first column
  is a repo-relative file path**. `gates.contract_files()` parses it, and the
  scope gate rejects any build that touches a file not listed here. A header
  row (`File`, `Path`, …) and the `|---|` separator are skipped; backticks
  around paths are stripped.

  This table must list **test files too**. The gate compares it against the
  whole diff, so a test file named only in the Test Plan reads as an
  out-of-scope change and fails the ticket. `SPEC.md` and `BLOCKED.md` are
  always in scope and never need listing.

```
## Technical Contract

| File | Change |
|---|---|
| `cairn/gates.py` | new module |
```

**Why the Context Pack is worth its tokens.** The spec phase is the only one
that explores the repository from cold. Without the pack, the build phase does
that exploration again — and an agent's search is not billed once, it is billed
against every subsequent turn in the session, because each turn re-sends the
whole accumulated context. Paying a spec agent a few thousand output tokens to
write excerpts down is the cheapest transaction in the pipeline.

The prompt already has authority to refuse: Step 2 sends the issue back with
Open Questions rather than guessing.

Still unenforced: nothing caps ticket size at spec time. A `SPLIT` verdict —
refusing to specify a change spanning a dozen files, and proposing a breakdown
instead — remains the highest-leverage addition here, because ticket size is
the largest single predictor of both cost and failure. The diff-size gate
catches oversized work only after the build has been paid for.

## `build.md`

Run by the `build` worker with write access, in the issue's worktree. Must
produce commits; a build that commits nothing fails the phase.

| Variable | Contents |
|---|---|
| `spec` | Full `SPEC.md` |
| `agents_md` | `AGENTS.md` at repo root, or `""` |
| `repo_tree` | Repo file tree summary |
| `branch` | The issue's branch name |
| `attempt` / `max_attempts` | Which build attempt this is, and the cap |
| `mode` | `"new"` or `"rework"` |
| `rework_block` | The whole "why you are running again" section, pre-composed |

`rework_block` is assembled in `phases._rework_block()` rather than branched on
in the template, because `str.Template` has no conditionals. On a fresh attempt
it is a single line saying so. On a rework it carries, in order: the previous
review's findings, the unresolved human feedback on the PR, and the diff so
far.

Those two feedback sources are kept distinct inside the block because their
authority differs — findings come from the machine reviewer (including the
deterministic gate, whose failures arrive through the same channel), and PR
feedback comes from a person. **The human wins where they conflict**, and the
block says so.

`mode` is passed separately as well, so a future revision can branch on it
without unpacking the block.

The prompt forbids re-exploring the repository and tells the builder to say so
in its closing summary when the Context Pack was genuinely insufficient. That
admission is the feedback loop on spec quality — it names the missing excerpt,
which is a fixable defect in `spec.md`, and it is invisible if the builder
quietly searches instead.

## `review.md`

Run by the `review` worker, read-only, in the issue's worktree. Runs **only
after** `cairn/gates.py` has already passed — compile, tests, lint, scope, and
diff size are settled facts by the time this prompt is invoked.

| Variable | Contents |
|---|---|
| `spec` | Full `SPEC.md` |
| `agents_md` | `AGENTS.md` at repo root, or `""` |
| `diff` | Diff vs the base branch's merge-base |
| `changed_files` | Changed file paths, one per line |
| `build_summary` | The build worker's own closing summary, or `(none recorded)` |
| `blocked_block` | Any `BLOCKED.md` left in the tree, or `None.` |

**Output contract** — the response must be strict JSON and nothing else:

```json
{"verdict": "pass", "findings": []}
```

`verdict` must be exactly `"pass"` or `"fail"`; `findings` must be a list.
Prose, a fenced code block around the JSON, malformed JSON, or any other
verdict value fails the run rather than being guessed at. **Additional keys are
allowed and ignored** — the current prompt also emits `summary`,
`acceptance_criteria`, and `out_of_scope_files`, none of which cairn reads today.

Findings may be strings or objects. `phases._format_finding()` renders both;
an object's `severity`, `file`, `line`, `problem`, `spec_clause`, and
`required_change` are used if present. On `"fail"` the findings are stored and
replayed verbatim to the next build, so each one must be actionable on its own,
without the reviewer's reasoning to go with it.

Note that the verdict cairn reads is the top-level `verdict` field. The current
prompt derives it from finding severity (`fail` if any `blocker`); that rule
lives entirely in the prompt, and cairn does not re-derive or check it.

Section B of the current prompt — what *not* to report — is doing the load
bearing work here. Anything the test suite, type checker, or linter would catch
has already been checked for free by `gates.py` before this prompt ran; a
reviewer spending a finding on it is spending Opus on a compiler's job.

The reviewer is deliberately a different model family from the builder. Same
family review has correlated blind spots — a model tends not to catch the
errors it would itself make.

## No `ship.md`

Shipping is mechanical: push the branch, `gh pr create` with `SPEC.md`'s
`## Problem` section as the body, or update the existing PR. No model is involved, so
there is no template. If drafting a PR description ever needs one, add
`ship.md` here and document it the same way — and note that `phases.ship()`
would then need a `run.invoke()` call, which it does not have today.

`phases.ship()` never merges. There is no code path anywhere in this project
that calls `gh pr merge` or anything like it, and there must never be.
