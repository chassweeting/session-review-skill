import io
from concurrent.futures import Future
from threading import Event
import json
import os
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import Mock, patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))
import session_tui


def event(kind, second, **data):
    return {
        "type": kind,
        "timestamp": f"2026-01-01T00:00:{second:02d}Z",
        "data": data,
    }


def parse(*events):
    return session_tui.read_session(io.StringIO(
        "".join(json.dumps(item) + "\n" for item in events)
    ))


class SessionTests(unittest.TestCase):
    def test_metrics_and_matched_tool_completion(self):
        inputs, unassigned = parse(
            event("user.message", 0, content="Fix login", interactionId="a"),
            event("assistant.turn_start", 1, interactionId="a"),
            event("session.usage_record", 2, usage={
                "model": "one", "inputTokens": 100, "outputTokens": 20,
                "cacheReadTokens": 30, "cacheWriteTokens": 0,
            }),
            event("tool.execution_start", 3, toolName="bash", toolCallId="c"),
            event("skill.invoked", 4, name="security"),
            event("tool.execution_complete", 5, toolCallId="c", success=False),
            event("assistant.turn_end", 6),
            event("assistant.turn_start", 7, interactionId="a"),
            event("session.usage_record", 8, usage={
                "model": "two", "inputTokens": 200, "outputTokens": 40,
                "cacheReadTokens": 100, "cacheWriteTokens": 5,
            }),
            event("assistant.message", 9, interactionId="a", phase="final_answer"),
            event("assistant.turn_end", 10),
        )
        item = inputs[0]
        self.assertEqual(item.models, ["one", "two"])
        self.assertEqual(item.total("inputTokens"), 300)
        self.assertEqual(item.total("outputTokens"), 60)
        self.assertEqual(item.total("cacheReadTokens"), 130)
        self.assertEqual(item.elapsed(), 9)
        self.assertEqual(item.skills, ["security"])
        self.assertEqual(item.tools[0].fields()[3], "Failed")
        self.assertEqual(len(item.usage), 2)
        self.assertFalse(unassigned)

    def test_interruption_does_not_assign_late_completion_to_new_input(self):
        inputs, unassigned = parse(
            event("user.message", 0, content="First", interactionId="a"),
            event("assistant.turn_start", 1, interactionId="a"),
            event("tool.execution_start", 2, toolName="search", toolCallId="c"),
            event("user.message", 3, content="Second", interactionId="b"),
            event("assistant.turn_start", 4, interactionId="b"),
            event("tool.execution_complete", 5, toolCallId="c", success=True),
            event("assistant.message", 6, interactionId="b", phase="final_answer"),
        )
        self.assertEqual(len(inputs[0].tools), 1)
        self.assertEqual(inputs[0].tools[0].fields()[3], "✓")
        self.assertEqual(len(inputs[1].tools), 0)
        self.assertIsNone(inputs[0].elapsed())
        timing = session_tui.session_elapsed(inputs[0])
        self.assertEqual((timing.label, timing.marker), ("≥5.0s", " "))
        self.assertIn("tool call completed", timing.explanation)
        self.assertEqual(inputs[1].elapsed(), 3)
        self.assertFalse(unassigned)

    def test_explicit_origin_beats_shared_interaction_after_follow_up(self):
        inputs, _ = parse(
            event("user.message", 0, content="First", interactionId="shared", messageId="a"),
            event("user.message", 2, content="Follow-up", interactionId="shared", messageId="b"),
            event("assistant.message", 4, phase="final_answer", interactionId="shared",
                  originatingMessageId="a"),
            event("assistant.message", 6, phase="final", originatingMessageId="a"),
            event("abort", 7, interactionId="shared"),
        )
        self.assertEqual([session_tui.session_elapsed(i).label for i in inputs], ["4.0s", "-"])
        self.assertFalse(any(i.interrupted for i in inputs))

    def test_linked_abort_has_marker_unless_answer_follows(self):
        records = [event("user.message", 0, content="Work", interactionId="a"),
                   event("abort", 3, interactionId="a")]
        item, = parse(*records)[0]
        layout = session_tui.table_layout([item], 100)
        self.assertTrue(session_tui.table_row(1, item, 100, layout).endswith("3.0s ×"))
        item, = parse(*records, event("assistant.message", 5, interactionId="a", phase="final"))[0]
        self.assertTrue(session_tui.table_row(1, item, 100, layout).endswith("5.0s  "))

    def test_expand_and_collapse_turns_on_an_input_without_children(self):
        inputs, counts = parse(
            event("user.message", 0, content="Inspect schema", interactionId="a"),
            event("assistant.turn_start", 1, interactionId="a"),
            event("tool.execution_start", 2, toolName="bash", toolCallId="a",
                  arguments={"description": "Check schema"}),
            event("tool.execution_start", 3, toolName="view", toolCallId="b",
                  arguments={"path": "schema.sql"}),
            event("tool.execution_complete", 4, toolCallId="b", success=False,
                  result={"content": "Path schema.sql does not exist."}),
            event("assistant.turn_end", 5),
            event("assistant.turn_start", 6, interactionId="a"),
            event("tool.execution_start", 7, toolName="view", arguments={"path": "report.txt"}),
        )
        screen = Mock()
        screen.getmaxyx.return_value = (64, 120)
        frames = []
        rows = []
        screen.erase.side_effect = rows.clear
        screen.addnstr.side_effect = lambda y, x, text, count, attr: rows.append(text[:count])
        screen.refresh.side_effect = lambda: frames.append("\n".join(rows))
        screen.getch.side_effect = [session_tui.curses.KEY_RIGHT, session_tui.curses.KEY_BTAB, session_tui.curses.KEY_BTAB,
                                    session_tui.curses.KEY_RIGHT,
                                    session_tui.curses.KEY_LEFT, 9, session_tui.curses.KEY_RIGHT,
                                    10, ord("b"), 10,
                                    *([session_tui.curses.KEY_DOWN] * 5), 10, ord("b"), ord("q")]
        with patch.object(session_tui, "refresh_snapshot", return_value=(None, "")):
            session_tui.browse(screen, inputs, counts, Path("events.jsonl"), None)
        self.assertRegex(frames[1], r"▸ L3 +Check schema · 1 more call")
        header = frames[1].splitlines()[0]
        self.assertTrue(header.endswith(" › Input 1: Inspect schema"))
        self.assertEqual(frames[2].splitlines()[0], header)
        self.assertTrue(frames[7].splitlines()[0].startswith(header + " › "))
        single = next(line for line in frames[1].split("TOOL ACTIVITY BY TURN")[1].splitlines()
                      if "report.txt" in line)
        self.assertTrue(single.startswith("  ?   L8"))
        self.assertIn("No completion", single)
        self.assertIn("› ?   L8", frames[2])
        self.assertIn("L8: No completion", frames[7])
        self.assertEqual(frames[6], frames[8])
        self.assertIn("File not found · schema.sql", frames[1])
        self.assertNotIn("schema.sql", frames[1].split("TOOL ACTIVITY BY TURN")[1])
        self.assertIn("schema.sql", frames[4])
        self.assertIn("File not found", frames[4])
        self.assertIn("1.0s", frames[4])
        self.assertNotIn("schema.sql", frames[5].split("TOOL ACTIVITY BY TURN")[1])
        self.assertIn("L4–L5: File not found", frames[-2])

    def test_reading_marker_scrolls_without_highlighting_notes_and_tabs_focus_warnings(self):
        inputs, counts = parse(event("user.message", 0, content="Read notes"),
                               event("assistant.turn_start", 1),
                               event("tool.execution_start", 2, toolName="view", toolCallId="f"),
                               event("tool.execution_complete", 3, toolCallId="f", success=False))
        screen = Mock()
        screen.getmaxyx.return_value = (8, 100)
        rows = {}
        frames = []
        screen.erase.side_effect = rows.clear
        screen.addnstr.side_effect = lambda y, x, text, count, attr: rows.update({y: (text[:count], attr)})
        screen.refresh.side_effect = lambda: frames.append(rows.copy())
        screen.getch.side_effect = [10, ord("j"), 10, 9, 9, session_tui.curses.KEY_BTAB,
                                    ord("b"), ord("q")]
        with patch.object(session_tui, "refresh_snapshot", return_value=(None, "")):
            session_tui.browse(screen, inputs, counts, Path("events.jsonl"), None)
        self.assertIn(("› │ Read notes", 0), frames[2].values())
        self.assertIn(("  OUTSTANDING TOOL WARNINGS", 0), frames[2].values())
        self.assertEqual(frames[2], frames[3])
        self.assertNotIn("Enter", frames[2][7][0])
        warning = next(row for row in frames[4].values() if row[0].startswith("› !"))
        self.assertEqual(warning[1], session_tui.curses.A_REVERSE)
        self.assertIn("Right evidence", frames[4][7][0])
        self.assertNotIn(warning, frames[5].values())
        self.assertIn(warning, frames[6].values())

    def test_section_jumps_land_on_visible_headings_without_highlight_or_wraparound(self):
        inputs, counts = parse(event("user.message", 0, content="Inspect activity"),
                               event("assistant.turn_start", 1),
                               event("tool.execution_start", 2, toolName="view", toolCallId="f"))
        screen = Mock()
        screen.getmaxyx.return_value = (10, 90)
        markers = []
        def capture(y, x, text, count, attr):
            if text.startswith("› "):
                markers.append((text[2:], attr))
        screen.addnstr.side_effect = capture
        screen.getch.side_effect = [10, ord("]"), session_tui.curses.KEY_SF, ord("]"),
                                    session_tui.curses.KEY_SF, ord("]"), ord("["),
                                    session_tui.curses.KEY_SR, ord("["), session_tui.curses.KEY_SR,
                                    ord("b"), ord("q")]
        with patch.object(session_tui, "refresh_snapshot", return_value=(None, "")):
            session_tui.browse(screen, inputs, counts, Path("events.jsonl"), None)
        headings = ["OUTSTANDING TOOL WARNINGS", "LIMITATIONS", "TOOL ACTIVITY BY TURN", "OTHER RECORDED EVIDENCE"]
        expected = headings + [headings[-1], *reversed(headings[:-1]), "YOUR INPUT · line 1"]
        self.assertEqual(markers[1:], [(text, 0) for text in expected])

    def test_input_quote_preserves_lines_and_indent_and_excludes_viewer_feedback(self):
        source = "First paragraph\r\n\r\n\tDo this:\n    " + "界" * 19 + "\x1b!"
        inputs, counts = parse(event("user.message", 0, content=source),
                               event("assistant.turn_start", 1),
                               event("tool.execution_start", 2, toolName="view", toolCallId="f"))
        screen = Mock()
        screen.getmaxyx.return_value = (48, 36)
        screen.getch.side_effect = [10, ord("b"), ord("q")]
        frames = []
        rows = {}
        screen.erase.side_effect = rows.clear
        screen.addnstr.side_effect = lambda y, x, text, count, attr: rows.update({y: text[:count]})
        screen.refresh.side_effect = lambda: frames.append(rows.copy())
        with patch.object(session_tui, "refresh_snapshot", return_value=(None, "")):
            session_tui.browse(screen, inputs, counts, Path("events.jsonl"), None)
        frame = frames[1]
        self.assertEqual(frame[2], "› YOUR INPUT · line 1")
        quote = [s[4:] for s in frame.values() if s.startswith("  │ ")]
        self.assertEqual(quote[:3], ["First paragraph", "", "    Do this:"])
        self.assertGreater(len(quote[3:]), 1)
        self.assertEqual("".join(quote[3:]), "    " + "界" * 19 + " !")
        self.assertIn("  OUTSTANDING TOOL WARNINGS", frame.values())
        self.assertEqual(inputs[0].text, "First paragraph Do this: " + "界" * 19 + " !")

    def test_only_a_later_matching_check_with_success_evidence_clears_a_warning(self):
        events = [event("user.message", 0, content="Lint"), event("assistant.turn_start", 1)]
        for i, (command, code, output) in enumerate((
            ("ruff check a.py", 1, "Found 1 error."),
            ("ruff check b.py", 0, "All checks passed!"),
            ("ruff check a.py || true", 0, "All checks passed!"),
            ("ruff check a.py", 0, ""),
            ("ruff check a.py", 0, "All checks passed!"),
        )):
            events.extend([
                event("tool.execution_start", i+2, toolName="bash", toolCallId=str(i),
                      arguments={"command": command}),
                event("tool.execution_complete", i+3, toolCallId=str(i), success=True,
                      result={"content": f"{output}\n<shellId: s completed with exit code {code}>"}),
            ])
        before, _ = parse(*events[:-2])
        self.assertTrue(before[0].tools[0].flagged)
        after, _ = parse(*events)
        initial = after[0].tools[0]
        self.assertFalse(initial.flagged)
        self.assertEqual(initial.retry_line, len(events))
        self.assertEqual(initial.fields()[3], "Lint recheck passed")

    def test_saved_shell_success_shows_tick_and_explains_exit_code_on_enter(self):
        inputs, counts = parse(
            event("user.message", 0, content="Check"),
            event("assistant.turn_start", 1),
            event("tool.execution_start", 2, toolName="bash", toolCallId="s"),
            event("tool.execution_complete", 3, toolCallId="s", success=True, result={"content":
                  "Output too large to read at once (32 KB). Saved to: /tmp/log\n"
                  "<shellId: s completed with exit code 0>"}),
        )
        screen = Mock()
        screen.getmaxyx.return_value = (64, 120)
        screen.getch.side_effect = [10, 9, 10, ord("b"), ord("q")]
        with patch.object(session_tui, "refresh_snapshot", return_value=(None, "")):
            session_tui.browse(screen, inputs, counts, Path("events.jsonl"), None)
        rows = [call.args[2] for call in screen.addnstr.call_args_list]
        self.assertTrue(any("✓ Output saved" in row for row in rows))
        self.assertTrue(any("Command reported success (exit code 0)" in row for row in rows))

    def test_exit_zero_does_not_override_a_failed_or_unknown_tool_outcome(self):
        for success, label in ((False, "Tool failed"), (None, "Tool outcome unknown")):
            call = session_tui.ReviewCall(1, "bash", "Check", None)
            call.complete({"success": success, "result": {"content": "<shellId: s completed with exit code 0>"}},
                          2, None, {})
            self.assertEqual(call.fields()[3], label)
            self.assertIn("exit 0", call.outcome)

    def test_denial_explains_the_blocked_operation_without_exposing_raw_errors(self):
        for tool, label, message, expected in (
            ("bash", "Identify review skill revision", "Permission denied because no interactive user response was available.",
             "Could not verify skill version: permission required"),
            ("skill", "review", "Permission denied because no interactive user response was available.",
             "Permission required"),
            ("view", "Read file", "Denied by policy.", "Permission denied"),
        ):
            call = session_tui.ReviewCall(83, tool, label, None, skill="review" if tool == "skill" else "")
            call.complete({"success": False, "error": {"code": "denied", "message": message + " private detail"}},
                          97, None, {})
            self.assertTrue(call.flagged)
            self.assertEqual(call.fields()[3], expected)
            self.assertNotIn("private detail", call.diagnostic)
            self.assertEqual(bool(call.diagnostic), expected != "Permission denied")

    def test_missing_skill_needs_a_retry_of_the_same_skill(self):
        events = [event("user.message", 0, content="Review"), event("assistant.turn_start", 1)]
        for i, (skill, success) in enumerate((("review", False), ("other", True), ("review", True))):
            events.extend([
                event("tool.execution_start", i+2, toolName="skill", toolCallId=str(i),
                      arguments={"skill": skill}),
                event("tool.execution_complete", i+3, toolCallId=str(i), success=success,
                      result={"content": "loaded" if success else "Skill not found"}),
            ])
        before, _ = parse(*events[:-2])
        self.assertEqual(before[0].tools[0].fields()[3], "Skill unavailable: review")
        after, _ = parse(*events)
        self.assertEqual(after[0].tools[0].fields()[3], "Skill loaded on retry")

    def test_missing_evidence_is_unknown_not_zero(self):
        inputs, unassigned = parse(
            event("session.usage_record", 0, usage={"model": "unassigned"}),
            event("user.message", 1, content="Task", interactionId="a"),
            event("assistant.turn_start", 2, interactionId="a"),
            event("session.usage_record", 3, usage={"model": "m", "inputTokens": 5}),
            event("tool.execution_start", 4, toolName="shell", toolCallId="c"),
            event("assistant.turn_end", 5),
        )
        item = inputs[0]
        self.assertIsNone(item.total("outputTokens"))
        self.assertIsNone(item.elapsed())
        self.assertTrue(any("no matching completion" in w for w in item.warnings))
        self.assertEqual(unassigned["session.usage_record"], 1)

    def test_duplicate_interaction_is_not_assigned_speculatively(self):
        inputs, unassigned = parse(
            event("user.message", 0, content="First", interactionId="a"),
            event("user.message", 1, content="Second", interactionId="a"),
            event("assistant.turn_start", 2, interactionId="a"),
            event("session.usage_record", 3, usage={"model": "m"}),
        )
        self.assertFalse(inputs[0].usage)
        self.assertFalse(inputs[1].usage)
        self.assertEqual(unassigned["session.usage_record"], 1)
        self.assertTrue(any("shared" in w for w in inputs[0].warnings))

    def test_memory_and_reminders_are_not_user_inputs(self):
        inputs, _ = parse(
            event("user.message", 0, content="private memory", source="memory"),
            event("user.message", 1, content="<system_reminder>text"),
            event("user.message", 2, content="actual question"),
        )
        self.assertEqual([item.text for item in inputs], ["actual question"])

    def test_invalid_and_empty_logs_are_errors(self):
        for value in ("", '{"type":', '{"type":"test","data":[]}'):
            with self.subTest(value=value), self.assertRaises(ValueError):
                session_tui.read_session(io.StringIO(value))

    def test_terminal_control_characters_are_not_rendered(self):
        inputs, _ = parse(event("user.message", 0, content="Hello\x1b[2J world"))
        self.assertNotIn("\x1b", inputs[0].text)
        self.assertNotIn("\x1b", session_tui.safe_display("\x1b[2J"))

    def test_table_fits_normal_terminal(self):
        item = session_tui.Input(1, "A long question", None, None)
        row = session_tui.table_row(1, item, 80, session_tui.table_layout([item], 80))
        self.assertLessEqual(session_tui.cell_width(row), 79)
        self.assertIn("?", row)

    def test_wide_table_uses_space_for_full_names_and_input(self):
        item = session_tui.Input(1, "A longer user request that should be visible", None, None,
                                 models=["a-long-model-name"], skills=["a-long-skill-name"])
        layout = session_tui.table_layout([item], 140)
        row = session_tui.table_row(1, item, 140, layout)
        self.assertIn(item.text, row)
        self.assertIn(item.models[0], row)
        self.assertIn(item.skills[0], row)
        self.assertEqual(session_tui.cell_width(row), 139)
        self.assertEqual(session_tui.cell_width(session_tui.table_header(layout)), 139)

    def test_table_fits_wide_characters_and_large_numbers(self):
        item = session_tui.Input(1, "確認" * 20, None, None, models=["模型"],
                                 usage=[{"inputTokens": 1234567890123, "outputTokens": 5}])
        layout = session_tui.table_layout([item], 80)
        row = session_tui.table_row(1, item, 80, layout)
        self.assertEqual(session_tui.cell_width(row), 79)
        self.assertIn("1,234,567,890,123", row)
        self.assertIn("模型", row)

    def test_narrow_terminal_falls_back_to_input_and_elapsed(self):
        item = session_tui.Input(1, "A long user request", None, None)
        layout = session_tui.table_layout([item], 25)
        self.assertIsNone(layout)
        row = session_tui.table_row(1, item, 25, layout)
        self.assertLessEqual(session_tui.cell_width(row), 24)
        self.assertTrue(row.rstrip().endswith("-"))

    def test_lower_bounds_and_seconds_align_independently_at_both_widths(self):
        inputs, counts = parse(
            event("user.message", 0, content="Short", interactionId="a"),
            event("assistant.turn_start", 2, interactionId="a"),
            event("user.message", 3, content="Long", interactionId="b"),
            event("assistant.turn_start", 55, interactionId="b"),
            event("user.message", 56, content="Stopped", interactionId="c"),
            event("abort", 58, interactionId="c"),
        )
        for width in (30, 100):
            with self.subTest(width=width):
                screen = Mock()
                screen.getmaxyx.return_value = (14, width)
                screen.getch.return_value = ord("q")
                with patch.object(session_tui, "refresh_snapshot", return_value=(None, "")):
                    session_tui.browse(screen, inputs, counts, Path("events.jsonl"), None)
                rows = {c.args[0]: c.args[2] for c in screen.addnstr.call_args_list}
                short, long, stopped = (rows[i] for i in (4, 5, 6))
                self.assertEqual(short.index("≥"), long.index("≥"))
                self.assertGreater(long.index("52.0s") - long.index("≥"), 1)
                self.assertEqual(short.rindex("s"), long.rindex("s"))
                self.assertEqual(long.rindex("s"), stopped.rindex("s"))
                self.assertEqual(stopped[long.index("≥")], " ")
                self.assertTrue(stopped.endswith("2.0s ×"))

    def test_sorting_keeps_unknown_metrics_after_known_values(self):
        unknown = session_tui.Input(1, "unknown", None, None)
        small = session_tui.Input(2, "small", None, None, usage=[
            {"inputTokens": 1, "outputTokens": 2}
        ])
        large = session_tui.Input(3, "large", None, None, usage=[
            {"inputTokens": 10, "outputTokens": 20}
        ])
        self.assertEqual(session_tui.order_inputs([unknown, small, large], "tokens"),
                         [large, small, unknown])


class SessionPickerTests(unittest.TestCase):
    def test_workspace_metadata_handles_quoted_and_plain_scalars(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "workspace.yaml"
            path.write_text('name: "Review \\"login\\" issue"\ncwd: /work/my-app # local\n')
            fields, warning = session_tui.workspace_metadata(path)
        self.assertEqual(fields, {"name": 'Review "login" issue', "cwd": "/work/my-app"})
        self.assertEqual(warning, "")
        self.assertEqual(session_tui.workspace_scalar("'It''s a title'"), "It's a title")

    def test_picker_prefers_title_and_falls_back_to_first_user_request(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            titled = root / "titled"
            untitled = root / "untitled"
            titled.mkdir()
            untitled.mkdir()
            (titled / "workspace.yaml").write_text("name: Review login\ncwd: /work/app\n")
            (untitled / "workspace.yaml").write_text("cwd: /work/other\n")
            (titled / "events.jsonl").write_text(json.dumps(event("user.message", 0, content="Other")) + "\n")
            (untitled / "events.jsonl").write_text(
                json.dumps(event("user.message", 0, content="memory", source="memory")) + "\n" +
                json.dumps(event("user.message", 1, content="<system_reminder>hidden")) + "\n" +
                json.dumps(event("user.message", 2, content="Fix the login")) + "\n"
            )
            os.utime(titled / "events.jsonl", (2, 2))
            os.utime(untitled / "events.jsonl", (1, 1))
            sessions = session_tui.local_sessions(root)
        self.assertEqual([(item.project, item.title) for item in sessions],
                         [("app", "Review login"), ("other", "Fix the login")])
        self.assertFalse(any(item.warning for item in sessions))

    def test_unsupported_metadata_and_invalid_log_are_reported(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            session = root / "broken"
            session.mkdir()
            (session / "workspace.yaml").write_text("name: |\n  Multi-line\ncwd: /work/app\n")
            (session / "events.jsonl").write_text("{invalid\n")
            item = session_tui.local_sessions(root)[0]
        self.assertEqual(item.project, "app")
        self.assertEqual(item.title, "[no user request]")
        self.assertIn("unsupported", item.warning)
        self.assertIn("invalid at line 1", item.warning)

    def test_picker_displays_session_context(self):
        class Screen:
            def __init__(self):
                self.lines = []

            def keypad(self, _enabled):
                pass

            def timeout(self, _delay):
                pass

            def erase(self):
                pass

            def getmaxyx(self):
                return 10, 100

            def addnstr(self, y, x, text, count, attr):
                self.lines.append(text[:count])

            def refresh(self):
                pass

            def getch(self):
                return 10

        screen = Screen()
        item = session_tui.Session(Path("/sessions/12345678-abcd/events.jsonl"), 0,
                                   "Review login", "my-app")
        with patch.object(session_tui.curses, "curs_set"), \
             patch.object(session_tui, "local_sessions", return_value=[item]):
            selected = session_tui.choose_session(screen, Path("/sessions"), {})
        self.assertEqual(selected, item.path)
        self.assertTrue(screen.lines[0].startswith("Sessions"))
        self.assertEqual(screen.lines[1], "─" * 100)
        self.assertTrue(any("12345678" in line and "my-app" in line and "Review login" in line
                            for line in screen.lines))

    def test_narrow_breadcrumb_preserves_the_open_action(self):
        screen = Mock()
        screen.getmaxyx.return_value = (10, 22)
        session_tui.draw_breadcrumb(screen, ("Sessions", "Workspace", "Input 3", "Run tests"))
        header, divider = screen.addnstr.call_args_list
        self.assertTrue(header.args[2].endswith("Input 3 › Run tests"))
        self.assertEqual(divider.args, (1, 0, "─" * 22, 22, 0))

    def test_picker_preview_uses_only_spare_cells_after_title_and_child_count(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            for name in ("parent", "child"):
                folder = root / name
                folder.mkdir()
                (folder / "events.jsonl").write_text(json.dumps(event(
                    "user.message", 0, content="/Review 界界 Example with extra details")))
            metadata = root / "parent/workspace.yaml"
            metadata.write_text("name: Inspect\n")
            cache = {}

            def parent_row(width):
                sessions = session_tui.local_sessions(root, cache)
                for session in sessions:
                    session.links_current = True
                    if session.path.parent.name == "parent":
                        session.child_ids = {"child"}
                screen = Mock()
                screen.getmaxyx.return_value = (12, width)
                screen.getch.return_value = ord("q")
                session_tui.choose_session(screen, root, cache)
                row, = [c.args[2] for c in screen.addnstr.call_args_list if c.args[0] == 3]
                self.assertLess(session_tui.cell_width(row), width)
                return row

            self.assertIn('Inspect ("/Review 界界 Example with extra details") · 1 child',
                          parent_row(125))
            self.assertRegex(parent_row(89), r'Inspect \("/Review 界[^"]*…"\) · 1 child$')
            self.assertTrue(parent_row(73).endswith("Inspect · 1 child"))
            metadata.write_text("name: /REVIEW 界界 Example with extra details\n")
            self.assertNotIn(' ("', parent_row(125))
            metadata.unlink()
            self.assertTrue(parent_row(125).endswith("/Review 界界 Example with extra details · 1 child"))

    def test_picker_searches_id_title_and_first_request_only(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            session = root / "12345678-abcd"
            session.mkdir()
            (session / "workspace.yaml").write_text("name: Named session\n")
            path = session / "events.jsonl"
            records = [event("user.message", 0, content="First request"),
                       event("assistant.message", 1, content="private phrase"),
                       event("tool.execution_complete", 2, result={"content": "private phrase"}),
                       event("user.message", 3, content="<system_reminder>private phrase"),
                       event("user.message", 4, content="Check historical filters")]
            path.write_text("".join(json.dumps(r) + "\n" for r in records))
            cache = {}
            item, = session_tui.local_sessions(root, cache)
            self.assertTrue(item.matches("8-abc"))
            self.assertTrue(item.matches("named"))
            self.assertFalse(item.matches("private phrase"))
            screen = Mock()
            screen.getmaxyx.return_value = (12, 100)
            screen.getch.side_effect = [ord("/"), 10, ord("/"), 10]
            search = session_tui.PickerFilter()
            job = Future()
            job.set_result(session_tui.picker_index(path, Event()))
            with patch.object(session_tui, "ThreadPoolExecutor") as pool, \
                 patch.object(session_tui, "prompt", side_effect=["HISTORICAL", "FIRST request"]):
                pool.return_value.submit.return_value = job
                self.assertEqual(session_tui.choose_session(screen, root, cache, search=search), path)
                pool.return_value.submit.assert_called_once()
            self.assertFalse(item.matches("private phrase"))
            self.assertEqual(search.query, "FIRST request")
            displayed = [call.args[2] for call in screen.addnstr.call_args_list]
            self.assertTrue(any("0/1" in line for line in displayed))
            self.assertTrue(any("1/1" in line for line in displayed))
            with path.open("a") as stream:
                stream.write(json.dumps(event("user.message", 5, content="Another request")) + "\n")
            refreshed, = session_tui.local_sessions(root, cache)
            self.assertFalse(refreshed.links_current)
            self.assertFalse(refreshed.matches("another request"))

    def test_picker_can_open_id_match_while_other_logs_are_still_pending(self):
        chosen = session_tui.Session(Path("/sessions/abcd/events.jsonl"), 1, "Named", "app")
        other = session_tui.Session(Path("/sessions/other/events.jsonl"), 2, "Other", "app")
        screen = Mock()
        screen.getmaxyx.return_value = (15, 120)
        screen.getch.side_effect = [10]
        with patch.object(session_tui, "local_sessions", return_value=[other, chosen]), \
             patch.object(session_tui, "ThreadPoolExecutor") as pool:
            pool.return_value.submit.return_value = Future()
            picked = session_tui.choose_session(screen, Path("/sessions"), {},
                                                search=session_tui.PickerFilter("abcd"))
        self.assertEqual(picked, chosen.path)
        self.assertIn("Linking sessions", screen.addnstr.call_args_list[0].args[2])

    def test_picker_nests_only_linked_sessions_and_reveals_child_match(self):
        uid = "12345678-1111-2222-3333-444444444444"
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            for name in ("parent", uid, "unrelated"):
                folder = root / name
                folder.mkdir()
                (folder / "workspace.yaml").write_text(f"cwd: /work/{name}\n")
                (folder / "events.jsonl").write_text(json.dumps(event("user.message", 0,
                                                                      content="Same prompt")) + "\n")
            parent = root / "parent/events.jsonl"
            with parent.open("a") as stream:
                for record in (
                    event("tool.execution_start", 1, toolName="bash", toolCallId="launch",
                          arguments={"command": "copilot -p hello"}),
                    event("tool.execution_complete", 2, toolCallId="launch", result={
                        "content": f"Resume  copilot --resume={uid}\n<shellId: 7 completed with exit code 0>"}),
                ):
                    stream.write(json.dumps(record) + "\n")
            cache = {}
            catalog = session_tui.local_sessions(root, cache)
            for session in catalog:
                session.child_ids, error = session_tui.picker_index(session.path, Event())
                self.assertFalse(error)
                session.links_current = True
            state = session_tui.PickerFilter()
            rows, owners, _ = session_tui.picker_tree(catalog, state, None)
            self.assertEqual(owners, {uid: "parent"})
            self.assertEqual({row[0].path.parent.name for row in rows}, {"parent", "unrelated"})
            screen = Mock()
            screen.getmaxyx.return_value = (20, 120)
            screen.getch.side_effect = [session_tui.curses.KEY_RIGHT, session_tui.curses.KEY_RIGHT,
                                        session_tui.curses.KEY_LEFT, session_tui.curses.KEY_LEFT,
                                        ord("/"), 10]
            with patch.object(session_tui, "prompt", return_value=uid.upper()):
                self.assertEqual(session_tui.choose_session(screen, root, cache, parent, state),
                                 root / uid / "events.jsonl")
            self.assertFalse(state.expanded)
            self.assertTrue(any("└─" in c.args[2] and "Same prompt" in c.args[2]
                                for c in screen.addnstr.call_args_list))
            with parent.open("a") as stream:
                stream.write(json.dumps(event("user.message", 3, content="Next")) + "\n")
            refreshed = session_tui.local_sessions(root, cache)
            self.assertFalse(next(s for s in refreshed if s.path == parent).links_current)
            self.assertEqual(session_tui.picker_tree(refreshed, state, None)[1], owners)

    def test_search_prompt_accepts_a_full_session_id_on_a_narrow_terminal(self):
        screen = Mock()
        screen.getmaxyx.return_value = (10, 25)
        uid = "43bd782f-d262-476b-a5ac-9b8ebaf297f0"
        screen.get_wch.side_effect = [*uid, "x", "\x7f", "\n"]
        self.assertEqual(session_tui.prompt(screen, "Search (empty clears): "), uid)
        self.assertIn(uid[-10:], screen.addnstr.call_args.args[2])

    def test_relative_times_and_future_clock_skew(self):
        self.assertEqual(session_tui.relative_time(100, 100), "just now")
        self.assertEqual(session_tui.relative_time(98, 100), "2 seconds ago")
        self.assertEqual(session_tui.relative_time(40, 100), "1 minute ago")
        self.assertEqual(session_tui.relative_time(100, 7300), "2 hours ago")
        self.assertEqual(session_tui.relative_time(102, 100), "in 2 seconds")

    def test_cache_refreshes_for_log_and_metadata_changes(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            session = root / "example"
            session.mkdir()
            workspace = session / "workspace.yaml"
            events = session / "events.jsonl"
            workspace.write_text("cwd: /work/app\n")
            events.write_text(json.dumps(event("user.message", 0, content="First")) + "\n")
            cache = {}
            with patch.object(session_tui, "first_request", wraps=session_tui.first_request) as first:
                self.assertEqual(session_tui.local_sessions(root, cache)[0].title, "First")
                session_tui.local_sessions(root, cache)
                self.assertEqual(first.call_count, 1)
                with events.open("a") as stream:
                    stream.write(json.dumps(event("user.message", 1, content="Next")) + "\n")
                session_tui.local_sessions(root, cache)
                self.assertEqual(first.call_count, 2)
                workspace.write_text("cwd: /work/app\nname: Updated title\n")
                self.assertEqual(session_tui.local_sessions(root, cache)[0].title, "Updated title")
                events.unlink()
                self.assertEqual(session_tui.local_sessions(root, cache), [])
                self.assertFalse(cache)

    def test_refresh_keeps_selection_when_sessions_reorder(self):
        class Screen:
            def __init__(self):
                self.keys = iter((session_tui.curses.KEY_DOWN, -1, 10))

            def keypad(self, _enabled):
                pass

            def timeout(self, _delay):
                pass

            def erase(self):
                pass

            def getmaxyx(self):
                return 10, 100

            def addnstr(self, *_args):
                pass

            def refresh(self):
                pass

            def getch(self):
                return next(self.keys)

        one = session_tui.Session(Path("/sessions/one/events.jsonl"), 2, "One", "app")
        two = session_tui.Session(Path("/sessions/two/events.jsonl"), 1, "Two", "app")
        with patch.object(session_tui.curses, "curs_set"), \
             patch.object(session_tui.time, "monotonic", side_effect=[0, 0, 1, 3, 3]), \
             patch.object(session_tui, "local_sessions", side_effect=[[one, two], [two, one], [two, one]]):
            selected = session_tui.choose_session(Screen(), Path("/sessions"), {})
        self.assertEqual(selected, two.path)

    def test_quitting_session_returns_to_picker_and_keeps_selection(self):
        class Screen:
            def timeout(self, _delay):
                pass

        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "events.jsonl"
            path.write_text(json.dumps(event("user.message", 0, content="Task")) + "\n")
            with patch.object(session_tui, "choose_session", side_effect=[path, None]) as picker, \
                 patch.object(session_tui, "browse") as browser:
                session_tui.run_app(Screen())
        self.assertEqual(browser.call_count, 1)
        self.assertEqual(picker.call_count, 2)
        self.assertIsNone(picker.call_args_list[0].args[3])
        self.assertEqual(picker.call_args_list[1].args[3], path)


class LiveSessionTests(unittest.TestCase):
    def test_child_session_stays_with_launch_after_steering_and_later_shell_read(self):
        uid = "12345678-1111-2222-3333-444444444444"
        def result(text):
            return {"content": text}
        inputs, _ = parse(
            event("user.message", 0, content="Implement", messageId="original", interactionId="shared"),
            event("user.message", 1, content="Status?", messageId="steer", interactionId="shared"),
            event("assistant.turn_start", 2, interactionId="shared"),
            event("assistant.message", 2, originatingMessageId="original",
                  toolRequests=[{"toolCallId": "start"}]),
            event("tool.execution_start", 3, toolName="bash", toolCallId="start",
                  arguments={"command": "cd repo && copilot --name check -p review"}),
            event("tool.execution_complete", 4, toolCallId="start",
                  result=result("<command started in background with shellId: 7>")),
            event("tool.execution_start", 5, toolName="read_bash", toolCallId="poll",
                  arguments={"shellId": "7"}),
            event("tool.execution_complete", 6, toolCallId="poll", result=result(
                f"Resume     copilot --resume={uid}\n<shellId: 7 completed with exit code 0>")),
        )
        self.assertEqual(inputs[1].children, [])
        launch, = inputs[0].children
        self.assertEqual((launch.session, launch.line, launch.exited), (uid, 5, True))
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "parent/events.jsonl"
            child_path = path.parent.parent / uid / "events.jsonl"
            child_path.parent.mkdir()
            records = [event("session.start", 2, sessionId=uid),
                       event("session.usage_record", 3, usage={"model": "reviewer", "inputTokens": 12}),
                       event("skill.invoked_ref", 4, name="review"),
                       event("tool.execution_start", 5, toolName="view")]
            child_path.write_text("".join(json.dumps(r) + "\n" for r in records))
            cache = {}
            child = session_tui.child_row(path, launch, cache)
            self.assertIsNone(child.elapsed())
            self.assertIn("End not recorded · Observed for 0m 03s", session_tui.reviewer_title(child))
            with child_path.open("a") as stream:
                statement = "**No blockers.**\n" + ("Additional evidence. " * 15) + "Final detail."
                stream.write(json.dumps(event("assistant.message", 6, phase="final_answer", content=statement)) + "\n")
                stream.write(json.dumps(event("session.shutdown", 7)) + "\n")
            child = session_tui.child_row(path, launch, cache)
            self.assertEqual((child.elapsed(), child.total("inputTokens"), child.skills, [c.name for c in child.tools]),
                             (5, 12, ["review"], ["view"]))
            self.assertIsNone(inputs[0].total("inputTokens"))
            screen = Mock()
            screen.getmaxyx.return_value = (24, 150)
            right, left = session_tui.curses.KEY_RIGHT, session_tui.curses.KEY_LEFT
            keys = iter((right, right, right, right, left,
                         *([ord("j")] * 5), 10, 10, 9, session_tui.curses.KEY_RIGHT,
                         left, left, left, left, left))
            frames = []
            def next_key():
                self.assertEqual(screen.addnstr.call_args.args[0], 23)
                frames.append([call.args[2] for call in screen.addnstr.call_args_list])
                screen.addnstr.reset_mock()
                return next(keys)
            screen.getch.side_effect = next_key
            with patch.object(session_tui, "refresh_snapshot", return_value=(None, "")), \
                 patch.object(session_tui.curses, "curs_set"):
                session_tui.browse(screen, inputs, {}, path, None)
            self.assertTrue(any("▸  Implement · 1 child" in row for row in frames[0]))
            self.assertTrue(any("▾  Implement · 1 child" in row for row in frames[1]))
            self.assertTrue(any("└─ check (12345678)" in row for row in frames[1]))
            self.assertTrue(any("▸  Implement" in row for row in frames[-1]))
            self.assertIn("  check   Completed · 0m 05s", frames[3])
            self.assertEqual(frames[3][0], "Implement › check (12345678)")
            self.assertEqual(frames[0][0], frames[1][0])
            self.assertIn("› ▸ Child reported: No blockers.", frames[3])
            self.assertIn("Right conclusion", frames[3][-1])
            self.assertFalse(any(uid in row for row in frames[3]))
            self.assertTrue(any("Final detail." in row for row in frames[4]))
            self.assertTrue(any(uid in row for row in frames[11]))
            self.assertTrue(any("L4: No completion" in row for row in frames[14]))
            self.assertEqual(frames[13], frames[15])
            self.assertTrue(any(row.startswith("› ?   L4") and "No completion" in row and "view" in row
                                and "File read" in row for row in frames[13]))
            self.assertIn("Right evidence", frames[13][-1])
            self.assertFalse(any("check (12345678)" in row for row in frames[-1]))

    def test_narrow_detail_footer_identifies_the_selected_action_and_back_key(self):
        for action, compact in (("Right conclusion", "report"), ("Right details", "details"),
                                ("Right evidence", "info"), ("Right expand", "open")):
            hint = session_tui.detail_footer(15, action, True)
            self.assertIn(compact, hint)
            self.assertIn("b", hint)
            self.assertLessEqual(session_tui.cell_width(hint), 15)

    def test_listing_shows_collapsed_and_individual_reviewer_status(self):
        uid = "12345678-1234-1234-1234-123456789012"
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            parent = session_tui.Input(1, "Review changes", None, None)
            parent.children = [session_tui.Launch(2, "first", session=uid),
                               session_tui.Launch(3, "missing", session=uid[::-1])]
            parent.tools.append(session_tui.ReviewCall(4, "view", "Waiting", None))
            (root / uid).mkdir()
            records = [event("session.start", 1, sessionId=uid),
                       event("tool.execution_start", 2, toolName="view", toolCallId="f"),
                       event("tool.execution_complete", 3, toolCallId="f", success=False)]
            (root / uid / "events.jsonl").write_text("".join(json.dumps(r) + "\n" for r in records))
            screen = Mock()
            screen.getmaxyx.return_value = (18, 180)
            screen.getch.side_effect = [session_tui.curses.KEY_RIGHT, ord("j"), ord("j"), ord("q")]
            frames = []
            def capture():
                frames.append({c.args[0]: c.args[2] for c in screen.addnstr.call_args_list})
                screen.addnstr.reset_mock()
            screen.refresh.side_effect = capture
            with patch.object(session_tui, "refresh_snapshot", return_value=(None, "")):
                session_tui.browse(screen, [parent], {}, root / "parent/events.jsonl", None)
            self.assertIn("! ▸  Review changes", frames[0][4])
            self.assertIn("1 unmatched call in this input", frames[0][17])
            self.assertIn("1 warning in children", frames[0][17])
            self.assertIn("1 child log unavailable", frames[0][17])
            self.assertIn("! ├─ first", frames[1][5])
            self.assertIn("? └─ missing", frames[1][6])
            self.assertIn("1 warning in this child", frames[2][17])
            self.assertNotIn("warning", frames[3][17])
            self.assertIn("1 child log unavailable", frames[3][17])
            frames.clear()
            screen.getmaxyx.return_value = (18, 45)
            screen.getch.side_effect = [ord("q")]
            with patch.object(session_tui, "refresh_snapshot", return_value=(None, "")):
                session_tui.browse(screen, [parent], {}, root / "parent/events.jsonl", None)
            self.assertIn("!1 ?1 children", frames[0][17])
            self.assertIn("?1 input", frames[0][17])
            self.assertIn("Right expand", frames[0][17])

    def test_session_mentions_and_resume_commands_are_not_launches(self):
        for cmd in ('echo "copilot -p hello"', 'copilot --resume=abc -p hi', 'cat events.jsonl'):
            self.assertIsNone(session_tui.reviewer_launch(cmd, 3))

    def test_review_calls_match_out_of_order_and_link_saved_output(self):
        child = session_tui.Child(1, "review", None, None)
        records = [
            event("session.start", 0, sessionId="", context={"cwd": "/work"}),
            event("tool.execution_start", 1, toolName="bash", toolCallId="a", turnId="1",
                  arguments=json.dumps({"description": "Check the diff", "command": "private command"})),
            event("tool.execution_start", 2, toolName="view", toolCallId="b", turnId="1",
                  arguments={"path": "/work/schema.ts", "view_range": [12, 42]}),
            event("tool.execution_complete", 3, toolCallId="b", success=False,
                  result={"content": "Path /work/schema.ts does not exist."}),
            event("tool.execution_complete", 4, toolCallId="a", success=True, result={
                "content": "Output too large to read at once (25 KB). Saved to: /tmp/saved\n\npreview"}),
            event("tool.execution_start", 5, toolName="view", turnId="2", arguments={"path": "/tmp/saved"}),
            event("tool.execution_start", 6, toolName="bash", turnId="2", toolCallId="c"),
            event("tool.execution_complete", 7, toolCallId="c", success=True,
                  result={"content": "private output\n<shellId: 7 completed with exit code 1>"}),
            event("assistant.message", 8, content="No blockers.", phase="final_answer"),
        ]
        for i, record in enumerate(records, 1):
            child.observe(record["type"], record["data"], session_tui.timestamp(record["timestamp"]), i)
        self.assertEqual([len(calls) for calls in child.turns.values()], [2, 2])
        self.assertEqual(child.tools[0].display(), "L2–L5  bash  Check the diff · Output saved · 3.0s")
        self.assertEqual(child.tools[2].label, "Saved output from L2")
        self.assertEqual((child.conclusion_line, child.conclusion), (9, "No blockers."))
        summary = "\n".join(c.display() for c in child.tools)
        for expected in ("schema.ts:12–42", "File not found", "Check result (1)"):
            self.assertIn(expected, summary)
        self.assertNotIn("private", summary)

    def test_child_groups_calls_by_turn_boundaries_without_turn_ids(self):
        child = session_tui.Child(1, "review", None, None, session="test")
        for line, kind in enumerate(("session.start", "assistant.turn_start", "tool.execution_start",
                                     "tool.execution_start", "assistant.turn_end",
                                     "assistant.turn_start", "tool.execution_start"), 1):
            child.observe(kind, {"sessionId": "test"}, None, line)
        self.assertEqual([[call.line for call in group] for group in child.turns.values()],
                         [[3, 4], [7]])

    def test_expanded_calls_share_columns_when_a_wide_path_wraps(self):
        a = session_tui.ReviewCall(4, "bash", "Check", None, 7, 0.1, "tool completed, exit 0")
        b = session_tui.ReviewCall(100, "view", "schema/界" * 10, None, 101, 12.4,
                                   "tool failed: file not found", True)
        layout = session_tui.call_layout([a, b], 68)
        first, = session_tui.call_rows(a.fields(), " ", layout, 68)
        failed, *continuations = session_tui.call_rows(b.fields(), "!", layout, 68, parent_line=4)
        self.assertTrue(failed.startswith("! "))
        self.assertNotIn("L100", failed)
        self.assertEqual(failed.index("view"), first.index("bash") + 2)
        self.assertEqual(first.index("✓"), session_tui.cell_width(failed.split("File not found")[0]))
        self.assertEqual(first.index("0.1s") + 4, session_tui.cell_width(failed))
        self.assertTrue(continuations)
        for line in continuations:
            self.assertEqual(len(line) - len(line.lstrip()), first.index("Check"))
            self.assertEqual(session_tui.cell_width(line), 68)
        compact = session_tui.call_rows(b.fields(), "!", None, 25, parent_line=4)
        self.assertGreater(len(compact), 1)
        self.assertTrue(all(line[:compact[0].index("view")].isspace() for line in compact[1:]))

    def test_partial_append_keeps_snapshot_and_retries_after_completion(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "events.jsonl"
            path.write_text(json.dumps(event("user.message", 0, content="Task")) + "\n")
            inputs, _, signature = session_tui.session_snapshot(path)
            self.assertEqual(inputs[0].text, "Task")
            with path.open("a") as stream:
                stream.write('{"type":')
            updated, warning = session_tui.refresh_snapshot(path, signature)
            self.assertIsNone(updated)
            self.assertIn("last valid snapshot", warning)
            with path.open("a") as stream:
                stream.write('"other","data":{}}\n')
            updated, warning = session_tui.refresh_snapshot(path, signature)
            self.assertEqual(updated[0][0].text, "Task")
            self.assertEqual(warning, "")

    def test_refresh_preserves_selected_input_when_sort_order_changes(self):
        class Screen:
            def __init__(self, path):
                self.path = path
                self.keys = iter((ord("r"), session_tui.curses.KEY_DOWN, -1, ord("q")))
                self.frame = []
                self.frames = []

            def keypad(self, _enabled):
                pass

            def timeout(self, _delay):
                pass

            def erase(self):
                self.frame = []

            def getmaxyx(self):
                return 12, 100

            def addnstr(self, y, x, text, count, attr):
                if attr == session_tui.curses.A_REVERSE:
                    self.frame.append(text[:count])

            def refresh(self):
                self.frames.append(list(self.frame))

            def getch(self):
                key = next(self.keys)
                if key == -1:
                    with self.path.open("a") as stream:
                        for second in (8, 9):
                            stream.write(json.dumps(event(
                                "session.usage_record", second,
                                usage={"model": "m", "inputTokens": 1, "outputTokens": 1},
                            )) + "\n")
                return key

        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "events.jsonl"
            events = (
                event("user.message", 0, content="First", interactionId="a"),
                event("assistant.turn_start", 1, interactionId="a"),
                event("session.usage_record", 2, usage={"model": "m", "inputTokens": 1, "outputTokens": 1}),
                event("session.usage_record", 3, usage={"model": "m", "inputTokens": 1, "outputTokens": 1}),
                event("assistant.turn_end", 4),
                event("user.message", 5, content="Second", interactionId="b"),
                event("assistant.turn_start", 6, interactionId="b"),
                event("session.usage_record", 7, usage={"model": "m", "inputTokens": 1, "outputTokens": 1}),
            )
            path.write_text("".join(json.dumps(item) + "\n" for item in events))
            inputs, unassigned, signature = session_tui.session_snapshot(path)
            screen = Screen(path)
            with patch.object(session_tui.curses, "curs_set"):
                session_tui.browse(screen, inputs, unassigned, path, signature)
        self.assertIn("Second", screen.frames[-1][0])
        self.assertTrue(screen.frames[-1][0].startswith("1 "))


if __name__ == "__main__":
    unittest.main()
