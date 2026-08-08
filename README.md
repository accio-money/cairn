# cairn

**Turn a Linear issue into a reviewed pull request, using the AI coding subscriptions you already pay for.**

You write the ticket. A spec agent reads your codebase and writes a technical
contract. You approve it. A coding agent implements exactly that contract. Tests,
linters, and scope checks run before any reviewer is invoked. A different AI
vendor reviews the diff. A pull request opens. You review and merge it yourself.

cairn is the bit in the middle. It keeps track of whose turn it is, makes sure
nothing runs twice, and stops when you've spent what you said you'd spend.

> **Status: first public release.** This works and is well covered by tests, but
> it has not been run at scale by anyone but its author. Expect rough edges,
> especially around Linear workflow-state names and your repo's check command.
> Start with one small ticket.

---

## What problem this actually solves

Coding agents are good now. Pointing one at a real backlog still goes wrong in
ways that have nothing to do with the model:

- **It re-reads your repository on every phase.** An agent that runs 40 tool
  calls pays for its entire accumulated context 40 times. Three phases each
  exploring from scratch costs roughly three times what it should.
- **It has no idea it already tried.** Restart the process, fire a duplicate
  webhook, or run the command twice, and two agents write to the same branch.
- **It reviews its own homework.** Same model, same blind spots. The errors it
  would make are the errors it does not catch.
- **It spends a model call to find a syntax error.** Your test suite already
  knew.
- **It fails silently.** Something stalls at 2am and nothing tells you.
- **It quietly grows scope.** The ticket said "add a field"; the diff refactors
  three modules, and every one of those lines needs your attention.

None of these are prompt problems. You can't fix any of them by writing a better
system prompt, because they're all about what happens between model calls.

## Why this exists when other tools do similar things

Most AI coding tools are agents. You give them a task, they run a loop. cairn has
no loop at all. It shells out to `claude -p` and `codex exec`, and those are the
loops. What it adds is the stuff that usually gets left out: state, guards, and a
budget.

Six things here are unusual, and I'd defend each one:

**1. SQLite is the source of truth, not the issue tracker.**
Most integrations infer "is an agent already working on this?" from the ticket's
status. That races: a status is a display value that anything can change, and it
tells you nothing about whether a process is currently running. cairn holds a real
lock in a local database. Linear is a display surface that reflects state; it is
never asked what state *is*.

**2. It polls, and that's on purpose.**
There is no webhook path. Every pass re-reads Linear and re-evaluates every
condition from current state. That sounds primitive until you want "start this
ticket once its blocker merges". Nothing fires an event on ENG-142 when ENG-139
completes. Re-checking from scratch makes that correct with zero event
plumbing, and it means a missed, duplicated, or out-of-order event cannot
corrupt anything.

**3. The reviewer is a different AI vendor from the builder.**
A model tends not to catch the mistakes it would make itself, so same-family
review has correlated blind spots. Crossing vendors is one of the highest-value
things you can do here, and almost nothing does it, because most tools are
built by one vendor and route everything through it. cairn is vendor-neutral by
construction: each phase gets its own CLI, model, and endpoint, so you pick the
cheapest model that's strong at each job and only require that build and review
disagree by construction.

**4. Deterministic checks run before any model does.**
Compiler, tests, linter, a diff-size limit, and "did this touch files the spec
never mentioned" all run first, for free. If any fail, the work bounces straight
back to the builder with the actual output attached and **no reviewer is
invoked**. Your expensive reviewer never spends a token on something `make test`
already knew.

**5. Every model call is checked for budget, and for whether it can be measured.**
Budgets are enforced before a process starts, not discovered afterwards. A worker
whose spending can't be measured gets refused at startup rather than run and
booked at $0. A budget guard that silently can't see your biggest expense is
worse than no guard at all.

**6. It measures whether it is working.**
`cairn metrics` reports four numbers, each pointing at one fixable thing. Most
tooling in this space reports nothing, so you cannot tell a good setup from an
expensive one.

Two hard rules on top of that: a human approves every spec, and a human merges
every PR. No code path in this project merges anything, and none ever will.

### When you should not use this

- You want an agent to work autonomously without review. cairn requires you at two
  points, by design.
- You don't use Linear. The tracker integration isn't pluggable yet.
- Your tickets are big and vague. cairn will surface that faster than it will fix
  it, useful, but not magic.
- You want a hosted product. This is a personal CLI that runs on your machine.

---

## How it works

```
       Todo
         │
         │ spec
         ▼
    Spec Review   ◀── YOU: read it, edit it, approve
         │
         ▼
  Ready to Develop ◀────────────────────────┐
         │                                  │
         │ build                            │
         ▼                                  │
       Review                               │
         │                                  │
         ├─ gates: tests, lint, scope       │
         │  fail ──────────────────────────▶┤
         │                                  │
         ├─ AI review (other vendor)        │
         │  fail ──────────────────────────▶┤
         │                                  │
         │ pass                             │
         ▼                                  │
   Ready to Merge                           │
         │                                  │
         │ ship                             │
         ▼                                  │
   In Review (PR)                           │
         │                                  │
         └─ YOU: review + comment ─────────▶┘
            (moves it back to Ready to Develop)
```

Each issue gets its own **git worktree**, a real checkout on its own branch, in
its own directory. Agents can't step on each other, and nothing touches your
main working copy.

### The four phases

| Phase | Who runs it | What it does |
|---|---|---|
| **spec** | Read-only AI | Reads the repo, writes `SPEC.md`, commits it |
| **build** | Coding AI | Implements the spec, commits |
| **review** | Checks first, then a *different* AI | Verdict: pass or fail |
| **ship** | No AI at all | Pushes and opens the PR |

### Your two gates

**Gate 1, approve the spec.** The issue arrives in *Spec Review* with `SPEC.md`
committed to its branch. Read it. Edit it if you want. Move the issue to *Ready
to Develop* to approve. Nothing gets built until you do.

This is the gate that matters most. The spec is where a coding agent's context
comes from, and a vague spec produces confident, wrong code. Two minutes here
saves a build, a review, a rework build, and a rework review.

**Gate 2, review the PR.** The issue arrives in *In Review (PR)*. Review the
code on GitHub as you normally would: inline comments, resolve the threads you
consider handled, request changes. Then move the issue back to **Ready to
Develop**.

The next build reads your *unresolved* review threads and any changes-requested
review you haven't since approved, and works those on top of the existing
commits. Ship pushes to the same PR, **one task, one PR**, never a second one.
Repeat until you're happy, then merge it yourself.

> Moving the issue back to *Review* instead does nothing. That check skips when
> the code hasn't changed, and leaving comments doesn't change the code. *Ready
> to Develop* is the state that restarts work.

### New work vs. rework

One rule: **if the branch has no PR, it's new work. If it has one, it's a rework
of that PR against its unresolved comments.**

### Where the cost goes

The expensive part of agentic coding is not output tokens. It's that every turn
re-sends the entire conversation so far, so a long session bills its context over
and over. cairn attacks that in four places:

- **The Context Pack.** The spec agent is the only one that explores your repo
  from cold. It writes down what it found, the actual code excerpts, an
  analogous existing feature, the non-obvious gotchas, and the build agent is
  told not to go looking again. You pay for that exploration once instead of
  three times.
- **Deterministic checks first**, so rework loops don't cost a reviewer call.
- **Prompt ordering.** Stable content sits at the front of every prompt so the
  model provider's prefix cache can hit it; volatile content goes last.
- **Caps.** Per-issue budget, monthly budget, attempt limits, diff-size limits,
  and wall-clock timeouts.

---

## Getting started

### 1. What you need

| | |
|---|---|
| **Python** | 3.12 or newer |
| **git** | any recent version |
| **GitHub CLI** | `gh`, authenticated, run `gh auth login` |
| **A Linear account** | with a team whose workflow states you can edit |
| **The `claude` CLI** | `npm i -g @anthropic-ai/claude-code`, needed even for third-party models |
| **A model provider** | Anthropic, Moonshot, Z.ai, MiniMax, OpenAI…, see below |

### 2. Connect your models

cairn doesn't care which vendor you use. It drives two CLIs, `claude` and
`codex`, and the `claude` CLI talks to **whatever `ANTHROPIC_BASE_URL` points
at**. Any provider speaking the Anthropic messages protocol works with no change
to cairn: Moonshot (Kimi), Z.ai (GLM), MiniMax, and others all ship
Anthropic-compatible endpoints for exactly this.

Install at least one CLI:

```bash
npm install -g @anthropic-ai/claude-code   # required for third-party providers too
npm install -g @openai/codex               # optional, only for OpenAI models
```

Run each one once interactively to log in if you're using that vendor's own
models. For a third-party provider you don't log in at all, you set two
environment variables per worker in config.

**Configure a worker.** Each phase gets its own `cmd`, `model`, and optional
`env`, merged over the parent environment for that subprocess only:

```toml
# A third-party provider, no login, just a base URL and a key
[workers.build]
cmd   = "claude"
model = "kimi-k3"
env   = { ANTHROPIC_BASE_URL = "https://api.moonshot.ai/anthropic", ANTHROPIC_AUTH_TOKEN = "sk-..." }

# Your own logged-in Claude session, no env at all
[workers.review]
cmd   = "claude"
model = "claude-opus-5"

# OpenAI, via its own CLI
[workers.build]
cmd   = "codex"
model = "gpt-5.6-codex"
```

Per-worker `env` is the point. Setting it globally would force every phase onto
one vendor and throw away the cross-family review below.

### Which model for which phase

Build is where ~90% of your tokens go and review is a single call. So put a
strong, cheap model where the volume is, and spend a **different vendor** on the
one call whose job is to disagree with it.

| Phase | Example | Why |
|---|---|---|
| **spec** | Claude Opus 5 | One call per ticket, highest leverage in the pipeline, a vague spec costs a build, a review, and a rework of both. Don't economise here. |
| **build** | GPT-5.6 Terra / Sol, or Kimi K3 | Long agentic loop, billed per turn. This is the phase where model price actually compounds. |
| **review** | Claude Opus 5 | Not because it's better, because it's **different from the builder**. A model tends not to catch the mistakes it would make itself. Cheapest call in the pipeline, since the gate already ran. |

The only hard requirement is that **build and review are different model
families**. Everything else is a cost decision.

Options, all configured the same way:

| Provider | Model | In / cached / out per MTok | CLI | Subscription |
|---|---|---|---|---|
| OpenAI | GPT-5.6 Sol | $5.00 / $0.50 / $30.00 | `codex` | ChatGPT Plus $20, Pro $100 / $200 |
| OpenAI | GPT-5.6 Terra | $2.50 / $0.25 / $15.00 | `codex` | same plans, larger allowance |
| OpenAI | GPT-5.6 Luna | $1.00 / $0.10 / $6.00 | `codex` | same plans |
| Anthropic | Claude Opus 5 | $5.00 / $0.50 / $25.00 | `claude` | Pro $20, Max $100 / $200 |
| Anthropic | Claude Sonnet 5 | $3.00 / $0.30 / $15.00 | `claude` | same plans |
| Moonshot | Kimi K3 | $3.00 / $0.30 / $15.00 | `claude` + base URL | Kimi Code |
| Z.ai | GLM |, | `claude` + base URL | GLM Coding Plan from $10/mo |
| MiniMax | MiniMax-M2.7 |, | `claude` + base URL |, |
| DeepSeek | V4 Flash | $0.14 / ~$0.004 / $0.28 | `claude` + base URL |, |

**Reasoning effort is a cost dial, not just a quality dial.** Higher effort means
more output tokens, and output is the expensive half everywhere, 6× input on
Sol, 5× on Opus. Start one level below whatever feels right and raise it only if
first-pass review rate drops.

### Cost accounting across providers

`claude` reports its own `total_cost_usd` when talking to Anthropic. It cannot
when pointed at a third-party endpoint (no price list for that model), and
`codex exec --json` never reports cost at all, tokens only.

For those workers cairn reconstructs the cost from `[models.pricing]` and the
reported token usage, and **refuses to start** if a model that needs a price
doesn't have one. A worker whose spend can't be measured is rejected in the
preflight rather than run and booked at $0.

### 3. Install

```bash
git clone https://github.com/accio-money/cairn.git
cd cairn
python3.12 -m venv .venv
.venv/bin/pip install httpx
```

Check it:

```bash
.venv/bin/python -m cairn.cli --help
```

Optionally put it on your `PATH`:

```bash
alias cairn="$PWD/.venv/bin/python -m cairn.cli"
```

### 4. Set up Linear

**a. Create the workflow states.** In Linear: **Settings → Team → Workflow**.
cairn moves issues between seven states. The names are yours to choose, you map
them in config, but you need one of each role:

| Role | Suggested name | What it means |
|---|---|---|
| `todo` | Todo | Ready for a spec |
| `human_review` | Spec Review | **Your gate 1.** Spec written, waiting on you |
| `development` | Ready to Develop | Approved, build it (also where rework starts) |
| `review` | Review | Built, awaiting checks and AI review |
| `ready_to_merge` | Ready to Merge | Review passed, PR about to open |
| `post_pr` | In Review (PR) | **Your gate 2.** PR open, waiting on you |
| `blocked` | Blocked | Needs a human, cairn stopped on purpose |

**b. Get an API key.** **Settings → Security & access → Personal API keys** →
create one. It starts with `lin_api_`.

**c. Find your bot user ID.** Reserved for a future webhook path; any valid user
ID works today.

### 5. Configure

```bash
mkdir -p ~/.config/cairn
cp config.example.toml ~/.config/cairn/config.toml
```

Open it and fill it in. Every key is required and unknown keys are an error, so
cairn will tell you exactly what's wrong, one problem at a time. Two settings
deserve real thought:

**`check_cmd`**, your repo's compile/test/lint command. This is what makes
review cheap. If it exits 0, the code is good enough to be worth a reviewer's
attention; if not, the work bounces back with the output attached and no model
runs.

**`setup_cmd`**, how to install dependencies. **You almost certainly need
this.** Checks run in a fresh git worktree containing only files git tracks, no
`.venv`, no `node_modules`, no `target/`. A `check_cmd` of `pytest` fails with
`ModuleNotFoundError` on every ticket until something installs dependencies
there. That's what this is for.

```toml
[repos.ENG]
path        = "/Users/you/code/your-repo"
base_branch = "main"
setup_cmd   = "uv sync --frozen"
check_cmd   = "uv run pytest && uv run ruff check ."
```

cairn distinguishes the two: if `setup_cmd` fails that's an environment problem,
reported to you, and no build attempt is consumed. If `check_cmd` fails, that's
the code, and it goes back to the builder.

**Add an `AGENTS.md` to your own repo.** Every agent reads it and is bound by it:
your stack, your conventions, your rules. It's the highest-leverage file in this
whole setup. cairn also reads `CONVENTIONS.md` if present.

### 6. Your first ticket

Pick something small, one or two files, an hour of your own work. Big vague
tickets are where this fails.

```bash
cairn spec ENG-1
```

Read the `SPEC.md` it commits to the branch. This is the moment that decides
everything downstream. If it's vague, fix it or rewrite the ticket, don't
proceed hoping the builder figures it out.

Approve by moving the issue to *Ready to Develop* in Linear, then:

```bash
cairn build ENG-1
cairn review ENG-1
cairn ship ENG-1
```

Review the PR on GitHub, then merge it yourself.

### 7. Let it run

Once one ticket has been through the whole loop, hand it the queue:

```bash
cairn reconcile
```

It polls every 60 seconds and advances every issue whose conditions are met.
Leave it running in a terminal. `cairn reconcile --once` does a single pass, handy
from cron.

---

## Commands

```bash
cairn spec ENG-142         # run one phase by hand
cairn build ENG-142
cairn review ENG-142
cairn ship ENG-142

cairn reconcile            # poll Linear, advance everything that's ready
cairn reconcile --once     # a single pass, then exit
cairn reconcile --interval 120

cairn status ENG-142       # every attempt on one issue, with cost and duration
cairn status --all         # everything cairn has touched
cairn metrics              # is this working?
```

### Per-issue overrides

Put a fenced `cairn` block in an issue description to override settings for that
issue:

````markdown
```cairn
model = "claude-opus-4-6"
max_review_iterations = 5
```
````

A typo here is an error, not a silent fallback to something expensive.

---

## Knowing whether it's working

```
$ cairn metrics
first-pass review rate   50%   (1/2 issues)
cost per shipped ticket  $4.5600   (2 shipped, $9.1200 total)
build attempts / ticket  1.50
prefix cache hit rate    86%   (1,672,000 cached / 1,951,000 input tokens)

total spend              $9.1200
  build         $8.1000   89%
  review        $0.7600    8%
  spec          $0.2600    3%
  ship          $0.0000    0%
```

Four numbers, each pointing at one fixable thing:

**First-pass review rate**, how often the first build passes review. This is
the honest verdict on your specs. Under ~40% means specs are too vague to build
from, and no amount of tuning the coding agent will fix that. Fix
`cairn/prompts/spec.md`, or write better tickets.

**Cost per shipped ticket**, mostly a measure of ticket size, which is the
biggest predictor of both cost and failure. If it's high, your tickets are too
big.

**Build attempts per ticket**, the health of the rework loop. Climbing means
review findings aren't landing usefully on the builder.

**Prefix cache hit rate**, whether prompt ordering is earning you the cache
discount. This fails *silently*: an unstable prefix pays a premium forever and
never earns it back, which looks identical to a big bill. Under ~20% after a
week means something volatile moved in front of something stable.

One more signal no tool can measure for you: **how much you edit after merging.**
If it's a lot, the reviewer is passing things it shouldn't, that's
`cairn/prompts/review.md`.

---

## When something goes wrong

**Every check fails on every ticket.** Almost certainly `setup_cmd`. Checks run
in a fresh worktree with no installed dependencies. Look under
`~/.local/state/cairn/` for the output.

**"no repos.ENG configured"**, your Linear team key must match a `[repos.X]`
section. `ENG-142` needs `[repos.ENG]`.

**A state name doesn't exist.** `[states]` names must match Linear exactly,
including capitalisation.

**An issue is stuck in Blocked.** That's deliberate, cairn stopped and commented
on the issue saying why. Common causes: attempt limit reached, or the builder
wrote a `BLOCKED.md` because the spec couldn't be implemented as written. Read
the comment, fix the spec, move it back to *Ready to Develop*.

**"could not run worker 'codex'"**, not on your `PATH`. Install globally:
`npm install -g @openai/codex`.

**Nothing happens on reconcile.** Check that issues are in exactly the states you
configured, and that blockers are resolved. `cairn status --all` shows what cairn
thinks is going on.

Logs live in `~/.local/state/cairn/` (`run.log`, `reconcile.log`). State lives in
`~/.config/cairn/cairn.db`, plain SQLite, open it with anything.

---

## Safety

- **It never merges.** No code path calls `gh pr merge` or equivalent.
- **Read-only phases are enforced, not requested.** Spec and review runs are
  restricted to read/search tools by an allowlist checked independently of the
  calling code. An unrecognised tool is refused by default.
- **Write access needs containment.** The build agent runs with permission
  prompts bypassed, unavoidable when nobody's at the keyboard, so cairn refuses
  to do it unless you've declared a sandbox in config. Work happens in an
  isolated worktree on a dedicated branch regardless.
- **Budgets are checked before spending**, per issue and per month. Over budget,
  cairn idles and says so rather than exiting.
- **Nothing is pushed until ship**, and ship only ever touches the one PR
  belonging to that issue.

---

## Project layout

| Module | Responsibility |
|---|---|
| `cli.py` | Command-line entry point, `status`, `metrics` |
| `reconcile.py` | The polling loop and the conditions for each phase |
| `phases.py` | spec / build / review / ship |
| `gates.py` | Deterministic checks that run before the review model |
| `run.py` | The one place a worker process starts; budget and safety checks |
| `store.py` | SQLite, the source of truth for run state |
| `linear.py` | Linear API client |
| `github.py` | Read-only PR queries |
| `worktree.py` | One isolated git worktree per issue |
| `recover.py` | Cleans up runs orphaned by a crash |
| `prompts/` | The prompts themselves, see `prompts/README.md` |

Python 3.12, standard library plus `httpx`. No agent framework, no ORM, no
async. About 4,000 lines of source and 3,400 of tests.

```bash
.venv/bin/python -m pytest
```

`cairn/prompts/README.md` documents every prompt: its variables, its output
contract, and why it's shaped the way it is. If you change one thing in this
project, change a prompt.

---

## Known gaps

Being honest about what isn't done:

- **Ticket size isn't capped at spec time.** The spec agent can refuse a ticket
  it can't specify, but not one that's merely too big. The diff-size check
  catches that only after you've paid for the build.
- **Linear only.** No GitHub Issues, Jira, or other trackers.
- **Two CLIs.** Any Anthropic-protocol provider works through `claude`, and
  OpenAI works through `codex`, but a provider speaking only the OpenAI protocol
  needs a gateway in front of it.
- **One PR per branch.** A PR opened by hand on a different branch is invisible
  to cairn.
- **No `cairn doctor`.** Setup problems surface one at a time as you hit them.


## License

MIT, see [LICENSE](LICENSE).
