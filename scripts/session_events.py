"""Read-only, line-addressable inventory of a Copilot CLI JSONL event stream."""

import argparse
from collections import Counter
import io
import json
from pathlib import Path
import re
import shlex
import sys

import session_tui


def excerpt(value, limit=500):
    if not isinstance(value, str):
        return ""
    text = " ".join(value.split())
    return text if len(text) <= limit else text[:limit] + "..."


MILESTONES = {
    "session.model_change": ("previousModel", "newModel", "reasoningEffort", "source"),
    "session.auto_mode_resolved": ("autoTier", "chosenModel", "fallback"),
    "session.mode_changed": ("previousMode", "newMode"),
    "session.compaction_complete": ("success", "messagesRemoved", "trigger"),
    "session.context_changed": ("branch", "headCommit"),
    "abort": (),
    "skill.invoked": ("name", "model", "source", "trigger"),
    "skill.invoked_ref": ("name", "model", "source", "trigger"),
}


def review(stream, mode, bounds):
    events, tools, usage = Counter(), Counter(), Counter()
    milestones, snapshots, rows = [], [], []
    pending = {}
    first = last = None
    for line, raw in enumerate(stream, 1):
        try:
            event = json.loads(raw)
            kind, data = event["type"], event["data"]
            if not isinstance(kind, str) or not isinstance(data, dict):
                raise ValueError("invalid event fields")
        except (ValueError, KeyError, TypeError) as err:
            raise ValueError(f"line {line}: invalid JSONL event ({type(err).__name__})") from err
        stamp = event.get("timestamp")
        base = {"line": line, "time": stamp, "type": kind}
        if not events:
            first = stamp
        last = stamp
        events[kind] += 1
        row = None
        if kind in MILESTONES:
            row = {**base, **{k: data[k] for k in MILESTONES[kind] if k in data}}
            milestones.append(row)
        elif kind == "session.tool_baseline":
            names = [tool["name"] for tool in data.get("tools", []) if "name" in tool]
            snapshots.append({**base, "count": len(names), **(
                {"tools": names} if mode == "available" else {}
            )})
        elif kind == "session.usage_record":
            record = data.get("usage", {})
            usage[record.get("model"), record.get("reasoningEffort")] += 1
        elif kind == "tool.execution_start":
            name, call = data.get("toolName", "unknown"), data.get("toolCallId")
            tools[name] += 1
            row = {**base, "tool": name, "call": call}
            if call:
                pending[call] = row
            args = data.get("arguments")
            if isinstance(args, dict):
                row["purpose"] = excerpt(args.get("description") or args.get("agent_type"), 160)
        elif kind == "tool.execution_complete":
            call = data.get("toolCallId")
            start = pending.pop(call, {})
            row = {**base, "tool": start.get("tool"), "start_line": start.get("line"),
                   "call": call, "success": data.get("success")}
        elif kind in ("user.message", "assistant.message", "session.task_complete"):
            text = excerpt(data.get("summary" if kind == "session.task_complete" else "content"))
            if text and not text.startswith(("<system_reminder>", "<system_notification>")):
                row = {**base, "text": text}
        if row and (not bounds or bounds[0] <= line <= bounds[1]):
            if mode == "activity" or (mode == "timeline" and not kind.startswith("tool.")):
                rows.append(row)
    if not events:
        raise ValueError("empty event log")
    if mode in ("activity", "timeline"):
        return rows
    if mode == "available":
        return snapshots
    return {"first": first, "last": last, "event_count": sum(events.values()),
            "event_types": events, "tool_starts": tools, "unmatched_starts": list(pending.values()),
            "tool_snapshots": snapshots, "model_usage": [
                {"model": m, "effort": e, "records": n} for (m, e), n in usage.items()
            ], "milestones": milestones}


def independent_activity(events):
    """Collect calls and direct CLI links without relying on turn attribution."""
    item = session_tui.Input(0, "", None, None)
    calls, launches, launch_calls, launch_shells = {}, {}, {}, {}
    artifacts = {}
    cwd = ""
    for line, kind, data, when in events:
        if kind == "session.start" and isinstance(data.get("context"), dict):
            cwd = session_tui.safe_text(data["context"].get("cwd"))
        elif kind == "tool.execution_start":
            name, call_id = data.get("toolName"), data.get("toolCallId")
            args = session_tui.call_args(data.get("arguments"))
            call = item.start_call(data, line, when, cwd, artifacts)
            if isinstance(call_id, str) and call_id and call_id not in calls:
                calls[call_id] = call
            if name == "bash":
                launch = session_tui.reviewer_launch(args.get("command"), line)
                if launch:
                    launches[line] = launch
                    if isinstance(call_id, str) and call_id:
                        launch_calls[call_id] = launch
            elif (name == "read_bash" and isinstance(call_id, str)
                  and str(args.get("shellId")) in launch_shells):
                launch_calls[call_id] = launch_shells[str(args["shellId"])]
        elif kind == "tool.execution_complete":
            call_id = data.get("toolCallId")
            call = calls.pop(call_id, None) if isinstance(call_id, str) else None
            if call:
                call.complete(data, line, when, artifacts)
            launch = launch_calls.pop(call_id, None) if isinstance(call_id, str) else None
            result = data.get("result")
            output = result.get("content") if isinstance(result, dict) else None
            if launch and isinstance(output, str):
                footer = output.rstrip().split("\n")[-1]
                shell = re.fullmatch(
                    r"<(?:command (?:started in background )?with shellId: |shellId: )"
                    r"([\w.-]+)(?: [^<>]*)?>", footer)
                if not shell:
                    shell = re.match(r"<command with shellId: ([\w.-]+) is still running", footer)
                if shell:
                    launch_shells[shell[1]] = launch
                    if "completed with exit code" in footer:
                        launch.exited = True
                        ids = re.findall(rf"^Resume\s+copilot --resume=({session_tui.SESSION_ID})(?:\s|$)",
                                         output, re.M)
                        if len(set(ids)) == 1 and (not launch.session or launch.session == ids[0]):
                            launch.session = ids[0]
    return item.tools, launches


def evidence(path):
    """Inventory observations from the requested log and reliably linked children."""
    sessions, links, coverage = [], [], []
    pending = [path]
    visited = set()
    while pending:
        log = pending.pop()
        identity = str(log.resolve())
        if identity in visited:
            continue
        visited.add(identity)
        try:
            with log.open(encoding="utf-8") as stream:
                content = stream.read()
            inputs, unassigned = session_tui.read_session(io.StringIO(content))
            events = list(session_tui.log_events(io.StringIO(content)))
        except (OSError, ValueError) as err:
            if log == path:
                raise
            coverage.append({"log": str(log), "issue": f"Log unavailable: {err}"})
            continue

        session_id = (events[0][2].get("sessionId")
                      if events[0][1] == "session.start" else None)
        observations = []
        linked_lines = set()
        shells = {}
        tool_starts = {}
        fallback_calls, launches = independent_activity(events)
        attributed = [call for item in inputs for call in item.tools]
        attributed_lines = {call.line for call in attributed}
        calls = attributed + [call for call in fallback_calls if call.line not in attributed_lines]
        for call in calls:
            if call.flagged or call.end_line is None or call.retry_line:
                observation = {
                    "start_line": call.line, "end_line": call.end_line,
                    "tool": call.name, "target": call.label,
                    "status": ("matching_retry" if call.retry_line else
                               "no_completion" if call.end_line is None else "needs_context"),
                }
                if call.issue:
                    observation["issue"] = call.issue
                if call.retry_line:
                    observation["retry_line"] = call.retry_line
                observations.append(observation)
        for item in inputs:
            for launch in item.children:
                launches[launch.line] = launch
        for launch in launches.values():
            if launch.session:
                linked_lines.add(launch.line)
                child = session_tui.child_row(log, launch, {})
                child_log = log.parent.parent / launch.session / "events.jsonl"
                links.append({"parent": session_id, "line": launch.line,
                              "child": launch.session, "log": str(child_log)})
                if child.log_unavailable:
                    coverage.append({"session": session_id, "line": launch.line,
                                     "child": launch.session, "issue": "Linked child log unavailable or invalid"})
                else:
                    pending.append(child_log)

        for line, kind, data, _ in events:
            if (kind == "tool.execution_start" and data.get("toolName") in ("bash", "read_bash")
                    and isinstance(data.get("toolCallId"), str)):
                tool_starts[data.get("toolCallId")] = line
            if kind == "tool.execution_complete":
                result = data.get("result")
                output = result.get("content") if isinstance(result, dict) else None
                call_id = data.get("toolCallId")
                start_line = tool_starts.get(call_id) if isinstance(call_id, str) else None
                if start_line is not None and isinstance(output, str):
                    started = re.search(
                        r"<(?:command started in background with shellId: |command with shellId: )"
                        r"([\w.-]+)(?: is still running[^<>]*)?>", output)
                    completed = re.search(r"<shellId: ([\w.-]+) completed with exit code -?\d+>", output)
                    if started:
                        shells.setdefault(started[1], start_line)
                    if completed:
                        shells.pop(completed[1], None)
            if kind != "tool.execution_start":
                continue
            name = data.get("toolName")
            args = session_tui.call_args(data.get("arguments"))
            if name == "bash" and isinstance(args.get("command"), str):
                try:
                    lexer = shlex.shlex(args["command"], posix=True, punctuation_chars=";&|()")
                    lexer.whitespace_split = True
                    tokens = list(lexer)
                except ValueError:
                    tokens = []
                    if "copilot" in args["command"]:
                        coverage.append({"session": session_id, "line": line,
                                         "issue": "Cannot parse possible Copilot launch"})
                count = sum(Path(token).name == "copilot" for token in tokens)
                references = len(re.findall(r"(?<![\w.-])copilot(?![\w.-])", args["command"]))
                if references > count:
                    coverage.append({"session": session_id, "line": line,
                                     "issue": "Copilot reference inside command text: inspect launch coverage"})
                if count > 1:
                    coverage.append({"session": session_id, "line": line,
                                     "issue": "Multiple Copilot tokens in command: inspect launch coverage"})
                elif count and line not in launches:
                    coverage.append({"session": session_id, "line": line,
                                     "issue": "Possible Copilot launch uses an unsupported command form"})
            if name == "bash" and line in launches:
                if line not in linked_lines:
                    coverage.append({"session": session_id, "line": line,
                                     "issue": "Copilot launch has no verified child session link"})
            elif name == "task":
                coverage.append({"session": session_id, "line": line,
                                 "issue": "Subagent delegation: inspect its recorded result and any explicitly linked log"})
        for shell, line in shells.items():
            observations.append({"start_line": line, "tool": "shell",
                                 "target": shell, "status": "background_no_completion"})
        if unassigned:
            coverage.append({"session": session_id, "issue": "Unassigned events",
                             "counts": dict(unassigned)})
        sessions.append({"session": session_id, "log": str(log),
                         "observations": observations})
    return {"sessions": sessions, "links": links, "coverage": coverage}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("log", type=Path)
    group = parser.add_mutually_exclusive_group()
    for mode in ("timeline", "activity", "available", "evidence"):
        group.add_argument("--" + mode, dest="mode", action="store_const", const=mode)
    parser.add_argument("--lines", nargs=2, type=int, metavar=("START", "END"))
    args = parser.parse_args()
    if args.lines and (args.mode not in ("timeline", "activity")
                       or not 1 <= args.lines[0] <= args.lines[1]):
        parser.error("--lines requires --timeline or --activity and a positive inclusive range")
    path = args.log.expanduser()
    if path.is_dir():
        path /= "events.jsonl"
    try:
        if args.mode == "evidence":
            result = evidence(path)
        else:
            with path.open(encoding="utf-8") as stream:
                result = review(stream, args.mode, args.lines)
    except (OSError, ValueError) as err:
        parser.exit(1, f"{parser.prog}: {err}\n")
    json.dump(result, sys.stdout, indent=2)
    print()


if __name__ == "__main__":
    main()
