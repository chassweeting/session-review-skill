# Session Review

Inspect past GitHub Copilot CLI sessions (`events.jsonl`) locally.

This repo contains **two separate tools** built on the same parser (`scripts/session_events.py`):

| Tool | Runs where | Uses an LLM? | Best for |
|---|---|---|---|
| **Agent Skill** (`SKILL.md`) | Inside a coding agent session | Yes | Structured retrospectives: stage timeline, model-fit scorecard, verification gaps, and concrete next-time changes |
| **Terminal Explorer TUI** (`scripts/session_tui.py`) | Directly in your terminal | No (deterministic) | Fast, live browsing of local sessions, inputs, child runs, tokens, elapsed time, and tool warnings |

Neither tool replays logged commands or modifies session logs. The standalone TUI processes logs locally without an LLM; the Agent Skill supplies reviewed evidence to its host coding agent, so data handling depends on that host and its configured model provider. Session titles, prompts, and logs may contain sensitive information.

---

## 1. Agent Skill (LLM-assisted retrospective)

Use this inside a Copilot CLI (or compatible agent) session when you want an opinionated review of what happened in a past run.

### How to run it

Invoke the skill and point it at a session directory or `events.jsonl` file:

```text
/session-review ~/.copilot/session-state/<session-id>
```

You can also ask for a deeper slice right away or as a follow-up:
- `stage N` — expand one stage from the table
- `skill fit` — audit whether invoked skills helped or misfired (uses `references/skill-fit.md`)
- `model fit` — expand the model/effort scorecard
- `agent fit` (or `holding it right`) — workflow and configuration checklist (uses `references/agent-fit.md`)
- `deep dive` — full chronology with timestamps and line numbers

### How it's structured

- `SKILL.md` — core workflow, evidence rules, and the default one-screen stage view
- `references/skill-fit.md` — loaded only when auditing skills or proposing/applying skill edits
- `references/agent-fit.md` — loaded only for `agent fit` drill-downs
- `scripts/session_events.py` — deterministic Python 3 extractor the agent calls so it doesn't grep raw JSONL

---

## 2. Terminal Explorer TUI (deterministic, no LLM)

Browse your local Copilot CLI sessions interactively in the terminal with zero external dependencies (Python 3 stdlib only). Both the picker and open sessions auto-refresh every 2 seconds.

![Terminal Explorer TUI showing session inputs, expanded child review runs, models, token counts, skills, warnings, and elapsed times](references/images/session-viewer-excerpt.png)

### Quick start

```sh
# Open the interactive session picker
python3 scripts/session_tui.py

# Or jump straight to a specific session directory or events.jsonl file
python3 scripts/session_tui.py /path/to/session-directory
python3 scripts/session_tui.py /path/to/events.jsonl
```

### Controls

| Key | In session picker | In a session / detail view |
|---|---|---|
| `↑` / `↓` or `j` / `k` | Move selection | Move selection (or reading marker `›` in details) |
| `Enter` | Open selected session | Open input details / inspect selected warning or call |
| `→` / `←` | Expand/collapse parent & child sessions | Drill into children or tool calls / go back one level |
| `/` | Filter by ID, title, or first request (empty resets) | Filter inputs by text, models, and skills |
| `t` `d` `r` `c` `o` | — | Sort by **t**okens, **d**uration, **r**equests, **c**alls, or **o**riginal order |
| `Shift+↑` / `Shift+↓` (or `[` / `]`) | — | Jump between section headings in detail views |
| `Tab` / `Shift+Tab` | — | Cycle between focusable actions in detail views |
| `b` / `q` | `q` exits | `b` goes back; `q` returns to picker (or exits if opened by path) |

*(Keyboard shortcuts always stay visible in the bottom row and update to match your current selection.)*

### Status icons

| Icon | Meaning |
|---|---|
| `▸` | Row has linked child Copilot session(s) — press `→` to expand |
| `!` (amber) | Outstanding tool warning (or unreadable metadata in the picker). Cleared automatically when a matching skill retry or supported Prettier/Ruff recheck succeeds in the same input or child session |
| `?` | Tool call has no recorded completion, a child log couldn't be read, or a metric is unknown (`!` takes precedence if both apply) |
| `✓` | Completed tool call (`✓ Output saved` means output was written separately). Press `Enter` to see the recorded exit code |

### Reading the `Elapsed` column

The `Elapsed` column shows right-aligned seconds from the user input (`≥` on the left means a lower bound; `×` on the right means a linked interruption):

| Example | Meaning |
|---|---|
| `346.3s` | Time to the first linked, timestamped final answer (repeated final messages don't extend it) |
| `130.0s ×` | Time to a recorded interruption (a later linked final answer replaces this ending) |
| `≥ 200.0s` | Time to the last linked activity, rounded down to 0.1s (ending unknown) |
| `-` | No usable timestamps (`- ×` means an interruption is known, duration is not) |

For child sessions, elapsed time runs from session start to shutdown (or last observed event if shutdown wasn't recorded).

---

## 3. Standalone CLI extractor (`scripts/session_events.py`)

You can also run the underlying parser directly to get JSON or compact text summaries:

```sh
# Default JSON inventory (milestones, tool counts, model/effort usage, skills)
python3 scripts/session_events.py /path/to/session-directory

# Evidence leads (failures, retries, unmatched calls, unfinished shells, linked children)
python3 scripts/session_events.py /path/to/session-directory --evidence

# Timeline or bounded tool activity
python3 scripts/session_events.py /path/to/session-directory --timeline
python3 scripts/session_events.py /path/to/session-directory --activity --lines 1 200
```

---

## How metrics and links work

- **Counts:** Request count is the number of attributed usage records. Input, output, and cache tokens are summed separately (cache tokens are not added to input). Tool counts are **starts**, not verified successes.
- **Turn attribution:** Replies link to inputs via explicit originating message IDs or interaction IDs. Events without an interaction ID (such as usage records) attach to the active assistant turn. Ambiguous or unassigned records are surfaced rather than silently guessed.
- **Child sessions:** Direct one-shot Copilot CLI launches are linked only when the log contains an explicit session ID or resume footer. Other delegation forms are not guessed from timestamps or names. Child metrics stay in the child row and never alter parent totals.
- **Metadata:** The picker reads single-line YAML string values from workspace metadata (other YAML forms are flagged as unsupported) and falls back to the first user request within the first 5,000 events if no title exists.

---

## Running tests

Requires Python 3 (no external packages):

```sh
python3 -m unittest discover -s tests -v
```
