"""Explore a Copilot CLI session locally without executing its contents."""

import argparse
from collections import Counter
from concurrent.futures import ThreadPoolExecutor
import curses
from dataclasses import dataclass, field
from datetime import datetime, timedelta
import json
from pathlib import Path
import re
import shlex
import sys
import textwrap
from threading import Event
import time
import unicodedata


def safe_display(value):
    if not isinstance(value, str):
        return ""
    return "".join(" " if unicodedata.category(char).startswith("C") else char
                   for char in value)


def safe_text(value):
    """Prevent logged control characters from affecting the terminal."""
    return " ".join(safe_display(value).split())


def timestamp(value):
    if not isinstance(value, str):
        return None
    try:
        result = datetime.fromisoformat(value.replace("Z", "+00:00"))
        return result if result.utcoffset() is not None else None
    except ValueError:
        return None


def amount(value):
    return value if isinstance(value, int) and not isinstance(value, bool) and value >= 0 else None


def user_text(data):
    text = safe_text(data.get("content"))
    if (not text or data.get("source") == "memory"
            or text.startswith(("<system_reminder>", "<system_notification>", "<memories>"))):
        return ""
    return text


@dataclass
class Input:
    line: int
    text: str
    start: datetime | None
    interaction: str | None
    models: list = field(default_factory=list)
    skills: list = field(default_factory=list)
    usage: list = field(default_factory=list)
    tools: list = field(default_factory=list)
    events: list = field(default_factory=list)
    warnings: set = field(default_factory=set)
    end: datetime | None = None
    children: list = field(default_factory=list)
    turns: dict = field(default_factory=dict)
    quoted_text: str = field(default="", repr=False)
    last: datetime | None = None
    last_kind: str = ""
    interrupted: bool = False
    abort_time: datetime | None = None

    def observe_time(self, when, kind):
        if when and (self.last is None or when >= self.last):
            self.last, self.last_kind = when, kind

    def start_call(self, data, line, when, cwd, artifacts, fallback_turn=None):
        name = safe_text(data.get("toolName")) or "unknown tool"
        args = call_args(data.get("arguments"))
        call = ReviewCall(line, name, call_label(name, args, cwd, artifacts), when)
        if name == "bash" and not args.get("shellId"):
            call.checks = check_scopes(args.get("command"), cwd)
        if name == "skill":
            call.skill = safe_text(args.get("skill"))
        elif name == "view":
            path = Path(safe_text(args.get("path")))
            if path.name == "SKILL.md" and path.parent.parent.name == "skills":
                call.skill = path.parent.name
                call.skill_path = str(path)
        self.tools.append(call)
        turn = data.get("turnId")
        key = turn if isinstance(turn, (str, int)) else ("sequence", fallback_turn or line)
        self.turns.setdefault(key, []).append(call)
        return call

    def add_model(self, model):
        model = safe_text(model)
        if model and model not in self.models:
            self.models.append(model)

    def total(self, key):
        values = [amount(item.get(key)) for item in self.usage]
        if not values or any(value is None for value in values):
            return None
        return sum(values)

    def elapsed(self):
        if self.start is None or self.end is None:
            return None
        seconds = (self.end - self.start).total_seconds()
        return seconds if seconds >= 0 else None


SESSION_ID = r"[a-f0-9]{8}(?:-[a-f0-9]{4}){3}-[a-f0-9]{12}"


@dataclass
class Launch:
    line: int
    name: str
    session: str = ""
    exited: bool = False


def reviewer_launch(command, line):
    """Recognize a direct one-shot CLI invocation without evaluating shell text."""
    if not isinstance(command, str) or "copilot" not in command:
        return None
    try:
        lexer = shlex.shlex(command, posix=True, punctuation_chars=";&|")
        lexer.whitespace_split = True
        words = list(lexer)
    except ValueError:
        return None
    for i, word in enumerate(words):
        if Path(word).name != "copilot" or (i and words[i - 1] not in ("&&", ";", "||")):
            continue
        args = []
        for index, token in enumerate(words[i + 1:], i + 1):
            if token in ("-p", "--prompt"):
                tail = words[index + 2:]
                if any(arg in (";", "&&", "|", "||", "&", "--resume", "--continue")
                       or arg.startswith("--resume=") for arg in tail):
                    return None
                break
            if token in (";", "&&", "|", "||", "&", "--resume", "--continue") or token.startswith("--resume="):
                return None
            args.append(token)
        else:
            continue
        def option(flag):
            for n, arg in enumerate(args):
                if arg.startswith(flag + "="):
                    return arg.partition("=")[2]
                if arg == flag and n + 1 < len(args):
                    return args[n + 1]
            return ""
        session = option("--session-id")
        return Launch(line, safe_text(option("--name") or option("--agent") or "Copilot session"),
                      session if re.fullmatch(SESSION_ID, session) else "")
    return None


def record_launch_result(launch, output, shells):
    footer = output.rstrip().split("\n")[-1]
    shell = re.fullmatch(r"<(?:command (?:started in background )?with shellId: |shellId: )([\w.-]+)(?: [^<>]*)?>", footer)
    if not shell:
        shell = re.match(r"<command with shellId: ([\w.-]+) is still running", footer)
    if shell:
        shells[shell[1]] = launch
        if "completed with exit code" in footer:
            shells.pop(shell[1], None)
            launch.exited = True
            ids = set(re.findall(rf"^Resume\s+copilot --resume=({SESSION_ID})(?:\s|$)", output, re.M))
            if len(ids) == 1 and (not launch.session or launch.session in ids):
                launch.session = ids.pop()
                return launch.session
            if not ids and footer.endswith(" completed with exit code 0>"):
                return launch.session or None
    return None


def log_events(stream):
    line = 0
    for line, raw in enumerate(stream, 1):
        try:
            event = json.loads(raw)
            kind, data = event["type"], event["data"]
            if not isinstance(kind, str) or not isinstance(data, dict):
                raise ValueError("invalid event fields")
        except (ValueError, KeyError, TypeError) as err:
            raise ValueError(f"line {line}: invalid JSONL event ({type(err).__name__})") from err
        yield line, kind, data, timestamp(event.get("timestamp"))
    if not line:
        raise ValueError("empty event log")


def read_session(stream):
    """Attribute records by interaction and active turn; never interpret log content."""
    inputs = []
    interactions = {}
    ambiguous = set()
    calls = {}
    messages = {}
    requests = {}
    launch_calls = {}
    shells = {}
    active = None
    linked_turn = None
    current = None
    active_turn = None
    cwd = ""
    artifacts = {}
    unassigned = Counter()

    for line, kind, data, when in log_events(stream):
        interaction = data.get("interactionId")
        interaction = interaction if isinstance(interaction, str) and interaction else None
        if kind == "session.start" and isinstance(data.get("context"), dict):
            cwd = safe_text(data["context"].get("cwd"))

        if kind == "user.message":
            text = user_text(data)
            if not text:
                continue
            current = Input(line, text, when, interaction, quoted_text=data["content"])
            if when is None:
                current.warnings.add("User timestamp unavailable or lacks a timezone.")
            inputs.append(current)
            message_id = data.get("messageId")
            if isinstance(message_id, str) and message_id:
                messages[message_id] = None if message_id in messages else current
            active = None
            linked_turn = None
            if interaction:
                if interaction in interactions:
                    ambiguous.add(interaction)
                    interactions[interaction].warnings.add("Interaction ID is shared by multiple inputs.")
                    current.warnings.add("Interaction ID is shared by multiple inputs.")
                interactions[interaction] = current
            continue

        if kind == "assistant.turn_start":
            active_turn = line
            if interaction and interaction not in ambiguous:
                active = interactions.get(interaction)
            elif interaction:
                active = None
            else:
                active = current
                if active:
                    active.warnings.add("Some events are attributed by sequence, not interaction ID.")
            if active:
                active.events.append((line, "Assistant turn started"))
            linked_turn = active if interaction else None
            if linked_turn:
                linked_turn.observe_time(when, kind)
            continue

        if kind == "tool.execution_complete":
            call_id = data.get("toolCallId")
            launch = launch_calls.pop(call_id, None) if isinstance(call_id, str) else None
            if launch:
                result = data.get("result")
                output = result.get("content") if isinstance(result, dict) else None
                if isinstance(output, str):
                    record_launch_result(launch, output, shells)
            call = calls.pop(call_id, None) if isinstance(call_id, str) else None
            if call:
                owner, tool, timing_owner = call
                tool.complete(data, line, when, artifacts)
                if timing_owner:
                    timing_owner.observe_time(when, kind)
            else:
                unassigned["tool completions"] += 1
            continue

        if kind not in {"assistant.turn_end", "assistant.message", "session.usage_record",
                        "tool.execution_start", "skill.invoked", "skill.invoked_ref", "abort"}:
            continue

        owner = active
        if interaction and interaction not in ambiguous:
            owner = interactions.get(interaction)
        elif interaction in ambiguous:
            owner = None
        timing_owner = owner if interaction else linked_turn
        if isinstance(data.get("originatingMessageId"), str):
            owner = timing_owner = messages.get(data["originatingMessageId"])
        if kind == "assistant.message":
            for request in data.get("toolRequests") or []:
                if timing_owner and isinstance(request, dict) and isinstance(request.get("toolCallId"), str):
                    requests[request["toolCallId"]] = timing_owner
        if kind == "tool.execution_start":
            args = data.get("arguments", {})
            if isinstance(args, str):
                try:
                    args = json.loads(args)
                except ValueError:
                    args = {}
            name, call_id = data.get("toolName"), data.get("toolCallId")
            if isinstance(args, dict) and isinstance(call_id, str):
                if call_id in requests:
                    owner = timing_owner = requests.pop(call_id)
                launch_owner = owner
                if name == "bash" and launch_owner:
                    launch = reviewer_launch(args.get("command"), line)
                    if launch:
                        launch_owner.children.append(launch)
                        launch_calls[call_id] = launch
                elif name == "read_bash":
                    launch = shells.get(str(args.get("shellId")))
                    if launch:
                        launch_calls[call_id] = launch
        if timing_owner:
            timing_owner.observe_time(when, kind)
        if owner is None:
            unassigned[kind] += 1
            continue

        if kind == "assistant.turn_end":
            owner.events.append((line, "Assistant turn ended"))
            if owner is active:
                active = linked_turn = None
        elif kind == "assistant.message":
            owner.add_model(data.get("model"))
            if data.get("phase") in ("final_answer", "final") and timing_owner:
                if owner.end is None and when and (not owner.start or when >= owner.start):
                    owner.end = when
                owner.interrupted = False
                owner.events.append((line, "Final answer recorded"))
                if when is None:
                    owner.warnings.add("Final answer timestamp unavailable or lacks a timezone.")
                elif owner.start and when < owner.start:
                    owner.warnings.add("Final answer timestamp precedes the input.")
        elif kind == "session.usage_record":
            usage = data.get("usage")
            if not isinstance(usage, dict):
                owner.warnings.add("A usage record has no usable usage data.")
                continue
            owner.usage.append(usage)
            owner.add_model(usage.get("model"))
            model = safe_text(usage.get("model")) or "unknown model"
            effort = safe_text(usage.get("reasoningEffort"))
            owner.events.append((line, f"Model request: {model}" + (f" ({effort})" if effort else "") +
                                 f"; input {number(amount(usage.get('inputTokens')))}, "
                                 f"output {number(amount(usage.get('outputTokens')))} tokens"))
            if not interaction:
                owner.warnings.add("Usage records without interaction IDs are attributed to the active turn.")
        elif kind == "tool.execution_start":
            tool = owner.start_call(data, line, when, cwd, artifacts,
                                    active_turn if owner is active else None)
            call_id = data.get("toolCallId")
            if isinstance(call_id, str) and call_id and call_id not in calls:
                calls[call_id] = (owner, tool, timing_owner)
            else:
                owner.warnings.add("A tool call has a missing or duplicate call ID.")
        elif kind in ("skill.invoked", "skill.invoked_ref"):
            name = safe_text(data.get("name")) or "unknown skill"
            owner.skills.append(name)
            owner.events.append((line, f"Skill invoked: {name}"))
        elif kind == "abort":
            if timing_owner:
                owner.interrupted, owner.abort_time, owner.end = True, when, None
            owner.warnings.add("An abort was recorded.")
            owner.events.append((line, "Abort recorded"))

    for owner, tool, _ in calls.values():
        owner.warnings.add(f"Tool start at line {tool.line} has no matching completion.")
    for item in inputs:
        match_rechecks(item.tools)
        item.children = [launch for launch in item.children if launch.session]
        if item.end is None and not item.interrupted:
            item.warnings.add("No timestamped final answer was linked to this input.")
        if not item.usage:
            item.warnings.add("No model usage records were attributed to this input.")
        if any(item.total(key) is None for key in ("inputTokens", "outputTokens")) and item.usage:
            item.warnings.add("Token totals are incomplete in at least one usage record.")
    return inputs, unassigned


def number(value):
    return "?" if value is None else f"{value:,}"


def seconds(value):
    return "?" if value is None else f"{value:.1f}s"


@dataclass
class ReviewCall:
    line: int
    name: str
    label: str
    start: datetime | None
    end_line: int | None = None
    elapsed: float | None = None
    outcome: str = "no completion"
    flagged: bool = False
    checks: dict = field(default_factory=dict)
    skill: str = ""
    skill_path: str = ""
    issue: str = ""
    diagnostic: str = ""
    passed: set = field(default_factory=set)
    retry_key: tuple | None = None
    resolution: str = ""
    retry_line: int | None = None

    def complete(self, data, line, when, artifacts):
        self.end_line = line
        if when and self.start and when >= self.start:
            self.elapsed = (when - self.start).total_seconds()
        result = data.get("result")
        output = result.get("content") if isinstance(result, dict) else None
        output = output if isinstance(output, str) else ""
        self.flagged = data.get("success") is False
        self.outcome = ("tool failed" if self.flagged else "tool completed"
                        if data.get("success") is True else "tool outcome unknown")
        error = data.get("error")
        message = error.get("message") if isinstance(error, dict) else error
        if self.flagged and isinstance(error, dict) and error.get("code") == "denied":
            self.issue = "Permission denied"
            if "no interactive user response was available" in safe_text(message).casefold():
                self.issue = ("Could not verify skill version: permission required"
                              if self.name == "bash" and self.label.casefold() == "identify review skill revision"
                              else "Permission required")
                self.diagnostic = "The tool required approval, but no one was available to approve this call."
            return
        if self.flagged and self.name == "view" and output.startswith("Path ") and " does not exist." in output:
            self.outcome += ": file not found"
        if self.name in ("bash", "read_bash"):
            status = re.search(r"(?:^|\n)<shellId: [\w.-]+ completed with exit code (-?\d+)>\s*\Z", output)
            if status:
                self.outcome += f", exit {status[1]}"
                self.flagged |= status[1] != "0"
                for key, (kind, bad, good, can_pass) in self.checks.items():
                    if self.flagged and re.search(bad, output, re.M) and sum(
                            spec[1] == bad for spec in self.checks.values()) == 1:
                        self.issue = f"{kind}: no passing recheck found"
                        self.retry_key = key
                        self.resolution = f"{kind} recheck passed"
                        detail = re.search(bad, output, re.M)[0]
                        self.diagnostic = safe_text(detail)
                        rule = re.search(r"^([A-Z]+\d+) (Line too long \(\d+ > \d+\))$", output, re.M)
                        if kind == "Lint" and rule:
                            self.diagnostic = rule[0]
                    elif can_pass and self.outcome == "tool completed, exit 0" and re.search(good, output, re.M):
                        self.passed.add(key)
                missing = re.search(r"^E\s+ModuleNotFoundError: No module named '([\w.]+)'", output, re.M)
                if self.flagged and missing:
                    self.issue = f"Missing Python module: {missing[1]}"
        if self.skill:
            key = ("skill file", self.skill_path) if self.skill_path else ("skill", self.skill)
            if self.flagged and ("file not found" in self.outcome or (
                    self.name == "skill" and re.search(r"(?:not found|does not exist|unknown skill|no such skill|unavailable)",
                                                       output + " " + safe_text(message), re.I))):
                self.issue = f"Skill unavailable: {self.skill}"
                self.diagnostic = "The skill file was not found." if self.skill_path else "The requested skill was not available."
                self.retry_key = key
                self.resolution = "Skill file read on retry" if self.skill_path else "Skill loaded on retry"
            elif self.outcome == "tool completed":
                self.passed.add(key)
        saved = re.match(r"Output too large to read at once \([^\n]*?\)\. Saved to: ([^\n]+)", output)
        if saved:
            artifacts[safe_text(saved[1])] = self.line
            self.outcome += ", output saved"

    def fields(self):
        outcome = self.outcome.removeprefix("tool completed, ").removeprefix("tool failed: ")
        outcome = {"tool completed": "✓", "tool failed": "failed"}.get(outcome, outcome)
        outcome = re.sub(r", exit 0\b", "", outcome)
        outcome = re.sub(r"\bexit (-?\d+)\b", r"check result (\1)", outcome)
        label = {"tool completed, exit 0": "✓",
                 "tool completed, exit 0, output saved": "✓ Output saved"}.get(self.outcome, outcome.capitalize())
        label = self.resolution if self.retry_line else self.issue or label
        return (f"L{self.line}", self.name, self.label, label, seconds(self.elapsed))

    def source_lines(self):
        return f"L{self.line}" + (f"–L{self.end_line}" if self.end_line else "")

    def display(self):
        outcome = self.fields()[3]
        duration = f" · {seconds(self.elapsed)}" if self.elapsed is not None else ""
        return f"{self.source_lines()}  {self.name}  {self.label} · {outcome}{duration}"


def compact_path(value, cwd):
    path = safe_text(value)
    for root, prefix in ((cwd, ""), (str(Path.home()), "~/")):
        if root and path.startswith(root.rstrip("/") + "/"):
            return prefix + path[len(root.rstrip("/")) + 1:]
    return path


def call_args(args):
    if isinstance(args, str):
        try:
            args = json.loads(args)
        except ValueError:
            args = {}
    return args if isinstance(args, dict) else {}


def check_scopes(command, cwd):
    """Recognize literal checker invocations, including a final check in an && chain."""
    if not isinstance(command, str) or re.search(r"[\n`$(){}]|(?:^|[\s;&|])(?:cd|pushd|popd|export|source|alias)\s", command):
        return {}
    # Only accept quotes around literal path components, never shell syntax.
    unquoted = re.sub(r'''('[\w./@\[\]-]+'|"[\w./@\[\]-]+")''', "path", command)
    if "'" in unquoted or '"' in unquoted:
        return {}
    checks = {}
    can_pass = bool(re.fullmatch(r"[\w./@ \[\]=-]+", unquoted.replace("&&", " ")))
    for segment in command.split("&&"):
        # A semicolon or pipe can mask an earlier check's status. Never use that
        # segment as passing evidence, but retain an identifiable failing checker.
        tail = segment.rsplit(";", 1)[-1].strip()
        if not re.fullmatch(r"[\w./@'\"\[\] =-]+", tail):
            continue
        try:
            words = tuple(shlex.split(tail))
        except ValueError:
            continue
        for kind, pattern, bad, good in (
            ("Formatting", r"(?:pnpm (?:--filter [\w@/.-]+ )?exec )?prettier --check", r"^\[warn\] Code style issues found(?: in \d+ files?)?", r"^All matched files use Prettier code style!$"),
            ("Lint", r"(?:(?:[\w./-]+/)?python\d* -m )?(?:[\w./-]+/)?ruff check", r"^Found \d+ errors?\.", r"^All checks passed!$"),
            ("Formatting", r"(?:(?:[\w./-]+/)?python\d* -m )?(?:[\w./-]+/)?ruff format --check", r"^Would reformat:", r"^\d+ files? already formatted$"),
        ):
            match = re.fullmatch(f"({pattern}) (.+)", " ".join(words))
            if match and all(re.fullmatch(r"[\w./\[\]-]+\.\w+", w) for w in words[len(match[1].split()):]):
                key = (cwd, words)
                checks[key] = (kind, bad, good, can_pass)
    return checks


def match_rechecks(calls):
    pending = {}
    for call in calls:
        if call.retry_key:
            pending.setdefault(call.retry_key, []).append(call)
        for key in call.passed:
            for earlier in pending.get(key, ()):
                if earlier.end_line < call.line and not earlier.retry_line:
                    earlier.retry_line = call.end_line
                    earlier.flagged = False


def call_label(name, args, cwd, artifacts):
    description = safe_text(args.get("description"))
    if description:
        return description
    if name == "view":
        path = safe_text(args.get("path"))
        label = f"Saved output from L{artifacts[path]}" if path in artifacts else compact_path(path, cwd)
        span = args.get("view_range")
        if isinstance(span, list) and len(span) == 2 and all(type(n) is int for n in span):
            label += f":{span[0]}–{span[1] if span[1] != -1 else 'end'}"
        return label or "File read"
    if name in ("rg", "glob"):
        paths = args.get("paths", [])
        scope = ", ".join(compact_path(p, cwd) for p in (paths if isinstance(paths, list) else [paths]))
        return f"{safe_text(args.get('pattern'))} in {scope or '.'}"
    return safe_text(args.get("skill")) if name == "skill" else name


@dataclass
class Child(Input):
    log_unavailable: bool = False
    session: str = ""
    exited: bool = False
    cwd: str = ""
    pending: dict = field(default_factory=dict)
    artifacts: dict = field(default_factory=dict)
    conclusion: str = ""
    conclusion_line: int | None = None
    active_turn: int | None = None

    def observe(self, kind, data, when, line):
        if kind != "session.start":
            self.observe_time(when, kind)
        if line == 1 and (kind != "session.start" or data.get("sessionId") != self.session):
            raise ValueError("Child log does not begin with the linked session ID.")
        if kind == "session.start":
            self.start = when
            context = data.get("context")
            self.cwd = safe_text(context.get("cwd")) if isinstance(context, dict) else ""
        elif kind == "session.shutdown":
            self.end = when
            self.exited = True
        elif kind == "assistant.turn_start":
            self.active_turn = line
        elif kind in ("assistant.turn_end", "user.message"):
            self.active_turn = None
        elif kind == "session.usage_record" and isinstance(data.get("usage"), dict):
            self.usage.append(data["usage"])
            self.add_model(data["usage"].get("model"))
        elif kind == "tool.execution_start":
            call = self.start_call(data, line, when, self.cwd, self.artifacts, self.active_turn)
            call_id = data.get("toolCallId")
            if isinstance(call_id, str) and call_id:
                self.pending[call_id] = call
        elif kind == "tool.execution_complete":
            call_id = data.get("toolCallId")
            call = self.pending.pop(call_id, None) if isinstance(call_id, str) else None
            if call is None:
                self.warnings.add(f"L{line}: completion without a matching start.")
                return
            call.complete(data, line, when, self.artifacts)
        elif kind == "assistant.message" and data.get("phase") in ("final_answer", "final"):
            content = data.get("content")
            text = "\n".join(safe_text(s) for s in content.splitlines()).strip() if isinstance(content, str) else ""
            if text:
                self.conclusion = text
                self.conclusion_line = line
        elif kind in ("skill.invoked", "skill.invoked_ref"):
            self.skills.append(safe_text(data.get("name")) or "unknown skill")


def child_row(path, launch, cache):
    title = f"{launch.name} ({launch.session[:8]})"
    child = Child(launch.line, title, None, None, session=launch.session, exited=launch.exited)
    log = path.parent.parent / launch.session / "events.jsonl"
    try:
        if log.is_symlink() or log.parent.is_symlink() or log.parent == path.parent:
            raise ValueError("Invalid linked session path.")
        stat = log.stat()
        key = (stat.st_ino, stat.st_mtime_ns, stat.st_size, launch.exited)
        previous = cache.get(launch.session)
        if previous and previous[0] == key:
            return previous[1]
        with log.open(encoding="utf-8") as stream:
            for line, kind, data, when in log_events(stream):
                child.observe(kind, data, when, line)
        match_rechecks(child.tools)
        cache[launch.session] = (key, child)
    except (ValueError, OSError) as exc:
        child = Child(launch.line, title, None, None, session=launch.session, exited=launch.exited)
        child.log_unavailable = True
        child.warnings.add(f"Child log unavailable: {exc}")
    return child


def reviewer_title(item):
    elapsed = item.elapsed()
    status = "Completed" if item.end else "End not recorded"
    if elapsed is None and item.start and item.last and item.last >= item.start:
        elapsed = (item.last - item.start).total_seconds()
        status += " · Observed for "
    elif elapsed is not None:
        status += " · "
    if elapsed is not None:
        minutes, secs = divmod(round(elapsed), 60)
        status += f"{minutes}m {secs:02d}s"
    return f"{item.text.removesuffix(f' ({item.session[:8]})')}   {status}"


def reviewer_metadata(item):
    lines = [f"Session: {item.session}", f"Parent launch: L{item.line}",
             f"Started: {item.start.isoformat() if item.start else 'unknown'}",
             f"Ended: {item.end.isoformat() if item.end else 'unknown'}",
             f"Models: {', '.join(item.models) or '?'}   Requests: {len(item.usage) or '?'}",
             f"Tokens in/out: {number(item.total('inputTokens'))} / {number(item.total('outputTokens'))}",
             f"Cache read/write: {number(item.total('cacheReadTokens'))} / {number(item.total('cacheWriteTokens'))}",
             f"Skills: {', '.join(item.skills) or 'none recorded'}"]
    if item.start and item.end and item.last and item.last != item.end and item.last >= item.start:
        lines.append(f"Observed log span: {seconds((item.last - item.start).total_seconds())}")
    return lines


def footer(width, *parts):
    selected = []
    for part in filter(None, parts):
        if cell_width(" | ".join([*selected, part])) <= width:
            selected.append(part)
    return " | ".join(selected)


def draw_breadcrumb(screen, route, status=""):
    height, width = screen.getmaxyx()
    room = max(1, width - 1)
    labels = [column(safe_text(label), min(48, room)).rstrip() for label in route[:-1]]
    labels.append(column(safe_text(route[-1]), room).rstrip())
    while len(labels) > 1 and cell_width(" › ".join(labels)) > room:
        labels.pop(0)
    trail = " › ".join(labels)
    if len(labels) < len(route) and cell_width(trail) + 4 <= room:
        trail = "… › " + trail
    write_line(screen, 0, trail + status)
    if height > 2:
        try:
            screen.addnstr(1, 0, "─" * width, width, 0)
        except curses.error:
            pass  # The terminal may have resized.


def detail_footer(width, action, has_actions, has_headings=False):
    back = "Left back"
    if action and cell_width(f"{back} | {action}") > width:
        back = "b"
        action = {"Right conclusion": "> report", "Right details": "> details",
                  "Left collapse": "Left close", "Right evidence": "Right info",
                  "Right first call": "Right call", "Right expand": "Right open"}[action]
    return footer(width, back, action, "Up/down scroll", "Tab/Shift+Tab actions" if has_actions else "",
                  "Shift+Up/Down or [/] sections" if has_headings else "")


@dataclass(frozen=True)
class Elapsed:
    value: float | None
    label: str
    explanation: str
    marker: str = " "


def session_elapsed(item):
    endpoint = item.abort_time if item.interrupted else item.end
    marker = "×" if item.interrupted else " "
    if item.start and endpoint and endpoint >= item.start:
        value = (endpoint - item.start).total_seconds()
        reason = "Recorded interruption" if item.interrupted else (
            "Recorded session shutdown" if isinstance(item, Child) else "First linked final answer")
        return Elapsed(value, seconds(value), reason, marker)
    if not item.interrupted and item.start and item.last and item.last >= item.start:
        tenths = (item.last - item.start) // timedelta(milliseconds=100)
        activity = {
            "tool.execution_complete": "tool call completed",
            "tool.execution_start": "tool call started",
            "assistant.turn_start": "assistant turn started",
            "assistant.turn_end": "assistant turn ended",
            "assistant.message": "assistant message",
            "session.usage_record": "model usage recorded",
            "skill.invoked": "skill invoked",
            "skill.invoked_ref": "skill invoked",
        }.get(item.last_kind, item.last_kind)
        return Elapsed(tenths / 10, f"≥{tenths / 10:.1f}s", f"Last linked activity: {activity}")
    reason = "Recorded interruption; timing unavailable" if item.interrupted else "No usable timing"
    return Elapsed(None, "-", reason, marker)


def detail_lines(item):
    timing = session_elapsed(item)
    lines = [
        f"Models: {', '.join(item.models) or 'unknown'}",
        f"Recorded model usage records (requests): {len(item.usage) if item.usage else '?'}",
        f"Input tokens: {number(item.total('inputTokens'))}   Output tokens: {number(item.total('outputTokens'))}",
        f"Cache read tokens: {number(item.total('cacheReadTokens'))}   Cache write tokens: {number(item.total('cacheWriteTokens'))}",
        f"Tool starts: {len(item.tools)}   Skills: {', '.join(item.skills) or 'none recorded'}",
        f"Elapsed: {timing.label} · {timing.explanation}",
        "",
        "Usage counts are recorded API usage events, not guaranteed complete request counts.",
        "Tokens are summed per request; cached tokens are shown separately, not added.",
        "Tool success is a tool outcome, not proof that a command or test passed.",
        "Tool durations may overlap; do not sum them to calculate elapsed time.",
        "Only this log is included; child-agent logs are not attributed.",
    ]
    return lines


def write_line(screen, y, text, attr=0):
    height, width = screen.getmaxyx()
    if 0 <= y < height and width > 1:
        try:
            screen.addnstr(y, 0, safe_display(text), width - 1, attr)
        except curses.error:
            pass


def prompt(screen, label):
    height, width = screen.getmaxyx()
    if height < 1 or width < 3:
        return ""
    screen.timeout(-1)
    try:
        text = []
        while True:
            prefix = label if len(label) + 4 < width else "/ "
            room = max(1, width - len(prefix) - 1)
            tail = "".join(text[-room:])
            while cell_width(tail) > room:
                tail = tail[1:]
            screen.move(height - 1, 0)
            screen.clrtoeol()
            write_line(screen, height - 1, prefix + tail)
            screen.refresh()
            key = screen.get_wch()
            if key in ("\n", "\r", curses.KEY_ENTER):
                return safe_text("".join(text))
            if key in ("\b", "\x7f", curses.KEY_BACKSPACE):
                if text:
                    text.pop()
            elif isinstance(key, str) and key.isprintable():
                text.append(key)
    finally:
        screen.timeout(2000)


def cell_width(text):
    return sum(0 if unicodedata.combining(char) else
               2 if unicodedata.east_asian_width(char) in ("W", "F") else 1
               for char in text)


def column(text, width, right=False, *, marker="~"):
    used = end = 0
    for i, char in enumerate(text):
        used += cell_width(char)
        if used > width:
            text = text[:end] + marker
            used = cell_width(text)
            break
        if used < width:
            end = i + 1
    padding = " " * max(0, width - used)
    return padding + text if right else text + padding


CALL_COLUMNS = ("Line", "Tool", "Action or target", "Outcome", "Time")


def call_layout(calls, width):
    sizes = [len(label) for label in CALL_COLUMNS]
    for call in calls:
        for i, value in enumerate(call.fields()):
            if i != 2:
                sizes[i] = max(sizes[i], cell_width(value))
    sizes[1] = min(sizes[1], 14) + 2
    sizes[3] = min(sizes[3], 24, max(8, width // 4))
    sizes[2] = width - 8 - sum(sizes[i] for i in (0, 1, 3, 4))
    return sizes if sizes[2] >= 6 else None


def wrap_cells(text, width):
    parts = []
    start = used = 0
    for i, char in enumerate(text):
        size = cell_width(char)
        if used + size > width and i > start:
            parts.append(text[start:i])
            start, used = i, 0
        used += size
    return parts + [text[start:]]


def call_rows(fields, marker, layout, width, *, parent_line=None):
    location, tool, action, outcome, duration = fields
    nested = parent_line is not None
    if layout is None:
        prefix = marker + " " * (6 + len(f"L{parent_line}")) if nested else f"{marker}   {location} "
        prefix = prefix[:max(1, width - 2)]
        chunks = wrap_cells(f"{tool} · {outcome} · {duration} · {action}", max(2, width - len(prefix)))
        return [prefix + chunks[0], *(" " * len(prefix) + chunk for chunk in chunks[1:])]
    fields = ("" if nested else location, tool, action, outcome, duration)
    cells = [wrap_cells(value, size) for value, size in zip(fields, layout)]
    if nested:
        cells[1] = ["  " + part for part in wrap_cells(tool, layout[1] - 2)]
    return [
        (marker if line == 0 else " ") + "   " + " ".join(
            column(parts[line] if line < len(parts) else "", size, right=i == 4)
            for i, (parts, size) in enumerate(zip(cells, layout)))
        for line in range(max(map(len, cells)))
    ]


def table_values(item):
    timing = session_elapsed(item)
    bound = "≥" if timing.label.startswith("≥") else ""
    return (
        item.text, ",".join(item.models) or "?",
        number(item.total("inputTokens")), number(item.total("outputTokens")),
        str(len(item.usage)) if item.usage else "?", str(len(item.tools)),
        ",".join(item.skills) or "-", bound, timing.label.removeprefix("≥") + " " + timing.marker,
    )


def table_layout(items, width):
    headers = ("#", "Input", "Model(s)", "In", "Out", "Req", "Tool", "Skills", "", "Elapsed  ")
    rows = [table_values(item) for item in items]
    widths = [max(1, len(str(len(items)))), 10, 8, 2, 3, 3, 4, 6, 1, 4]
    for index in (3, 4, 5, 6, 9):
        widths[index] = max(cell_width(headers[index]),
                            max((cell_width(row[index - 1]) for row in rows), default=0))
    remaining = width - 1 - sum(widths) - (len(widths) - 1)
    if remaining < 0:
        return None
    desired = {
        index: max(widths[index], max((cell_width(row[index - 1]) for row in rows), default=0))
        for index in (1, 2, 7)
    }
    while remaining and any(widths[index] < desired[index] for index in desired):
        for index in (1, 1, 2, 7):
            if remaining and widths[index] < desired[index]:
                widths[index] += 1
                remaining -= 1
    widths[1] += remaining
    return widths


def table_header(layout, tree=False):
    headers = ("#", "  " + ("   Input" if tree else "Input"), "Model(s)", "In", "Out", "Req", "Tool", "Skills", "", "Elapsed  ")
    return " ".join(column(text, width, index in (3, 4, 5, 6, 9))
                    for index, (text, width) in enumerate(zip(headers, layout)))


def table_row(index, item, width, layout, branch="", status=" ", compact_time_width=None):
    label = item.text
    values = (str(index),) + table_values(item)
    if layout is None:
        time_cell = values[-1].rjust(compact_time_width or len(values[-1]))
        suffix = f" {values[-2]:1} {time_cell}"
        prefix = f"{index}  "
        available = max(1, width - 1 - len(prefix) - len(suffix))
    else:
        available = layout[1]
    if item.children:
        count = len(item.children)
        badge = f" · {count} {'child' if count == 1 else 'children'}"
        room = available - 2 - len(branch) - len(badge)
        if room >= 4:
            label = column(label, room).rstrip() + badge
    label = status + " " + branch + label
    if layout is None:
        return prefix + column(label, available) + suffix
    values = (values[0], label, *values[2:])
    return " ".join(column(text, size, pos in (3, 4, 5, 6, 9))
                    for pos, (text, size) in enumerate(zip(values, layout)))


def order_inputs(inputs, order):
    def metric(item):
        if order == "tokens":
            incoming, outgoing = item.total("inputTokens"), item.total("outputTokens")
            return None if incoming is None or outgoing is None else incoming + outgoing
        if order == "elapsed":
            return session_elapsed(item).value
        if order == "requests":
            return len(item.usage) if item.usage else None
        if order == "tools":
            return len(item.tools)
        return None

    if order == "chronological":
        return inputs
    return sorted(inputs, key=lambda item: (metric(item) is None, -(metric(item) or 0)))


def tool_status(items, source):
    warnings = unmatched = unavailable = 0
    for item in items:
        warnings += sum(call.flagged for call in item.tools)
        unmatched += sum(call.end_line is None for call in item.tools)
        unavailable += isinstance(item, Child) and item.log_unavailable
    parts = []
    for count, noun in ((warnings, "warning"), (unmatched, "unmatched call")):
        if count:
            parts.append(f"{count} {noun}{'s' if count != 1 else ''} in {source}")
    if unavailable:
        parts.append(f"{unavailable} child log{'s' if unavailable != 1 else ''} unavailable")
    compact = " ".join(filter(None, (f"!{warnings}" if warnings else "",
                                     f"?{unmatched + unavailable}" if unmatched or unavailable else "")))
    short_source = {"this input": "input", "this child": "child", "a child": "child"}.get(source, source)
    return ("!" if warnings else "?" if parts else " "), ", ".join(parts), f"{compact} {short_source}" if compact else ""


def session_snapshot(path):
    stat = path.stat()
    signature = (stat.st_ino, stat.st_mtime_ns, stat.st_size)
    with path.open(encoding="utf-8") as stream:
        inputs, unassigned = read_session(stream)
    return inputs, unassigned, signature


def refresh_snapshot(path, signature):
    try:
        stat = path.stat()
        if (stat.st_ino, stat.st_mtime_ns, stat.st_size) == signature:
            return None, ""
        return session_snapshot(path), ""
    except (OSError, ValueError, UnicodeError) as err:
        return None, f"Live refresh pending; showing last valid snapshot: {err}"


def browse(screen, inputs, unassigned, path, signature, session_route=None):
    try:
        curses.curs_set(0)
    except curses.error:
        pass
    screen.keypad(True)
    accent = 0
    amber = 0
    try:
        if curses.has_colors():
            curses.use_default_colors()
            curses.init_pair(1, curses.COLOR_CYAN, -1)
            accent = curses.color_pair(1)
            curses.init_pair(2, curses.COLOR_YELLOW, -1)
            amber = curses.color_pair(2)
    except curses.error:
        pass  # The tree also works without terminal colour support.
    screen.timeout(2000)
    selected = 0
    offset = 0
    detail = False
    detail_offset = 0
    detail_cursor = 0
    open_turns = set()
    inspection = None
    sections = set()
    query = ""
    order = "chronological"
    filtered = []
    expanded = set()
    child_cache = {}
    if session_route is None:
        metadata, _ = workspace_metadata(path.parent / "workspace.yaml")
        session_route = (metadata.get("name") or (inputs[0].text if inputs else path.parent.name)
                         or path.name,)
    while True:
        anchor = (filtered[selected].line, filtered[selected].text) if filtered else None
        snapshot, refresh_warning = refresh_snapshot(path, signature)
        if snapshot is not None:
            inputs, unassigned, signature = snapshot
        filtered = [item for item in inputs if query.casefold() in
                    (item.text + " " + " ".join(item.models + item.skills)).casefold()]
        parents = order_inputs(filtered, order)
        filtered = []
        branches = []
        reviewers = {}

        def linked_reviewers(parent):
            if parent.line not in reviewers:
                reviewers[parent.line] = [child_row(path, launch, child_cache) for launch in parent.children]
            return reviewers[parent.line]

        has_tree = any(item.children for item in parents)
        for n, parent in enumerate(parents, 1):
            filtered.append(parent)
            opened = parent.line in expanded
            count = len(parent.children)
            prefix = "   " if has_tree else ""
            if count:
                prefix = "▾  " if opened else "▸  "
            branches.append((n, prefix, parent))
            if opened:
                for child_index, child in enumerate(linked_reviewers(parent)):
                    filtered.append(child)
                    prefix = "└─ " if child_index == count - 1 else "├─ "
                    branches.append(("", prefix, parent))
        if snapshot is not None and anchor is not None:
            match = next((index for index, item in enumerate(filtered)
                          if (item.line, item.text) == anchor), None)
            if match is None:
                selected = offset = detail_offset = 0
                detail = False
            else:
                selected = match
        selected = min(selected, max(0, len(filtered) - 1))
        screen.erase()
        height, width = screen.getmaxyx()
        reviewer = filtered[selected] if detail and filtered and isinstance(filtered[selected], Child) else None
        route = list(session_route)
        if detail and filtered:
            item = filtered[selected]
            route.append(item.text if reviewer else f"Input {branches[selected][0]}: {item.text}")
            lines = []
            turn_at = {}
            headers = {}
            warning_rows = set()
            muted = {}
            inspect_at = {}
            section_at = {}
            enclosing = {}
            available = max(1, width - 3)
            focus_stops = []
            heading_stops = []

            def append_call(rows, call, evidence_indent=2):
                start = len(lines)
                focus_stops.append(start)
                lines.extend(rows)
                inspect_at.update(dict.fromkeys(range(start, len(lines)), (start, call.line)))
                if inspection == (start, call.line):
                    route.append(call.label or call.name)
                    reason = call.diagnostic or call.issue or (
                        "No specific cause identified in the log" if call.flagged and "exit " in call.outcome
                        else call.fields()[3])
                    if call.fields()[3].startswith("✓") and "exit 0" in call.outcome:
                        reason = "Command reported success"
                    info = f"{call.source_lines()}: {reason}"
                    if call.flagged and call.name == "view":
                        info += f" · {call.label}"
                    code = re.search(r"\bexit (-?\d+)", call.outcome)
                    if code:
                        info += f" (exit code {code[1]})"
                    if call.retry_line:
                        info += f". {call.resolution} at L{call.retry_line}."
                    elif call.retry_key:
                        info += ". No matching successful retry recorded."
                    indent = min(evidence_indent, max(0, available - 2))
                    body = len(lines)
                    lines.extend(" " * indent + chunk for chunk in wrap_cells(info, max(2, available - indent)))
                    enclosing.update(dict.fromkeys(range(body, len(lines)), start))

            def section(name, label):
                focus_stops.append(len(lines))
                section_at[len(lines)] = name
                lines.append(("▾ " if name in sections else "▸ ") + label)

            def heading(title):
                if lines and lines[-1]:
                    lines.append("")
                heading_stops.append(len(lines))
                lines.extend(textwrap.wrap(title.upper(), width=available))

            def warnings():
                if item.tools:
                    outstanding = [call for call in item.tools if call.flagged or not call.end_line]
                    if outstanding:
                        heading("Outstanding tool warnings")
                    else:
                        lines.append("No outstanding tool warnings")
                    for call in outstanding:
                        marker = "!" if call.flagged else "?"
                        if call.flagged:
                            warning_rows.add(len(lines))
                        title = f"{marker} L{call.line}  {call.fields()[3]} · {call.label}"
                        if call.flagged and call.name == "view" and call.fields()[3] == "Failed":
                            target = Path(call.label)
                            short = f"{target.parent.name}/{target.name}" if target.parent.name else target.name
                            title = f"{marker} L{call.line}  Could not read {short}"
                        append_call(wrap_cells(title, max(2, available)), call)
            if reviewer:
                if item.conclusion:
                    statement = re.sub(r"\*\*(.+?)\*\*|`([^`\n]+)`",
                                       lambda m: m[1] or m[2], item.conclusion)
                    lead = re.match(r"^\*\*(.+?)\*\*(?:\s|[.:,]|$)", item.conclusion)
                    preview = textwrap.shorten(lead[1] if lead else statement.splitlines()[0],
                                               width=max(2, available - 21), placeholder="…")
                    section("conclusion", f"Child reported: {preview}")
                    if "conclusion" in sections:
                        owner_row = len(lines) - 1
                        lines.append(f"Recorded at L{item.conclusion_line}:")
                        for paragraph in statement.splitlines():
                            lines.extend(wrap_cells(paragraph, available))
                        enclosing.update(dict.fromkeys(range(owner_row + 1, len(lines)), owner_row))
                else:
                    lines.append("No final child statement recorded.")
                warnings()
                lines.append(f"{len(item.tools)} tool calls · {sum(c.flagged for c in item.tools)} flagged · "
                             f"{sum(c.end_line is None for c in item.tools)} unmatched")
                section("metadata", "Session details")
                if "metadata" in sections:
                    owner_row = len(lines) - 1
                    for line in reviewer_metadata(item):
                        lines.extend(wrap_cells(line, available))
                    enclosing.update(dict.fromkeys(range(owner_row + 1, len(lines)), owner_row))
                lines.append(reviewer_title(item))
            else:
                heading_stops.append(len(lines))
                lines.extend(wrap_cells(f"YOUR INPUT · line {item.line}", available))
                quote = (item.quoted_text or item.text).replace("\r\n", "\n").replace("\r", "\n")
                for paragraph in quote.split("\n"):
                    text = safe_display(paragraph.expandtabs(4))
                    lines.extend("│ " + chunk for chunk in wrap_cells(text, max(1, available - 2)))
                lines.append("")
                warnings()
                if item.tools:
                    lines.append("")
                for line in detail_lines(item):
                    lines.extend(textwrap.wrap(line, width=available) or [""])
            if item.warnings:
                heading("Limitations")
                for warning in sorted(item.warnings):
                    lines.extend(textwrap.wrap(f"  {warning}", width=available))
            if item.tools or reviewer:
                heading("Tool activity by turn")
            if item.turns:
                layout = call_layout(item.tools, available)
                if layout:
                    lines.extend(call_rows(CALL_COLUMNS, " ", layout, available))
                for calls in item.turns.values():
                    first = calls[0]
                    is_open = first.line in open_turns
                    extra = len(calls) - 1
                    headers[first.line] = len(lines)
                    if extra:
                        focus_stops.append(len(lines))
                        more = f" · {extra} more call{'s' if extra != 1 else ''}"
                        flagged = sum(call.flagged for call in calls)
                        missing = sum(call.end_line is None for call in calls)
                        summary = (f" · {flagged} flagged" if flagged else "") + (f" · {missing} unmatched" if missing else "")
                        marker = "!" if flagged else "?" if missing else " "
                        location = f"L{first.line}"
                        prefix = f"{marker} {'▾' if is_open else '▸'} {location.ljust(layout[0]) if layout else location} "
                        chunks = wrap_cells(f"{first.label}{more}{summary}", max(2, available - len(prefix)))
                        muted[len(lines)] = [(4, len(f"L{first.line}"))]
                        if flagged:
                            warning_rows.add(len(lines))
                        lines.append(prefix + chunks[0])
                        lines.extend(" " * len(prefix) + chunk for chunk in chunks[1:])
                        turn_at.update(dict.fromkeys(range(headers[first.line], len(lines)), first.line))
                    if not extra or is_open:
                        for call in calls:
                            if call.flagged:
                                warning_rows.add(len(lines))
                            marker = "!" if call.flagged else "?" if call.end_line is None else " "
                            fields = call.fields()
                            spans = [] if extra else [(4, len(fields[0]))]
                            rows = call_rows(fields, marker, layout, available,
                                             parent_line=first.line if extra else None)
                            if fields[3].startswith("✓"):
                                if layout:
                                    spans.append((7 + sum(layout[:3]), 1))
                                elif " · ✓" in rows[0]:
                                    spans.append((cell_width(rows[0].split(" · ✓", 1)[0]) + 3, 1))
                            muted[len(lines)] = spans
                            if call.retry_line:
                                spans.append((0, min(available, cell_width(rows[0]))))
                            if extra:
                                enclosing.update(dict.fromkeys(range(len(lines), len(lines) + len(rows)), headers[first.line]))
                            append_call(rows, call, evidence_indent=cell_width(prefix) + 2 if extra else 4)
            visible = max(1, height - 4)
            if item.events:
                heading("Other recorded evidence")
                for event_line, text in item.events:
                    lines.extend(wrap_cells(f"  L{event_line}: {text}", max(2, available)))
            detail_cursor = min(detail_cursor, len(lines) - 1)
            detail_offset = min(detail_cursor, max(detail_offset, detail_cursor - visible + 1))
            detail_offset = min(detail_offset, max(0, len(lines) - visible))
            action = ""
            if detail_cursor in section_at:
                name = section_at[detail_cursor]
                action = "Left collapse" if name in sections else (
                    "Right conclusion" if name == "conclusion" else "Right details")
            elif detail_cursor in inspect_at:
                action = "Left collapse" if inspection == inspect_at[detail_cursor] else "Right evidence"
            elif detail_cursor in turn_at:
                action = "Right first call" if turn_at[detail_cursor] in open_turns else "Right expand"
            hint = detail_footer(width - 1, action, bool(focus_stops), bool(heading_stops))
            draw_breadcrumb(screen, route)
            for y, line in enumerate(lines[detail_offset:detail_offset + visible], 2):
                index = y - 2 + detail_offset
                current = index == detail_cursor
                attr = curses.A_REVERSE if current and action else 0
                write_line(screen, y, ("› " if current else "  ") + line, attr)
                if not attr:
                    for x, size in muted.get(index, ()):
                        if x + size <= min(available, cell_width(line)):
                            try:
                                screen.chgat(y, x + 2, size, curses.A_DIM)
                            except curses.error:
                                pass  # The terminal may have resized.
                if index in warning_rows and width > 3:
                    try:
                        screen.chgat(y, 2, 1, attr | amber | curses.A_BOLD)
                    except curses.error:
                        pass  # The terminal may have resized.
        else:
            detail = False
            draw_breadcrumb(screen, route)
            write_line(screen, 2, f"{len(parents)}/{len(inputs)} inputs | sort: {order}"
                       + (f" | search: {query}" if query else ""))
            layout = table_layout(filtered, width)
            compact_time_width = None
            if layout is None:
                compact_time_width = max((len(table_values(item)[-1]) for item in filtered), default=0)
                write_line(screen, 3, "Input and elapsed time (widen terminal for metrics)")
            else:
                write_line(screen, 3, table_header(layout, has_tree))
            visible = max(1, height - 6)
            offset = min(offset, max(0, selected))
            if selected >= offset + visible:
                offset = selected - visible + 1
            selected_notes = ()
            for y, item in enumerate(filtered[offset:offset + visible], 4):
                index = offset + y - 4
                n, prefix, _ = branches[index]
                is_child = isinstance(item, Child)
                own = tool_status([item], "this child" if is_child else "this input")
                children = linked_reviewers(item) if item.children else ()
                inherited = tool_status(children, "a child" if len(children) == 1 else "children")
                sources = sorted((own, inherited), key=lambda s: s[0] != "!")
                status = next((s[0] for s in sources if s[1]), " ")
                if index == selected:
                    selected_notes = [s[1] for s in sources if s[1]]
                    if cell_width(" | ".join(selected_notes)) + len(" | Right expand") >= width:
                        selected_notes = [s[2] for s in sources if s[1]]
                attr = curses.A_REVERSE if index == selected else 0
                if layout is None:
                    n = str(n).ljust(len(str(len(parents))))
                row = table_row(n, item, width, layout, prefix, status, compact_time_width)
                write_line(screen, y, row, attr)
                marker = prefix.rstrip()
                x = layout[0] + 1 if layout else len(str(n)) + 2
                if status != " " and x < width - 1:
                    try:
                        screen.chgat(y, x, 1, attr | (amber | curses.A_BOLD if status == "!" else curses.A_DIM))
                    except curses.error:
                        pass  # The terminal may have resized.
                x += 2
                if marker and row[x:].startswith(marker) and x + len(marker) < width and y < height:
                    style = curses.A_DIM if isinstance(item, Child) else curses.A_BOLD
                    try:
                        screen.chgat(y, x, len(marker), attr | accent | style)
                    except curses.error:
                        pass  # The terminal may have resized since the row was drawn.
        if refresh_warning:
            write_line(screen, height - 2, refresh_warning)
        elif unassigned and not detail:
            write_line(screen, height - 2, f"{sum(unassigned.values())} relevant records could not be attributed.")
        if detail:
            if not refresh_warning:
                write_line(screen, height - 2, "Local log only; text may contain sensitive data.")
            write_line(screen, height - 1, hint)
        else:
            tree_hint = ""
            timing_hint = ""
            if filtered:
                timing = session_elapsed(filtered[selected])
                if timing.marker == "×":
                    timing_hint = "× Interrupted"
                elif timing.label.startswith("≥"):
                    timing_hint = "≥ Last linked activity"
                parent = branches[selected][2]
                if filtered[selected] is parent and parent.children:
                    tree_hint = "Right first child" if parent.line in expanded else "Right show children"
                    if cell_width(" | ".join((*filter(None, selected_notes), tree_hint))) >= width:
                        tree_hint = "Right child" if parent.line in expanded else "Right expand"
                else:
                    tree_hint = "Right details"
            write_line(screen, height - 1, footer(width - 1, *selected_notes, tree_hint, timing_hint,
                       "Enter input details" if filtered and filtered[selected].children else "", "Left back", "q Quit", "Up/down move", "/ Search",
                       "Sort: o original, t tokens, d duration, r requests, c tools"))
        screen.refresh()
        key = screen.getch()
        if key in (ord("q"), 27):
            if detail:
                detail = False
            else:
                return
        elif detail:
            if key in (ord("b"), curses.KEY_BACKSPACE, 127):
                detail = False
            else:
                if key == curses.KEY_LEFT and detail_cursor in enclosing and detail_cursor not in inspect_at:
                    detail_cursor = enclosing[detail_cursor]
                enter = key in (10, 13, curses.KEY_ENTER)
                if (enter or key in (curses.KEY_RIGHT, curses.KEY_LEFT)) and detail_cursor in section_at:
                    name = section_at[detail_cursor]
                    if key == curses.KEY_RIGHT:
                        sections.add(name)
                    elif name in sections:
                        sections.remove(name)
                    elif enter:
                        sections.add(name)
                    else:
                        detail = False
                    inspection = None
                elif (enter or key in (curses.KEY_RIGHT, curses.KEY_LEFT)) and detail_cursor in inspect_at:
                    target = inspect_at[detail_cursor]
                    if key == curses.KEY_RIGHT:
                        inspection = target
                    elif inspection == target:
                        inspection = None
                        detail_cursor = target[0]
                    elif enter:
                        inspection = target
                    elif detail_cursor in enclosing:
                        detail_cursor = enclosing[detail_cursor]
                    else:
                        detail = False
                elif key in (ord("["), curses.KEY_SR):
                    detail_cursor = next((pos for pos in reversed(heading_stops) if pos < detail_cursor),
                                         detail_cursor)
                elif key in (ord("]"), curses.KEY_SF):
                    detail_cursor = next((pos for pos in heading_stops if pos > detail_cursor), detail_cursor)
                elif key in (9, curses.KEY_BTAB) and focus_stops:
                    if key == 9:
                        detail_cursor = next((pos for pos in focus_stops if pos > detail_cursor), focus_stops[0])
                    else:
                        detail_cursor = next((pos for pos in reversed(focus_stops) if pos < detail_cursor),
                                             focus_stops[-1])
                elif key in (curses.KEY_DOWN, ord("j"), curses.KEY_UP, ord("k"),
                             curses.KEY_NPAGE, curses.KEY_PPAGE):
                    delta = {curses.KEY_NPAGE: visible, curses.KEY_PPAGE: -visible,
                             curses.KEY_UP: -1, ord("k"): -1}.get(key, 1)
                    detail_cursor = min(len(lines) - 1, max(0, detail_cursor + delta))
                elif detail_cursor in turn_at:
                    turn = turn_at[detail_cursor]
                    if key == curses.KEY_RIGHT or enter:
                        if turn not in open_turns:
                            open_turns.add(turn)
                        elif enter:
                            open_turns.remove(turn)
                            detail_cursor = headers[turn]
                        else:
                            detail_cursor = next(pos for pos in focus_stops if pos > headers[turn])
                    elif key == curses.KEY_LEFT:
                        if turn in open_turns:
                            open_turns.remove(turn)
                            detail_cursor = headers[turn]
                        else:
                            detail = False
                elif key == curses.KEY_LEFT:
                    detail = False
        elif key == curses.KEY_LEFT:
            if not filtered:
                return
            parent = branches[selected][2]
            if filtered[selected] is not parent:
                selected = next(i for i, item in enumerate(filtered) if item is parent)
            elif parent.line in expanded:
                expanded.remove(parent.line)
            else:
                return
        elif key == curses.KEY_RIGHT and filtered and filtered[selected].children:
            if filtered[selected].line in expanded:
                selected += 1
            else:
                expanded.add(filtered[selected].line)
        elif key in (curses.KEY_DOWN, ord("j")):
            selected = min(len(filtered) - 1, selected + 1) if filtered else 0
        elif key in (curses.KEY_UP, ord("k")):
            selected = max(0, selected - 1)
        elif key in (10, 13, curses.KEY_ENTER, curses.KEY_RIGHT) and filtered:
            detail = True
            detail_offset = 0
            detail_cursor = 0
            open_turns.clear()
            inspection = None
            sections.clear()
        elif key == ord("/"):
            query = prompt(screen, "Search (empty clears): ")
            selected = offset = 0
        elif key in (ord("o"), ord("t"), ord("d"), ord("r"), ord("c")):
            order = {ord("o"): "chronological", ord("t"): "tokens", ord("d"): "elapsed",
                     ord("r"): "requests", ord("c"): "tools"}[key]
            selected = offset = 0


@dataclass
class Session:
    path: Path
    modified: float
    title: str
    project: str
    warning: str = ""
    initial_prompt: str = field(default="", repr=False)
    search_warning: str = ""
    child_ids: set = field(default_factory=set)
    links_current: bool = False
    prompt_preview: str = field(default="", repr=False)

    def matches(self, needle):
        return (needle in self.path.parent.name.casefold() or needle in self.title.casefold()
                or needle in self.initial_prompt)


_EVENT_TYPE_PREFIX = re.compile(rb'^\s*\{\s*"type"\s*:\s*"([a-zA-Z0-9._-]+)"')


def picker_index(path, stopped):
    children, calls, shells = set(), {}, {}
    try:
        with path.open("rb") as stream:
            line = 0
            for line, raw in enumerate(stream, 1):
                if stopped.is_set():
                    return None, ""
                prefix = _EVENT_TYPE_PREFIX.match(raw)
                if prefix:
                    if prefix[1] == b"tool.execution_start":
                        if b"copilot" not in raw and not shells and b"\\u" not in raw:
                            continue
                    elif prefix[1] != b"tool.execution_complete" or not calls:
                        continue
                record = json.loads(raw)
                if not isinstance(record, dict) or not isinstance(record.get("data"), dict):
                    raise ValueError(f"Invalid event at line {line}")
                kind, data = record.get("type"), record["data"]
                call_id = data.get("toolCallId")
                if kind == "tool.execution_start" and isinstance(call_id, str):
                    args = call_args(data.get("arguments"))
                    if data.get("toolName") == "bash":
                        launch = reviewer_launch(args.get("command"), line)
                    elif data.get("toolName") == "read_bash":
                        launch = shells.get(str(args.get("shellId")))
                    else:
                        continue
                    if launch:
                        calls[call_id] = launch
                elif kind == "tool.execution_complete" and isinstance(call_id, str):
                    launch = calls.pop(call_id, None)
                    result = data.get("result")
                    if launch and isinstance(result, dict) and isinstance(result.get("content"), str):
                        child = record_launch_result(launch, result["content"], shells)
                        if child:
                            children.add(child)
            if not line:
                raise ValueError("Empty event log")
    except (OSError, ValueError) as err:
        return None, safe_text(str(err))
    return children, ""


@dataclass
class PickerFilter:
    query: str = ""
    expanded: set = field(default_factory=set)
    search_closed: set = field(default_factory=set)


def workspace_scalar(value):
    """Read single-line YAML string scalars; reject unsupported forms."""
    value = value.strip()
    if not value:
        return ""
    if value.startswith("#") or value.lower() in ("null", "~"):
        return ""
    if value.startswith('"'):
        try:
            result, end = json.JSONDecoder().raw_decode(value)
        except ValueError as err:
            raise ValueError("unsupported quoted YAML scalar") from err
        rest = value[end:].strip()
        if not isinstance(result, str) or (rest and not rest.startswith("#")):
            raise ValueError("unsupported quoted YAML scalar")
        return result
    if value.startswith("'"):
        match = re.fullmatch(r"'((?:[^']|'')*)'\s*(?:#.*)?", value)
        if not match:
            raise ValueError("unsupported quoted YAML scalar")
        return match.group(1).replace("''", "'")
    if value[0] in "|>!&*[]{},%@`":
        raise ValueError("unsupported YAML scalar")
    return re.split(r"\s+#", value, maxsplit=1)[0].strip()


def workspace_metadata(path):
    fields = {}
    warning = ""
    try:
        with path.open(encoding="utf-8") as stream:
            for line in stream:
                key, separator, value = line.partition(":")
                if separator and key in ("name", "cwd"):
                    try:
                        fields[key] = safe_text(workspace_scalar(value))
                    except ValueError:
                        warning = "Workspace metadata has an unsupported value."
    except FileNotFoundError:
        warning = "Workspace metadata is missing."
    except (OSError, UnicodeError):
        warning = "Workspace metadata could not be read."
    return fields, warning


def first_request(path):
    try:
        with path.open(encoding="utf-8") as stream:
            for line_number, raw in enumerate(stream, 1):
                if line_number > 5000:
                    return "", "First user request was not found in the first 5,000 events."
                try:
                    event = json.loads(raw)
                    if not isinstance(event, dict):
                        raise ValueError("invalid event")
                    data = event.get("data")
                    if not isinstance(data, dict):
                        raise ValueError("invalid event data")
                except (ValueError, TypeError):
                    return "", f"Event log is invalid at line {line_number}."
                if event.get("type") == "user.message":
                    text = user_text(data)
                    if text:
                        return text, ""
    except (OSError, UnicodeError):
        return "", "Event log could not be read."
    return "", ""


def relative_time(modified, now):
    delta = now - modified
    seconds_ago = abs(delta)
    if seconds_ago < 1:
        return "just now"
    if seconds_ago < 60:
        count, unit = int(seconds_ago), "second"
    elif seconds_ago < 3600:
        count, unit = int(seconds_ago // 60), "minute"
    elif seconds_ago < 86400:
        count, unit = int(seconds_ago // 3600), "hour"
    else:
        count, unit = int(seconds_ago // 86400), "day"
    text = f"{count} {unit}{'' if count == 1 else 's'}"
    return f"{text} ago" if delta >= 0 else f"in {text}"


def picker_tree(catalog, search, keep_visible):
    by_id = {s.path.parent.name: s for s in catalog}
    owners = {}
    for parent, session in by_id.items():
        for child in session.child_ids:
            if child in by_id and child != parent:
                owners[child] = parent if child not in owners else None
    owners = {child: parent for child, parent in owners.items() if parent}
    for child in list(owners):
        chain = []
        node = child
        while node in owners:
            if node in chain:
                for member in chain[chain.index(node):]:
                    del owners[member]
                break
            chain.append(node)
            node = owners[node]
    children = {}
    for child in by_id:
        children.setdefault(owners.get(child), []).append(child)
    needle = search.query.casefold()
    matches = {node for node, s in by_id.items() if not needle or s.matches(needle)}
    included = set(matches)
    opened = set(search.expanded)
    for node in matches if needle else ():
        while node in owners:
            node = owners[node]
            included.add(node)
            opened.add(node)
    if needle:
        opened -= search.search_closed
    if keep_visible and keep_visible.parent.name in included:
        node = keep_visible.parent.name
        while node in owners:
            node = owners[node]
            opened.add(node)
            if not needle:
                search.expanded.add(node)
    rows = []
    def visit(node, prefix, branch):
        kids = children.get(node, ())
        shown = [kid for kid in kids if kid in included]
        is_open = bool(shown and node in opened)
        glyph = ("▾" if is_open else "▸") if shown else ""
        rows.append((by_id[node], prefix + branch + glyph, len(kids), bool(shown), is_open))
        if is_open:
            for idx, kid in enumerate(shown):
                visit(kid, prefix + {"": "", "├─": "│ ", "└─": "  "}[branch],
                      "└─" if idx == len(shown) - 1 else "├─")
    for root in children.get(None, ()):
        if root in included:
            visit(root, "", "")
    return rows, owners, len(matches)


def choose_session(screen, directory, cache, selected_path=None, search=None):
    stopped = Event()
    pool = ThreadPoolExecutor(max_workers=1)
    try:
        return _choose_session(screen, directory, cache, selected_path, search, stopped, pool)
    finally:
        stopped.set()
        pool.shutdown(wait=True, cancel_futures=True)


def _choose_session(screen, directory, cache, selected_path, search, stopped, pool):
    try:
        curses.curs_set(0)
    except curses.error:
        pass
    screen.keypad(True)
    screen.timeout(2000)
    selected = 0
    offset = 0
    if search is None:
        search = PickerFilter()
    pending = {}
    failed = {}
    next_refresh = 0
    while True:
        if time.monotonic() >= next_refresh:
            catalog = local_sessions(directory, cache)
            next_refresh = time.monotonic() + 2
        sessions = catalog
        for path, (item, job) in list(pending.items()):
            if job.done():
                children, item.search_warning = job.result()
                if children is not None:
                    item.child_ids = children
                    item.links_current = True
                if item.search_warning:
                    failed[path] = item
                del pending[path]
        total = len(sessions)
        for session in sessions:
            if (not session.links_current and session.path not in pending
                    and failed.get(session.path) is not session):
                pending[session.path] = (session, pool.submit(picker_index, session.path, stopped))
        incomplete = sum(bool(session.search_warning) for session in sessions)
        rows, owners, match_count = picker_tree(catalog, search, selected_path)
        sessions = [r[0] for r in rows]
        indexing = bool(pending)
        screen.timeout(75 if indexing else 2000)
        if selected_path is not None:
            selected = next((index for index, item in enumerate(sessions)
                             if item.path == selected_path), selected)
        elif search.query:
            selected = next((i for i, item in enumerate(sessions)
                             if item.matches(search.query.casefold())), 0)
        selected = min(selected, max(0, len(sessions) - 1))
        selected_path = sessions[selected].path if sessions else None
        screen.erase()
        height, width = screen.getmaxyx()
        title = ""
        if search.query:
            title += f" | {match_count}/{total} | search: {search.query}"
        if indexing:
            title += " | Linking sessions…"
        draw_breadcrumb(screen, ("Sessions",), title)
        visible = max(1, height - 5)
        offset = min(offset, selected, max(0, len(sessions) - visible))
        if selected >= offset + visible:
            offset = selected - visible + 1
        now = time.time()
        tree_w = min(max((len(row[1]) for row in rows), default=0), max(1, width // 8)) or 1
        folder_w = min(max([14, *(cell_width(s.project) for s in sessions)]), 26, max(1, width // 5))
        wide = width >= 55
        def format_row(tree, age, uid, mark, folder, title, badge="", prompt_preview=""):
            cells = [(tree, tree_w), (mark, 1)]
            if wide:
                cells.append((age, 16))
            cells.append((uid, 10))
            if wide:
                cells.append((folder, folder_w))
            prefix = " ".join(column(text, size) for text, size in cells) + " "
            room = max(1, width - cell_width(prefix) - 1)
            if len(badge) + 3 >= room:
                badge = ""
            title_room = room - len(badge)
            shown = column(title, title_room).rstrip()
            preview_room = title_room - cell_width(shown) - len(' ("")')
            if prompt_preview and preview_room >= 6:
                preview = column(prompt_preview, preview_room, marker="…").rstrip()
                if any(char.isalnum() for char in preview):
                    shown += f' ("{preview}")'
            return prefix + shown + badge
        write_line(screen, 2, format_row("", "Last updated", "Session ID", "", "Working folder", "Title or first prompt"))
        if not sessions:
            write_line(screen, 3, "No matching sessions. Press / to change or clear the search."
                       if search.query else "No local sessions found; waiting for updates.")
        for y, (session, tree, count, _, _) in enumerate(rows[offset:offset + visible], 3):
            index = offset + y - 3
            age = relative_time(session.modified, now)
            marker = "!" if session.warning or session.search_warning else " "
            badge = f" · {count} {'child' if count == 1 else 'children'}" if count else ""
            write_line(screen, y, format_row(tree, age, session.path.parent.name[:8], marker,
                                             session.project, session.title, badge, session.prompt_preview),
                       curses.A_REVERSE if index == selected else 0)
        if sessions:
            chosen = sessions[selected]
            exact = datetime.fromtimestamp(chosen.modified).astimezone().strftime("%Y-%m-%d %H:%M:%S %Z")
            status = f"Updated: {exact} | Refreshes every 2 seconds"
            warnings = " ".join(filter(None, (chosen.warning, chosen.search_warning)))
            if warnings:
                status = f"! {warnings} | " + status
        else:
            status = "Refreshes every 2 seconds"
        if incomplete:
            status = f"Session index incomplete for {incomplete} session(s). | " + status
        write_line(screen, height - 2, status)
        tree_hint = ("Right first child" if rows[selected][4] else "Right expand") if sessions and rows[selected][3] else ""
        write_line(screen, height - 1, footer(width - 1, tree_hint, "Enter open" if sessions else "",
                                              "Left back" if sessions and (rows[selected][4] or selected_path.parent.name in owners) else "",
                                              "/ Search", "q Quit", "Up/down move" if sessions else ""))
        screen.refresh()
        key = screen.getch()
        if key in (ord("q"), 27):
            return None
        if key == ord("/"):
            search.query = prompt(screen, "Search (empty clears): ")
            search.search_closed.clear()
            selected_path = None
            selected = offset = 0
        elif key in (curses.KEY_UP, ord("k")) and sessions:
            selected = max(0, selected - 1)
            selected_path = sessions[selected].path
        elif key in (curses.KEY_DOWN, ord("j")) and sessions:
            selected = min(len(sessions) - 1, selected + 1)
            selected_path = sessions[selected].path
        elif key == curses.KEY_RIGHT and sessions and rows[selected][3]:
            node = selected_path.parent.name
            if rows[selected][4]:
                selected_path = sessions[selected + 1].path
            elif search.query:
                search.search_closed.discard(node)
            else:
                search.expanded.add(node)
        elif key == curses.KEY_LEFT and sessions:
            node = selected_path.parent.name
            if rows[selected][4]:
                if search.query:
                    search.search_closed.add(node)
                else:
                    search.expanded.discard(node)
            elif node in owners:
                selected_path = directory / owners[node] / "events.jsonl"
        elif key in (10, 13, curses.KEY_ENTER, curses.KEY_RIGHT) and sessions:
            return sessions[selected].path


def local_sessions(directory, cache=None):
    if cache is None:
        cache = {}
    sessions = []
    seen = set()
    for path in directory.glob("*/events.jsonl"):
        try:
            if path.is_file():
                stat = path.stat()
                metadata_path = path.parent / "workspace.yaml"
                try:
                    metadata_stat = metadata_path.stat()
                    metadata_signature = (metadata_stat.st_mtime_ns, metadata_stat.st_size)
                except FileNotFoundError:
                    metadata_signature = None
                except OSError as err:
                    metadata_signature = ("error", err.errno)
                signature = (stat.st_ino, stat.st_mtime_ns, stat.st_size, metadata_signature)
                seen.add(path)
                if path in cache and cache[path][0] == signature:
                    sessions.append(cache[path][1])
                    continue
                metadata, warning = workspace_metadata(path.parent / "workspace.yaml")
                initial, request_warning = first_request(path)
                title = metadata.get("name") or initial
                warning = " ".join(part for part in (warning, request_warning) if part)
                cwd = metadata.get("cwd", "")
                project = Path(cwd).name or cwd or "[unknown project]"
                item = Session(path, stat.st_mtime, title or "[no user request]", project, warning,
                               initial.casefold())
                if metadata.get("name") and title.casefold() != item.initial_prompt:
                    item.prompt_preview = initial
                if path in cache:
                    previous_signature, previous = cache[path]
                    unchanged = signature[:3] == previous_signature[:3]
                    grew = signature[0] == previous_signature[0] and signature[2] > previous_signature[2]
                    if unchanged or grew:
                        item.child_ids = previous.child_ids
                        item.links_current = unchanged and previous.links_current
                cache[path] = (signature, item)
                sessions.append(item)
        except FileNotFoundError:
            continue
    for path in cache.keys() - seen:
        del cache[path]
    return sorted(sessions, key=lambda item: item.modified, reverse=True)


def run_app(screen, direct_path=None):
    directory = Path.home() / ".copilot" / "session-state"
    cache = {}
    selected_path = None
    search = PickerFilter()
    while True:
        if direct_path is not None:
            path = direct_path
        else:
            path = choose_session(screen, directory, cache, selected_path, search)
            if path is None:
                return
            selected_path = path
        screen.timeout(-1)
        try:
            inputs, unassigned, signature = session_snapshot(path)
        except (OSError, ValueError, UnicodeError) as err:
            if direct_path is not None:
                raise
            screen.erase()
            write_line(screen, 0, f"Could not open session: {err}")
            write_line(screen, 1, "Press any key to return to the session list.")
            screen.refresh()
            screen.getch()
            continue
        route = ("Sessions", cache[path][1].title) if path in cache else None
        browse(screen, inputs, unassigned, path, signature, route)
        if direct_path is not None:
            return


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("session", type=Path, nargs="?",
                        help="events.jsonl file or session directory; omit to choose a local session")
    args = parser.parse_args()
    if not sys.stdin.isatty() or not sys.stdout.isatty():
        parser.exit(1, f"{parser.prog}: an interactive terminal is required\n")
    try:
        path = None
        if args.session is not None:
            path = args.session.expanduser()
            if path.is_dir():
                path /= "events.jsonl"
        curses.wrapper(run_app, path)
    except (OSError, ValueError, UnicodeError, curses.error) as err:
        parser.exit(1, f"{parser.prog}: {err}\n")


if __name__ == "__main__":
    main()
