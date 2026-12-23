# Session explorer

Browse a Copilot CLI session locally without an LLM. Omit the argument to
choose from local sessions, or provide a specific session:

```sh
python3 session-review/scripts/session_tui.py /path/to/session-directory
```

The session picker refreshes every two seconds and shows the relative time
since the last event, shortened session ID, project directory, and saved
session title. When the first prompt differs from the saved title and there
is room, the row shows its opening text in quotes after the title. The
breadcrumb keeps just the title. The selected session's exact modification
time appears at the bottom. If the title is absent, the picker shows the first user request found
in the first 5,000 events. A `!` marks missing or unreadable metadata; select
that row to see the reason at the bottom of the screen.
Press `/` in the picker to find a session by full or partial ID, title, or
text from the first user request. Matching is case-insensitive. Later inputs,
assistant replies, and tool output are excluded. Submit an empty search to
show all sessions again.

A chevron at the far left marks a parent. The picker checks recorded CLI
launches in the background and nests a local session only when the launch
identifies it. Each row shows that session's own working folder. Right expands
a parent, then moves to its first child. Left collapses an expanded row or
returns to the parent. Enter opens the selected session at any level.
Searching for a child reveals its parents so you can see where it came from.
Above the divider, a breadcrumb shows the views you opened, for example
`Sessions › Review login › Input 3: Check the failing test › Run tests`.
Moving the highlight does not change it. On narrow screens, older parts
of the trail drop out first.
The picker reads single-line YAML string values from workspace metadata; other
YAML forms are marked unsupported. Titles and requests may contain sensitive
information.

You can pass an `events.jsonl` file instead. Use the arrow keys or `j`/`k` to
select an input, Enter to view its evidence, `/` to search input text, models
and skills, and `b` or `q` to return from the detail view. In a session, `q`
returns to the picker; in the picker, `q` exits. When opening a session directly
by path, `q` exits instead. An open session also refreshes every two seconds.
If the log is temporarily incomplete or cannot be read, the last valid view
remains visible with a warning and refresh is retried. Sort with `t` for tokens, `d` for
duration, `r` for requests, `c` for tool calls, or `o` for original order.
Widen the terminal to see all columns. An input marked `▸` launched a separate
Copilot session. Right goes one level deeper; Left goes one level back.
Right opens a leaf session from the picker. On an input with children, Right
shows the children and a second Right selects the first child. On a child
or an input without children, Right opens its details. Left returns to the
same row, then to its parent if it has one. On an expanded parent, Left
collapses the children. On a collapsed top-level input, Left returns to the
picker (or exits if opened by path). Sorting
moves whole groups. Press Enter on any input to inspect its own tool activity,
even if it launched no child session. Beside the input number, `!` means the input
or a linked child has an outstanding tool warning. `?` means a call has no
recorded completion or a child log could not be read. If both apply, `!`
takes precedence. The footer identifies the source for the selected row;
expand the input to see each child's marker. Resolved warnings do not count.
In input details, `YOUR INPUT` introduces the recorded message. A `│` marks
every line of the quote, including blank lines and wrapped continuations.
Paragraphs and code indentation are preserved. Tool feedback appears outside the quote.
In both input and child details,
Up/Down moves the `›` reading marker one line at a time. Read-only text stays
unhighlighted. Shift+Up and Shift+Down jump to the previous or next section
heading without wrapping around. Use `[` and `]` if your terminal intercepts
shifted arrows. Tab and Shift+Tab jump forward and backward between actions;
the focused action is highlighted and its shortcut appears in the footer.
A single call appears directly,
with its outcome and duration. For turns with multiple calls, Right shows the
individual calls and Left collapses them. Turn labels use the first
call's recorded description or target. Each turn shows one start line.
Calls inside a turn are indented and omit line numbers. Press Right or Enter on a call
to see its start and completion lines. Outstanding tool warnings
appear at the top. Select a warning in that list or an individual call and press Enter to
show its recorded reason, exit code if present, and any verified retry.
An amber `!` marks an outcome still worth inspecting. A matching successful
skill retry or supported Prettier or Ruff recheck in the same input or child
session clears the amber marker. The original call remains in the history.
An unrelated success or a formatting rewrite alone does not clear a warning.
`?` means no completion was
recorded. A muted `✓` marks a successful call, including a shell command that
reported success. `✓ Output saved` means its output was saved separately.
Press Enter on the call to see the recorded exit code. Nonzero codes depend on the command: for
example, a search can return `1` when it finds no matches. Raw commands and output
are not shown. Child session details open with the name, status, duration, and
reported conclusion. Press Enter on the conclusion to read the full recorded
statement, or on **Session details** for identifiers, timestamps, model, skills,
and token counts. A child's statement is not a verified outcome. Keyboard
shortcuts stay in the bottom row and reflect the current selection.
Child metrics come from the child's local log and never
change the parent totals. A child's duration requires a recorded start and
shutdown; its details also show the observed span when shutdown is missing.
The explorer never runs logged commands or writes a report. Session text may
contain sensitive information.

For an LLM review, `python3 session-review/scripts/session_events.py
/path/to/session-directory --evidence` inventories recorded failures, matching
retries, unmatched calls and unfinished background shells in the parent and
reliably linked descendants.
These are leads, not verdicts: failed tests or lint can be normal iteration.
The inventory reports unlinked launches, unavailable child logs, and subagent
calls for further inspection. It does not discover every delegation form.

The request count is the number of attributed usage records. Input, output and
cache tokens are summed across those records; cached tokens are not added to the
input total. Tool counts are starts, not successful commands or tests.

The `Elapsed` column shows right-aligned seconds from the user input.
A fixed column to the left holds `≥` for lower bounds. The column to the
right stays blank unless the log records a linked interruption.

| Example | Meaning |
|---|---|
| `346.3s` | Time to the first linked, timestamped final answer. Repeated final messages do not extend it. |
| `130.0s ×` | Time to a recorded interruption. A later linked final answer replaces this ending. A follow-up prompt alone does not count as an interruption. |
| `≥ 200.0s` | Time to the last linked activity, rounded down to a tenth of a second. The ending is unknown. Input details identify the activity. |
| `-` | There are no usable timestamps for the interval. `- ×` means an interruption is known but its duration is not. |

For child session rows, elapsed time runs from session start to shutdown, or
to the last observed event if shutdown was not recorded. Other unknown metrics
still use `?`.

An explicit originating message ID connects a reply to its input even after
a follow-up. Tool completions follow the matching call. Otherwise, events
with interaction IDs are matched by ID. Usage records and other events
without one are attributed to the active assistant turn, so their attribution
depends on the event sequence. The detail view reports missing evidence and
unmatched tool calls; ambiguous or unassigned records are not silently assigned.
The explorer links direct one-shot Copilot launches by explicit session ID or
the CLI's resume footer in the matching shell result. Unlinked sessions and
other forms of delegation are not inferred from timestamps or session names.
