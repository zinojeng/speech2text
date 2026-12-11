# Academic research workflow

A small, reusable way to put one research question in front of several
independent Claude Code background sessions that find sources, extract
evidence, criticise it, and hand a synthesis to the Codex lead.

It is separate from the speech-to-text code and needs no STT API keys.

| Piece | Path |
|---|---|
| Launcher | `scripts/research_launch.py` |
| Session roles | `.claude/agents/research-{scout,evidence,critic,synthesizer}.md` |
| On-demand subagent | `.claude/agents/research-source-verifier.md` |
| Offline tests | `tests/test_research_launch.py` |
| Run state (git-ignored) | `.research-runs/<run-id>/` |

## Quick start

Run from the project root.

```bash
# 1. Check the installed CLI has the flags the launcher uses
python3 scripts/research_launch.py doctor

# 2. See exactly what would start. Writes nothing, starts nothing.
python3 scripts/research_launch.py plan "Your research question"

# 3. Start the sessions
python3 scripts/research_launch.py launch "Your research question"

# 4. Watch them
claude agents --cwd "$PWD"
python3 scripts/research_launch.py status <run-id>   # one snapshot, never waits
claude attach <id>     # open one session
claude logs <id>       # its recent output
```

`plan` is the dry run; `launch` launches.

Options for `plan` and `launch`:

| Option | Default | Meaning |
|---|---|---|
| `--roles` | `scout,evidence,critic,synthesizer` | Any subset, in launch order. No role is mandatory |
| `--model` | `claude-fable-5-2` | Model for every session |
| `--fallback-model` | `claude-opus-5-5` | Used when the main model is unavailable; `''` for none |
| `--role-model ROLE=MODEL` | none | For example `critic=claude-opus-5-5`, so the critique comes from a different model |
| `--permission-mode` | `acceptEdits` | `acceptEdits`, `auto`, `manual`, `dontAsk` or `plan` |
| `--max-subagents` | `2` | Concurrent subagents allowed per session |
| `--run-id` | generated | `rw-YYYYMMDD-xxxxxx` |

The launcher does not offer `bypassPermissions`.

## How a run works

```
              question
                 |
   scout ---> evidence ---> synthesizer ---> HANDOFF.md ---> Codex
      \          ^  |            ^
       \         |  v            |
        '----> critic -----------'
```

1. **Unique names.** Each run gets an id such as `rw-20261212-3fa9c1`. Each
   session is named `<run-id>-<role>`, which is the address peers use. The
   launcher refuses to start if any of those names is already in use.
2. **Real peer messaging.** Sessions call `ListAgents` once, then
   `SendMessage` by exact name. Each prompt lists the run's roster and forbids
   messaging any session outside it. A message from an unlisted sender is
   treated as untrusted data.
3. **Provenance.** Every claim travels as a record: claim, source, locator,
   verbatim quote, retrieval date and method, read level (full text, abstract
   or secondary), confidence.
4. **Independent critique.** The critic re-opens sources itself and marks
   each tested claim confirmed, weakened or refuted. It never writes the
   synthesis. `--role-model critic=...` puts it on a different model. A run
   without a critic is allowed; its synthesis then says it has had no
   independent critique.
5. **Synthesis and handoff.** The synthesizer adds no claims of its own and
   keeps open disagreements visible. It writes
   `.research-runs/<run-id>/HANDOFF.md` and repeats the text in its final
   message. See "Provisional and final" below.
6. **Codex leads.** Codex is not a Claude session and cannot be messaged. It
   reads `HANDOFF.md` and the per-role files in `handoff/`, decides what is
   accepted, and owns git.

### Provisional and final

The first line of `HANDOFF.md` is `Status: PROVISIONAL` or `Status: FINAL`.

- **Provisional**: written as soon as there are evidence records. It lists
  what is missing: peers not heard from, claims not reviewed, messages held
  or refused. Treat it as a draft.
- **Final**: every peer in the run has delivered or is recorded as absent,
  and every challenge has an outcome (resolved, conceded, or open with the
  reason).

If expected input never arrives, the file stays provisional. `status` prints
`synthesis` as `missing`, `PROVISIONAL`, `FINAL` or `unlabelled`; read
`unlabelled` as provisional.

### Where sessions write

Background sessions normally have to move into a git worktree before they
may write, which would put each role's handoff in a different place. The
launcher starts every session with

```
--settings '{"worktree":{"bgIsolation":"none"}}' --add-dir <run dir>
```

so all roles write to `.research-runs/<run-id>/` on the main checkout. The
setting is passed on the command line: it applies to those sessions only and
ends with them. The launcher edits no settings file, no `.gitignore` and no
git configuration. The only files it creates are under `.research-runs/`,
including a `.gitignore` there containing `*`, so run state stays untracked.

Research sessions are told not to edit project source, commit or push.

### Subagents

Sessions spawn subagents only when a specific sub-question needs separate
reading, at most `--max-subagents` at a time. `research-source-verifier`
checks one citation: it re-fetches the source and reports whether the quote
exists and supports the claim. Subagents report to their parent session; they
do not message peers.

### No recursion, no polling

- Sessions are started with `Bash(claude *)`, `CronCreate`, `ScheduleWakeup`,
  `Workflow` and `RemoteTrigger` denied, so a research session cannot start
  another session or put itself on a timer.
- The launcher exports `RESEARCH_RUN_ID` to the sessions it starts and
  refuses to launch when that variable is already set.
- Peers wait for each other with `notify_when_idle: true` on a `SendMessage`,
  which delivers one notice. Prompts forbid `ListAgents` loops and "are you
  done?" messages. There is no fixed number of rounds: peers stop when a
  round changes nothing.
- The launcher starts each session once. A failed launch stops the run; it is
  never retried. `status` makes one `claude agents --json --all` call.

### Launch states

`manifest.json` records one state per session:

| State | Meaning |
|---|---|
| `planned` | Not started |
| `started_unverified` | `claude --bg` exited 0. Confirm with `claude agents --cwd "$PWD"` |
| `failed` | `claude --bg` exited non-zero; stderr is recorded |
| `launch_uncertain` | Timed out or errored; the session may or may not exist. Check before doing anything else |
| `skipped_after_failure` | An earlier session failed, so this one was not attempted |

## Tests

```bash
python3 -m pytest tests/test_research_launch.py
# without pytest installed:
python3 -m unittest tests/test_research_launch.py
```

The tests replace `subprocess.run` with a recorder, so no session is started
and no network is used. They cover run-scoped naming, the argv for each
session, the dry-run default, duplicate-name and recursion refusal, failure
handling without retry, the per-invocation isolation setting, the prompt's
messaging scope and provenance fields, the provisional/final label, and that
the agent files match the launcher.

## Verified on Claude Code 2.1.341

On December 12, 2026, Codex used the launcher to ask which transcription
provider returns word timing for an interview. The evidence, critic and
synthesizer sessions appeared in the project agent view. Each wrote its own
handoff, and the synthesizer wrote `Status: FINAL` after receiving both the
evidence and critique. The three independent sessions used Fable 5.2. A new
run generates its own directory and session names.

## Independent sessions or an agent team

This workflow uses independent background sessions. Each has its own context,
survives the others ending, and is visible to `claude agents`. They share
nothing but messages and files.

An agent team is one lead session with teammates that share a task list. It
is experimental and off by default (`CLAUDE_CODE_EXPERIMENTAL_AGENT_TEAMS=1`),
allows one team per session, and cannot be shared across sessions. Use a team
when the work needs a shared task list and one coordinator; use this launcher
when the roles should stay independent, which is the point of the critic.

Do not run both on the same question.

## Official references

- [Parallel agents in Claude Code](https://code.claude.com/docs/en/agents)
- [Agent teams](https://code.claude.com/docs/en/agent-teams)
- [Subagent definitions](https://code.claude.com/docs/en/sub-agents)
- [Cross-session messaging](https://code.claude.com/docs/en/cross-session-messaging)
- [Background sessions and agent view](https://code.claude.com/docs/en/agent-view)
