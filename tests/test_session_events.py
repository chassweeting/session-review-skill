import json
from pathlib import Path
import sys
import tempfile
import unittest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))
import session_events


def event(kind, **data):
    return {"type": kind, "data": data, "timestamp": "2026-01-01T00:00:00Z"}


def write_log(directory, session, events):
    path = directory / session / "events.jsonl"
    path.parent.mkdir()
    path.write_text("".join(json.dumps(item) + "\n" for item in events), encoding="utf-8")
    return path


class EvidenceTests(unittest.TestCase):
    def test_linked_child_failures_and_matching_retry_are_attributed(self):
        parent = "11111111-1111-1111-1111-111111111111"
        child = "22222222-2222-2222-2222-222222222222"
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            path = write_log(root, parent, [
                event("session.start", sessionId=parent),
                event("user.message", content="Review"),
                event("assistant.turn_start"),
                event("tool.execution_start", toolName="bash", toolCallId="launch",
                      arguments={"command": f"copilot --session-id {child} -p review"}),
                event("tool.execution_complete", toolCallId="launch", success=True,
                      result={"content": "<shellId: s completed with exit code 0>"}),
            ])
            write_log(root, child, [
                event("session.start", sessionId=child),
                event("user.message", content="Review"),
                event("assistant.turn_start"),
                event("tool.execution_start", toolName="skill", toolCallId="a",
                      arguments={"skill": "verification-engineering"}),
                event("tool.execution_complete", toolCallId="a", success=False,
                      result={"content": "Skill not found"}),
                event("tool.execution_start", toolName="skill", toolCallId="b",
                      arguments={"skill": "verification-engineering"}),
                event("tool.execution_complete", toolCallId="b", success=True,
                      result={"content": "loaded"}),
            ])
            result = session_events.evidence(path)
        self.assertEqual(result["links"][0]["child"], child)
        child_report = next(s for s in result["sessions"] if s["session"] == child)
        self.assertEqual(child_report["observations"], [{
            "start_line": 4, "end_line": 5, "tool": "skill",
            "target": "verification-engineering", "status": "matching_retry",
            "issue": "Skill unavailable: verification-engineering", "retry_line": 7,
        }])

    def test_missing_child_and_unlinked_delegation_are_coverage_gaps(self):
        parent = "11111111-1111-1111-1111-111111111111"
        child = "22222222-2222-2222-2222-222222222222"
        with tempfile.TemporaryDirectory() as tmp:
            path = write_log(Path(tmp), parent, [
                event("session.start", sessionId=parent),
                event("user.message", content="Review"),
                event("assistant.turn_start"),
                event("tool.execution_start", toolName="bash", toolCallId="a",
                      arguments={"command": f"copilot --session-id {child} -p review"}),
                event("tool.execution_start", toolName="bash", toolCallId="b",
                      arguments={"command": "copilot -p review"}),
                event("tool.execution_start", toolName="task", toolCallId="c",
                      arguments={"agent_type": "explore"}),
            ])
            result = session_events.evidence(path)
        issues = [item["issue"] for item in result["coverage"]]
        self.assertIn("Linked child log unavailable or invalid", issues)
        self.assertIn("Copilot launch has no verified child session link", issues)
        self.assertIn("Subagent delegation: inspect its recorded result and any explicitly linked log", issues)

    def test_child_without_user_message_includes_calls_and_descendants(self):
        parent = "11111111-1111-1111-1111-111111111111"
        child = "22222222-2222-2222-2222-222222222222"
        grandchild = "33333333-3333-3333-3333-333333333333"
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            path = write_log(root, parent, [
                event("session.start", sessionId=parent),
                event("user.message", content="Review"),
                event("assistant.turn_start"),
                event("tool.execution_start", toolName="bash", toolCallId="a",
                      arguments={"command": f"copilot --session-id {child} -p review"}),
            ])
            write_log(root, child, [
                event("session.start", sessionId=child),
                event("tool.execution_start", toolName="skill", toolCallId="b",
                      arguments={"skill": "verification-engineering"}),
                event("tool.execution_complete", toolCallId="b", success=False,
                      result={"content": "Skill not found"}),
                event("assistant.turn_start", interactionId="unknown"),
                event("tool.execution_start", toolName="bash", toolCallId="c",
                      arguments={"command": f"copilot --session-id {grandchild} -p review"}),
            ])
            write_log(root, grandchild, [event("session.start", sessionId=grandchild)])
            result = session_events.evidence(path)
        report = next(s for s in result["sessions"] if s["session"] == child)
        self.assertEqual(report["observations"][0]["start_line"], 2)
        self.assertEqual(report["observations"][0]["issue"],
                         "Skill unavailable: verification-engineering")
        self.assertIn(grandchild, [s["session"] for s in result["sessions"]])

    def test_unattributed_launch_can_link_via_resume_footer(self):
        parent = "11111111-1111-1111-1111-111111111111"
        child = "22222222-2222-2222-2222-222222222222"
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            path = write_log(root, parent, [
                event("session.start", sessionId=parent),
                event("assistant.turn_start", interactionId="unknown"),
                event("tool.execution_start", toolName="bash", toolCallId="a",
                      arguments={"command": "copilot -p review"}),
                event("tool.execution_complete", toolCallId="a", success=True,
                      result={"content": f"Resume copilot --resume={child}\n"
                                         "<shellId: s completed with exit code 0>"}),
            ])
            write_log(root, child, [event("session.start", sessionId=child)])
            result = session_events.evidence(path)
        self.assertEqual(result["links"][0]["child"], child)
        self.assertIn(child, [s["session"] for s in result["sessions"]])

    def test_multiple_copilot_launches_are_a_coverage_gap(self):
        parent = "11111111-1111-1111-1111-111111111111"
        child = "22222222-2222-2222-2222-222222222222"
        other = "33333333-3333-3333-3333-333333333333"
        with tempfile.TemporaryDirectory() as tmp:
            path = write_log(Path(tmp), parent, [
                event("session.start", sessionId=parent),
                event("user.message", content="Review"),
                event("assistant.turn_start"),
                event("tool.execution_start", toolName="bash", toolCallId="a",
                      arguments={"command": f"copilot --session-id {child} -p review&&"
                                            f"(copilot --session-id {other} -p review)"}),
            ])
            result = session_events.evidence(path)
        self.assertIn("Multiple Copilot tokens in command: inspect launch coverage",
                      [item["issue"] for item in result["coverage"]])

    def test_subshell_only_launch_reports_unsupported_form(self):
        parent = "11111111-1111-1111-1111-111111111111"
        with tempfile.TemporaryDirectory() as tmp:
            path = write_log(Path(tmp), parent, [
                event("session.start", sessionId=parent),
                event("user.message", content="Review"),
                event("assistant.turn_start"),
                event("tool.execution_start", toolName="bash", toolCallId="a",
                      arguments={"command": "(copilot -p review)"}),
            ])
            result = session_events.evidence(path)
        self.assertIn("Possible Copilot launch uses an unsupported command form",
                      [item["issue"] for item in result["coverage"]])

    def test_nested_shell_command_reports_possible_launch(self):
        parent = "11111111-1111-1111-1111-111111111111"
        with tempfile.TemporaryDirectory() as tmp:
            path = write_log(Path(tmp), parent, [
                event("session.start", sessionId=parent),
                event("user.message", content="Review"),
                event("assistant.turn_start"),
                event("tool.execution_start", toolName="bash", toolCallId="a",
                      arguments={"command": "bash -c 'copilot -p review'"}),
            ])
            result = session_events.evidence(path)
        self.assertIn("Copilot reference inside command text: inspect launch coverage",
                      [item["issue"] for item in result["coverage"]])

    def test_background_shell_requires_terminal_result(self):
        parent = "11111111-1111-1111-1111-111111111111"
        with tempfile.TemporaryDirectory() as tmp:
            path = write_log(Path(tmp), parent, [
                event("session.start", sessionId=parent),
                event("user.message", content="Run checks"),
                event("assistant.turn_start"),
                event("tool.execution_start", toolName="bash", toolCallId="a"),
                event("tool.execution_complete", toolCallId="a", success=True,
                      result={"content": "<command started in background with shellId: s>"}),
            ])
            result = session_events.evidence(path)
            with path.open("a", encoding="utf-8") as stream:
                for item in [
                    event("tool.execution_start", toolName="read_bash", toolCallId="b"),
                    event("tool.execution_complete", toolCallId="b", success=True,
                          result={"content": "<shellId: s completed with exit code 0>"}),
                ]:
                    stream.write(json.dumps(item) + "\n")
            finished = session_events.evidence(path)
        observations = result["sessions"][0]["observations"]
        self.assertIn({"start_line": 4, "tool": "shell", "target": "s",
                       "status": "background_no_completion"}, observations)
        self.assertFalse(any(o["status"] == "background_no_completion"
                             for o in finished["sessions"][0]["observations"]))

    def test_failed_checks_are_observations_not_findings(self):
        parent = "11111111-1111-1111-1111-111111111111"
        with tempfile.TemporaryDirectory() as tmp:
            path = write_log(Path(tmp), parent, [
                event("session.start", sessionId=parent),
                event("user.message", content="Test"),
                event("assistant.turn_start"),
                event("tool.execution_start", toolName="bash", toolCallId="a",
                      arguments={"command": "pytest tests/test_feature.py"}),
                event("tool.execution_complete", toolCallId="a", success=True,
                      result={"content": "failed\n<shellId: s completed with exit code 1>"}),
            ])
            result = session_events.evidence(path)
        observation = result["sessions"][0]["observations"][0]
        self.assertEqual(observation["status"], "needs_context")
        self.assertNotIn("issue", observation)

    def test_invalid_parent_log_is_not_an_empty_review(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "events.jsonl"
            path.write_text("{", encoding="utf-8")
            with self.assertRaises(ValueError):
                session_events.evidence(path)


if __name__ == "__main__":
    unittest.main()
