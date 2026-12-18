"""Export Claude, Codex, and Antigravity conversations, optionally including recorded tool details.

Session logs become a shared stream of messages, activity, and model changes.
Model reasoning, injected context, and bookkeeping records remain omitted.
"""

from __future__ import annotations

import hashlib
import json
import os
import re
import shlex
import shutil
import subprocess
import sys
import unicodedata
import warnings
from collections import Counter, deque
from collections.abc import Callable, Iterable, Iterator, Sequence
from contextlib import suppress
from dataclasses import asdict, dataclass, field, replace
from datetime import datetime
from enum import StrEnum
from functools import cache
from itertools import count, groupby, islice
from pathlib import Path
from tempfile import TemporaryDirectory
from typing import Annotated, Literal
from urllib.request import url2pathname

import typer


class SessionFormat(StrEnum):
    """The session log formats understood by the exporter."""

    CLAUDE = "claude"
    CODEX = "codex"
    ANTIGRAVITY = "antigravity"


Role = Literal["USER", "AGENT", "SUMMARY", "NOTICE", "TOOL_CALL", "TOOL_RESULT"]
Record = dict[str, object]


@dataclass(frozen=True, slots=True)
class Message:
    """A visible conversation message."""

    role: Role
    text: str
    source: str = field(default="", compare=False)
    line: int | None = field(default=None, compare=False)
    timestamp: str | None = field(default=None, compare=False)


@dataclass(frozen=True, slots=True)
class ToolUse:
    """One tool invocation, reduced to what a per-turn activity line needs."""

    kind: Literal["command", "edit", "web", "agent", "other"]
    name: str
    files: tuple[str, ...] = ()


@dataclass(frozen=True, slots=True)
class ModelChange:
    """The model and reasoning effort in effect from this point of the log."""

    model: str
    effort: str | None = None


Entry = Message | ToolUse | ModelChange


class SessionError(ValueError):
    """A user-facing problem with a session source or its format."""


class ExportWarning(UserWarning):
    """A limitation that may affect the completeness of an export."""


DEFAULT_SESSION_ROOTS = (Path("~/.claude"), Path("~/.codex"), Path("~/.gemini/antigravity-cli"))

# Codex stores injected setup context as a user-role response item. Claude
# stores command/task plumbing as user records too. These prefixes are not
# conversation and must never leak into an export.
INTERNAL_PREFIXES = (
    "<apps_instructions>",
    "<collaboration_mode>",
    "<developer>",
    "<environment_context>",
    "<local-command-caveat>",
    "<multi_agent_mode>",
    "<permissions instructions>",
    "<plugins_instructions>",
    "<recommended_plugins>",
    "<skills_instructions>",
    "<system>",
    "<task-notification>",
)


def _rewrite_key(line: str) -> tuple[str, str] | None:
    """Identify a Codex record by ordinal and item ID, even when the line is truncated."""

    ordinal = re.search(r'"ordinal":(\d+)', line)
    item = re.search(r'"payload":\{[^{}]*?"id":"([^"]+)"', line)
    return (ordinal[1], item[1]) if ordinal and item else None


def _records(path: Path, *, end: int | None = None) -> Iterator[Record]:
    """Yield valid JSON objects from a JSONL file, ignoring broken lines.

    Codex sometimes leaves a partial write behind and then writes the same record
    in full. Such a fragment loses nothing, so it is skipped without a warning.
    """

    try:
        handle = path.open("rb")
    except OSError as exc:
        raise SessionError(f"Could not read session file {path}: {exc}") from exc

    fragments: dict[tuple[str, str], str] = {}
    complete: set[tuple[str, str]] = set()
    with handle:
        for number, raw in enumerate(handle, 1):
            if end is not None and handle.tell() > end:
                break
            line = raw.decode("utf-8", errors="replace")
            if not line.strip():
                continue
            try:
                record = json.loads(line)
            except json.JSONDecodeError:
                message = f"{path}:{number}: invalid JSON record skipped"
                key = _rewrite_key(line)
                if key is None:
                    warnings.warn(message, ExportWarning, stacklevel=2)
                elif key not in complete:
                    fragments[key] = message
                continue
            if isinstance(record, dict):
                if "ordinal" in record:
                    key = (str(record["ordinal"]), str(_mapping(record.get("payload")).get("id")))
                    complete.add(key)
                    fragments.pop(key, None)
                record["_line"] = number
                yield record
            else:
                warnings.warn(f"{path}:{number}: non-object record skipped", ExportWarning, stacklevel=2)
    for message in fragments.values():
        warnings.warn(message, ExportWarning, stacklevel=2)


def _mapping(value: object) -> Record:
    return value if isinstance(value, dict) else {}


def _text_parts(content: object, expected_type: str) -> list[str]:
    """Extract only text blocks of one known, visible content type."""

    if isinstance(content, str):
        return [content]
    if not isinstance(content, list):
        return []

    return [
        block["text"]
        for block in content
        if isinstance(block, dict) and block.get("type") == expected_type and isinstance(block.get("text"), str)
    ]


def _message(role: Role, texts: Iterable[str]) -> Message | None:
    text = "\n\n".join(part.strip() for part in texts if part.strip())
    return Message(role, text) if text else None


def _is_internal(text: str) -> bool:
    return text.lstrip().startswith(INTERNAL_PREFIXES)


QUESTION_TOOLS = {"AskUserQuestion", "request_user_input", "request_user_input_async"}
DIALOGUE_TOOLS = QUESTION_TOOLS | {"ExitPlanMode", "SendUserFile"}
SUMMARY_PREFIX = "This session is being continued from a previous conversation"


def _decoded(value: object) -> object:
    if isinstance(value, str):
        try:
            return json.loads(value)
        except ValueError:
            pass
    return value


def _display(value: object) -> str:
    return value if isinstance(value, str) else json.dumps(value, ensure_ascii=False, indent=2)


def _located(message: Message, record: Record, path: Path) -> Message:
    return replace(message, source=str(path), line=record.get("_line"), timestamp=record.get("timestamp"))


def _visible_parts(content: object, *, user: bool = False, human: bool = False) -> Iterator[str]:
    """Keep text and attachment references, never embedded binary data."""
    blocks = [{"type": "text", "text": content}] if isinstance(content, str) else content
    if not isinstance(blocks, list):
        return
    for block in blocks:
        if not isinstance(block, dict):
            warnings.warn("Unsupported message block", ExportWarning, stacklevel=2)
            yield "[Unsupported message block; see source log]"
            continue
        kind = block.get("type")
        if kind in {"thinking", "redacted_thinking", "reasoning", "tool_use", "tool_result"}:
            continue
        if kind in {"text", "Text", "input_text", "output_text"}:
            text = block.get("text", "")
            if not isinstance(text, str):
                continue
            if user and not human:
                # Codex setup wrappers may share a block with the actual prompt.
                # Remove consecutive setup blocks in whichever order they arrive.
                while text:
                    instructions = re.match(r"\s*# AGENTS\.md instructions for [^\n]+\n+<INSTRUCTIONS>.*?</INSTRUCTIONS>\s*", text, re.S)
                    if instructions:
                        text = text[instructions.end():]
                    elif _is_internal(text):
                        prefix = next(p for p in INTERNAL_PREFIXES if text.lstrip().startswith(p))
                        end = "</" + prefix[1:]
                        text = text.split(end, 1)[1].lstrip() if end in text else ""
                    else:
                        break
            if text.strip():
                yield text
        elif kind == "skill" and isinstance(block.get("name"), str):
            yield "$" + block["name"]
        elif kind in {
            "image",
            "input_image",
            "output_image",
            "local_image",
            "document",
            "file",
            "input_file",
            "audio",
            "input_audio",
            "output_audio",
        }:
            source = _mapping(block.get("source"))
            reference = (
                block.get("path")
                or block.get("filename")
                or block.get("file_id")
                or block.get("image_url")
                or block.get("url")
                or source.get("url")
            )
            if isinstance(reference, dict):
                reference = reference.get("url")
            if not isinstance(reference, str) or reference.startswith("data:"):
                reference = "embedded attachment; see source log"
            yield f"[{kind}: {reference}]"
        else:
            warnings.warn(f"Unsupported conversation block: {kind}", ExportWarning, stacklevel=2)
            if isinstance(block.get("text"), str):
                yield block["text"]
            yield f"[Unsupported {kind} block; see source log]"


def _questions(data: Record) -> str:
    parts = []
    for question in data.get("questions", []):
        if not isinstance(question, dict):
            parts.append(_display(question))
            continue
        parts.append(str(question.get("question") or question.get("title") or question.get("header") or "Question"))
        for option in question.get("options", []):
            if isinstance(option, dict):
                label = str(option.get("label", ""))
                description = option.get("description")
                parts.append(f"- {label}" + (f": {description}" if description else ""))
            else:
                parts.append(f"- {option}")
    return "\n".join(parts) or _display(data)


def _dialogue_call(name: str, data: Record) -> Message:
    if name in QUESTION_TOOLS:
        return Message("AGENT", _questions(data))
    if name == "SendUserFile":
        files = "\n".join(f"[file: {path}]" for path in data.get("files", []))
        return Message("AGENT", "\n\n".join(part for part in [str(data.get("caption", "")), files] if part))
    return Message("AGENT", "Proposed plan:\n\n" + str(data.get("plan") or "[Plan approval requested; plan text absent from this call]"))


def _dialogue_result(name: str, arguments: Record, result: object) -> Message | None:
    if name == "SendUserFile":
        return None
    decoded = _decoded(result)
    data = _mapping(decoded)
    answers = data.get("answers")
    if isinstance(answers, dict):
        labels = {
            q.get("id"): q.get("question") or q.get("title") or q.get("id")
            for q in arguments.get("questions", [])
            if isinstance(q, dict) and q.get("id")
        }
        parts = []
        for key, value in answers.items():
            if isinstance(value, dict) and "answers" in value:
                value = value["answers"]
            answer = "; ".join(map(str, value)) if isinstance(value, list) else _display(value)
            parts.append(f"{labels.get(key, key)}\n{answer}")
        return Message("USER", "\n\n".join(parts)) if parts else Message("NOTICE", "No answers were submitted.")
    if name == "request_user_input_async" and data == {"accepted": True}:
        return None  # Delivery acknowledgement, not the user's answer.
    text = "\n\n".join(_text_parts(decoded, "text")) if isinstance(decoded, list) else _display(decoded)
    if name == "ExitPlanMode":
        # Claude's structured result contains the approved plan, not an answer field.
        if data.get("plan") and data.get("isAgent") is False:
            return Message("USER", "Approved the plan.")
        if text.startswith("User has approved your plan"):
            return Message("USER", "Approved the plan.")
    # Preserve refusals, cancellations, free text, and unfamiliar result shapes.
    return Message("NOTICE", f"{name} result:\n{text}")


COMMAND_TOOLS = {"Bash", "PowerShell", "exec_command", "shell", "local_shell_call", "run_command"}
EDIT_TOOLS = {"Edit", "Write", "MultiEdit", "NotebookEdit", "apply_patch", "edit_file", "write_file"}
WEB_TOOLS = {"WebFetch", "WebSearch", "web__run", "web_search", "web_search_call"}
AGENT_TOOLS = {"Agent", "Task", "spawn_agent"}
# Reading, waiting, and bookkeeping calls say little about what a turn did.
QUIET_TOOLS = {
    "Read",
    "read_file",
    "update_steps",
    "Glob",
    "Grep",
    "LS",
    "TodoWrite",
    "ToolSearch",
    "TaskOutput",
    "TaskStop",
    "Monitor",
    "SendMessage",
    "ScheduleWakeup",
    "view_image",
    "write_stdin",
    "wait",
    "sleep",
    "clock__curr_time",
    "update_plan",
    "get_goal",
    "update_goal",
    "list_agents",
    "send_message",
    "followup_task",
    "wait_agent",
    "multi_agent_v1__send_input",
    "multi_agent_v1__wait_agent",
    "exec",
    "combinations",
    "permutations",
}


def _patch_files(text: str) -> tuple[str, ...]:
    return tuple(dict.fromkeys(re.findall(r"\*\*\* (?:Add|Update|Delete) File: ([^\n\"\\]+)", text)))


def _tool_use(name: str, files: tuple[str, ...] = ()) -> ToolUse | None:
    if name in QUIET_TOOLS or name in DIALOGUE_TOOLS:
        return None
    if name in COMMAND_TOOLS:
        return ToolUse("command", name)
    if name in EDIT_TOOLS:
        return ToolUse("edit", name, files)
    if name in WEB_TOOLS:
        return ToolUse("web", name)
    if name in AGENT_TOOLS:
        return ToolUse("agent", name)
    return ToolUse("other", name)


def _claude_tool_use(block: Record) -> ToolUse | None:
    arguments = _mapping(block.get("input"))
    path = arguments.get("file_path") or arguments.get("notebook_path")
    return _tool_use(str(block.get("name", "")), (path,) if isinstance(path, str) else ())


def _codex_tool_uses(payload: Record) -> Iterator[ToolUse]:
    kind = payload.get("type")
    if kind == "local_shell_call":
        yield ToolUse("command", "local_shell_call")
    elif kind == "tool_search_call":
        yield ToolUse("other", kind)
    elif kind == "web_search_call":
        yield ToolUse("web", "web_search_call")
    elif kind in {"function_call", "custom_tool_call"}:
        name = str(payload.get("name", "")).split(".")[-1]
        code = str(payload.get("input") or payload.get("arguments") or "")
        # Codex's exec tool runs a script that may call several tools.
        names = re.findall(r"\btools\.(\w+)\s*\(", code) if name == "exec" else [name]
        files = _patch_files(code)
        for called in names:
            use = _tool_use(called, files if called == "apply_patch" else ())
            if use:
                if use.files:
                    files = ()  # One exec's patches are reported once.
                yield use


CODEX_TOOL_CALLS = {"function_call", "custom_tool_call", "local_shell_call", "web_search_call", "tool_search_call"}
CODEX_TOOL_RESULTS = {"function_call_output", "custom_tool_call_output", "local_shell_call_output", "tool_search_output"}
CODEX_KNOWN_RESPONSES = CODEX_TOOL_CALLS | CODEX_TOOL_RESULTS | {
    "message",
    "agent_message",
    "reasoning",
    "compaction",
    "ghost_snapshot",
    "additional_tools",  # Tool definitions, rather than invocations.
    "configuration_update",  # Model and effort come from turn_context.
}
CODEX_TOOL_ITEMS = {
    "CommandExecution", "FileChange", "McpToolCall", "WebSearch", "ImageView", "SubAgentActivity", "CollabAgentToolCall", "Extension",
}
CODEX_MESSAGE_ITEMS = {"UserMessage", "AgentMessage", "Plan", "ExitedReviewMode"}
CODEX_INTERNAL_ITEMS = {"Reasoning", "ContextCompaction", "EnteredReviewMode"}
TOOL_ROLES = {"TOOL_CALL", "TOOL_RESULT"}


def _tool_payload(value: object) -> object:
    """Retain tool data while replacing structured binary attachments with references."""
    if isinstance(value, list):
        return [_tool_payload(item) for item in value]
    if isinstance(value, dict):
        if isinstance(value.get("type"), str) and value["type"] in {
            "image", "input_image", "output_image", "document", "file", "input_file",
            "audio", "input_audio", "output_audio",
        }:
            return "\n".join(_visible_parts([value]))
        return {key: _tool_payload(item) for key, item in value.items()}
    return value


def _tool_message(payload: Record, *, result: bool = False) -> Message:
    return Message("TOOL_RESULT" if result else "TOOL_CALL", json.dumps(_tool_payload(payload), ensure_ascii=False, indent=2))


def _claude_record(record: Record, calls: dict[str, tuple[str, Record]], *, include_tools: bool = False) -> Iterator[Entry]:
    kind = record.get("type")
    if kind == "api-request-blob":
        # These are wire-request snapshots (including setup, reasoning and tool
        # definitions), not new conversation messages or tool executions.
        return
    if kind == "attachment":
        attachment = _mapping(record.get("attachment"))
        origin = _mapping(attachment.get("origin")).get("kind")
        if attachment.get("type") == "queued_command" and origin not in {"task-notification", "peer"}:
            visible = _message("USER", _visible_parts(attachment.get("prompt"), user=True, human=origin == "human"))
            if visible:
                yield visible
        return
    if kind == "system" and record.get("subtype") == "away_summary":
        yield Message("SUMMARY", str(record.get("content", "")))
        return
    if kind == "system" and record.get("subtype") == "compact_boundary":
        yield Message("NOTICE", "Context compacted; earlier exchanges retained above.")
        return
    if kind not in {"user", "assistant"}:
        if kind != "system" and isinstance(record.get("message"), dict):
            warnings.warn(f"Unknown Claude conversation record: {kind}", ExportWarning, stacklevel=2)
            text = "\n\n".join(_visible_parts(_mapping(record["message"]).get("content")))
            yield Message("NOTICE", f"Unrecognized {kind} message:\n{text}")
        return
    content = _mapping(record.get("message")).get("content")
    human = _mapping(record.get("origin")).get("kind") == "human"
    if record.get("isMeta") and not human:
        return
    model = _mapping(record.get("message")).get("model")
    if kind == "assistant" and isinstance(model, str) and model != "<synthetic>":
        effort = record.get("effort")
        yield ModelChange(model, effort if isinstance(effort, str) else None)
    if kind == "user" and _mapping(record.get("origin")).get("kind") == "task-notification":
        return
    if isinstance(content, str) and content.lstrip().startswith("<command-name>"):
        command = re.search(r"<command-name>(.*?)</command-name>", content, re.S)
        args = re.search(r"<command-args>(.*?)</command-args>", content, re.S)
        if command:
            yield Message("USER", command[1].strip() + ("\n\n" + args[1].strip() if args and args[1].strip() else ""))
        else:
            yield Message("USER", content)
        return
    if isinstance(content, str) and content.lstrip().startswith("<local-command-"):
        text = re.sub(r"</?local-command-[^>]+>", "", content).strip()
        if text:
            yield Message("NOTICE", text)
        return
    role: Role = "USER" if kind == "user" else "AGENT"
    if (record.get("isCompactSummary") or (isinstance(content, str) and content.startswith(SUMMARY_PREFIX))) and not human:
        role = "SUMMARY"
    # Preserve block order, including questions interspersed with prose.
    blocks = content if isinstance(content, list) else [{"type": "text", "text": content}]
    for block in blocks:
        if isinstance(block, dict) and block.get("type") == "tool_use":
            if include_tools:
                yield _tool_message(block)
            name = str(block.get("name", ""))
            args = _mapping(block.get("input"))
            if name in DIALOGUE_TOOLS:
                calls[str(block.get("id"))] = (name, args)
                yield _dialogue_call(name, args)
            elif use := _claude_tool_use(block):
                yield use
        elif isinstance(block, dict) and block.get("type") == "tool_result":
            if include_tools:
                yield _tool_message(block, result=True)
            call = calls.get(str(block.get("tool_use_id")))
            result = record.get("toolUseResult")
            if call:
                visible = _dialogue_result(*call, result if isinstance(result, dict) else block.get("content"))
                if visible:
                    yield visible
            elif isinstance(result, dict) and "answers" in result:
                visible = _dialogue_result("AskUserQuestion", result, result)
                if visible:
                    yield visible
            elif isinstance(result, dict) and result.get("plan") and result.get("isAgent") is False:
                yield Message("AGENT", "Approved plan:\n\n" + str(result["plan"]))
                yield Message("USER", "Approved the plan.")
        else:
            visible = _message(role, _visible_parts([block], user=kind == "user", human=human))
            if visible:
                yield visible


def _claude_entries(
    path: Path, seen: set[str] | None = None, calls: dict[str, tuple[str, Record]] | None = None, *, include_tools: bool = False
) -> Iterator[Entry]:
    calls = calls if calls is not None else {}
    seen = seen if seen is not None else set()
    for record in _records(path):
        uuid = record.get("uuid")
        attachment = _mapping(record.get("attachment"))
        if record.get("type") == "attachment" and attachment.get("type") == "queued_command":
            uuid = attachment.get("source_uuid") or uuid
        duplicate = isinstance(uuid, str) and uuid in seen
        if isinstance(uuid, str):
            seen.add(uuid)
        # Even copied calls must populate the result lookup for this session.
        messages = list(_claude_record(record, calls, include_tools=include_tools))
        if not duplicate:
            for entry in messages:
                yield _located(entry, record, path) if isinstance(entry, Message) else entry


def _codex_user_input(text: str) -> Message:
    """A user-role item is input to the model, not necessarily a human turn."""
    envelope = re.fullmatch(r"<(\w+)>(.*?)</\1>", text, re.S)
    if not envelope:
        return Message("USER", text)
    tag, body = envelope[1], envelope[2].strip()
    if tag == "turn_aborted":
        return Message("NOTICE", "Turn interrupted")
    if tag == "subagent_notification":
        notification = _mapping(_decoded(body))
        if "status" in notification:
            status = notification["status"]
            if isinstance(status, dict) and len(status) == 1:
                state, result = next(iter(status.items()))
                return Message("NOTICE", f"Subagent {state}\n\n{_display(result)}")
            return Message("NOTICE", "Subagent update: " + _display(status))
    if tag == "user_action" and (action := re.search(r"<action>(.*?)</action>\s*<results>(.*)</results>", body, re.S)):
        return Message("NOTICE", f"User action: {action[1].strip()}\n\n{action[2].strip()}")
    if tag == "goal_context":
        goal = re.search(r"<objective>(.*?)</objective>", body, re.S)
        return Message("NOTICE", "Current goal: " + (goal[1].strip() if goal else body))
    if tag == "skill" and (name := re.match(r"<name>([^<>]+)</name>\s*<path>", body)):
        return Message("USER", "$" + name[1].strip())
    if tag == "send_user_message_question_reply":
        answers = _decoded(body)
        if isinstance(answers, list) and answers and all(isinstance(a, dict) and "answer" in a for a in answers):
            return Message("USER", "\n\n".join(f"{a.get('question', 'Answer')}\n{_display(a['answer'])}" for a in answers))
    return Message("USER", text)


def _codex_messages(payload: Record) -> Iterator[Message]:
    role = payload.get("role")
    if role not in {"user", "assistant"} or payload.get("phase") == "analysis" or payload.get("channel") == "analysis":
        return
    parts = _visible_parts(payload.get("content"), user=role == "user")
    if role == "user":
        # Classify blocks before joining them. A notice and a prompt may share a record.
        inputs = (_codex_user_input(text.strip()) for text in parts if text.strip())
        for speaker, group in groupby(inputs, key=lambda message: message.role):
            if speaker == "NOTICE":
                yield from group
            else:
                yield Message(speaker, "\n\n".join(m.text for m in group))
    elif message := _message("AGENT", parts):
        plan = re.fullmatch(r"<proposed_plan>\s*(.*?)\s*</proposed_plan>", message.text, re.S)
        yield replace(message, text=plan[1]) if plan else message


def _codex_representations(record: Record) -> Iterator[tuple[int, Message]]:
    """Lower numbers win when multiple records describe the same occurrence."""
    payload = _mapping(record.get("payload"))
    kind = payload.get("type")
    if record.get("type") == "response_item" and kind == "message":
        for message in _codex_messages(payload):
            yield 1, message
    if record.get("type") != "event_msg":
        return
    if kind == "turn_aborted":
        yield 0, Message("NOTICE", "Turn interrupted: " + str(payload.get("reason", "unspecified")))
    elif kind in {"user_message", "agent_message"}:
        role = "user" if kind == "user_message" else "assistant"
        content = payload.get("message")
        if role == "user":
            attachments = [f"[local_image: {p}]" for p in payload.get("local_images", [])]
            attachments += ["[input_image: embedded attachment; see source log]" for _ in payload.get("images", [])]
            attachments += [f"[audio: {p}]" for p in payload.get("local_audio", [])]
            if attachments:
                blocks = content if isinstance(content, list) else [{"type": "text", "text": content}]
                content = [*blocks, *({"type": "text", "text": ref} for ref in attachments)]
        for message in _codex_messages({**payload, "role": role, "content": content}):
            yield 2, message
    elif kind == "item_completed":
        item = _mapping(payload.get("item"))
        if item.get("type") in {"UserMessage", "AgentMessage"}:
            role = "user" if item["type"] == "UserMessage" else "assistant"
            for message in _codex_messages({**item, "role": role}):
                yield 3, message
        elif item.get("type") == "Plan" and item.get("text"):
            yield 3, Message("AGENT", str(item["text"]).strip())
        elif item.get("type") == "ExitedReviewMode":
            yield 3, Message("AGENT", _display(item.get("review_output")).strip())
    elif kind == "task_complete" and payload.get("last_agent_message"):
        yield 4, Message("AGENT", str(payload["last_agent_message"]).strip())


def _message_key(message: Message) -> tuple[str, str]:
    if message.role == "NOTICE":
        return message.role, "Turn interrupted" if message.text.startswith("Turn interrupted: ") else message.text
    # Mirror events omit binary attachments. Their textual portion still pairs.
    text = re.sub(
        r"\[(?:input_image|output_image|local_image|image|audio|input_audio|output_audio|document|file|input_file): [^\n]*\]",
        "",
        message.text,
    )
    return message.role, text.strip()


def _codex_record(record: Record) -> Record:
    if record.get("type") in CODEX_KNOWN_RESPONSES:
        return {"type": "response_item", "_line": record.pop("_line", None), "payload": record}
    return record


def _codex_records(parts: Sequence[tuple[Path, int | None]]) -> Iterator[tuple[str, Path, Record]]:
    scope = "initial"
    for path, end in parts:
        for raw in _records(path, end=end):
            record = _codex_record(raw)
            payload = _mapping(record.get("payload"))
            if record.get("type") == "session_meta" and record["_line"] == 1 and not payload.get("history_base"):
                scope = str(path)
            elif record.get("type") == "event_msg" and payload.get("type") == "task_started":
                scope = str(payload.get("turn_id") or f"{path}:{record['_line']}")
            elif record.get("type") == "turn_context" and payload.get("turn_id"):
                scope = str(payload["turn_id"])
            yield scope, path, record


def _contains_executable_question(code: str) -> bool:
    # Best-effort detection only. Do not mistake quoted source code or comments
    # (e.g. editing this exporter) for a live question invocation.
    code = re.sub(r"""(?s)//[^\n]*|/\*.*?\*/|"(?:\\.|[^"\\])*"|'(?:\\.|[^'\\])*'|`(?:\\.|[^`\\])*`""", "", code)
    return bool(re.search(r"(?:tools|functions)\.request_user_input(?:_async)?\s*\(", code))


def _codex_entries(path: Path, single_session: bool, include_tools: bool) -> Iterator[Entry]:
    # Event and response messages are two representations of the same exchange.
    # Match occurrence counts, not a text set: repeated real messages must survive.
    paths = [path] if single_session else codex_continuation_paths(path)
    parts = [(path, None)] if single_session else _codex_history(paths)
    if parts[0][1] is not None:
        # Keep the selected branch as the export identity, including in JSON.
        yield Message("NOTICE", "Inherited history for " + paths[0].name, source=str(paths[0]))
    counts: Counter[tuple[int, str, str, str]] = Counter()

    def result_key(scope: str, payload: Record) -> tuple[str, str, str, str]:
        return scope, str(payload.get("type")), str(payload.get("call_id")), json.dumps(payload.get("output"), sort_keys=True)

    tool_counts: Counter[tuple[str, str, str, str]] = Counter()
    tool_ids: set[tuple[str, str]] = set()
    for scope, _, record in _codex_records(parts):
        payload = _mapping(record.get("payload"))
        if include_tools and record.get("type") == "response_item" and payload.get("type") in CODEX_TOOL_RESULTS:
            tool_counts[result_key(scope, payload)] += 1
        if include_tools and record.get("type") == "response_item" and payload.get("type") in CODEX_TOOL_CALLS | CODEX_TOOL_RESULTS:
            tool_ids.update((scope, value) for key in ("id", "call_id") if isinstance(value := payload.get(key), str))
        for lane, message in _codex_representations(record):
            counts[lane, scope, *_message_key(message)] += 1
    occurrences: Counter[tuple[int, str, str, str]] = Counter()
    history: Counter[Message] = Counter()
    calls: dict[str, tuple[str, Record]] = {}
    for scope, path, record in _codex_records(parts):
        payload = _mapping(record.get("payload"))
        kind = payload.get("type")
        if record.get("type") == "session_meta" and record["_line"] == 1 and len(parts) > 1:
            text = f"Session log: {path.name}"
            boundary = _mapping(payload.get("history_base")).get("end_ordinal_exclusive")
            if boundary is not None:
                text += f". Resumed from history before record {boundary}; earlier exchanges retained above."
            elif path != parts[0][0] and not payload.get("history_base"):
                text += ". No history checkpoint was recorded for this segment."
                calls.clear()
                history.clear()
            yield _located(Message("NOTICE", text), record, path)
        if record.get("type") == "turn_context" and isinstance(payload.get("model"), str):
            effort = payload.get("effort")
            yield ModelChange(payload["model"], effort if isinstance(effort, str) else None)
        elif record.get("type") == "response_item":
            yield from _codex_tool_uses(payload)
        if include_tools:
            if record.get("type") == "response_item" and kind in CODEX_TOOL_CALLS | CODEX_TOOL_RESULTS:
                yield _located(_tool_message(payload, result=kind in CODEX_TOOL_RESULTS), record, path)
            elif record.get("type") == "event_msg" and kind in CODEX_TOOL_RESULTS:
                # Some versions store results as events, others also mirror them there.
                key = result_key(scope, payload)
                if tool_counts[key]:
                    tool_counts[key] -= 1
                else:
                    yield _located(_tool_message(payload, result=True), record, path)
            elif record.get("type") == "event_msg" and kind == "item_completed":
                item = _mapping(payload.get("item"))
                # Executable scripts can invoke tools without returning their
                # output. These completed items retain those nested results.
                if item.get("type") in CODEX_TOOL_ITEMS and (scope, item.get("id")) not in tool_ids:
                    yield _located(_tool_message(item, result=True), record, path)
        for lane, message in _codex_representations(record):
            key = (scope, *_message_key(message))
            occurrences[lane, *key] += 1
            if all(counts[higher, *key] < occurrences[lane, *key] for higher in range(lane)):
                history[message] += 1
                yield _located(message, record, path)
        visible = None
        if record.get("type") == "response_item":
            if kind == "function_call":
                name = str(payload.get("name", "")).split(".")[-1]
                if name in QUESTION_TOOLS:
                    args = _mapping(_decoded(payload.get("arguments")))
                    calls[str(payload.get("call_id"))] = (name, args)
                    visible = _dialogue_call(name, args)
            elif kind == "function_call_output" and str(payload.get("call_id")) in calls:
                visible = _dialogue_result(*calls[str(payload.get("call_id"))], payload.get("output"))
            elif kind == "custom_tool_call" and _contains_executable_question(str(payload.get("input", ""))):
                warnings.warn(
                    f"{path}:{record['_line']}: question inside executable tool code cannot be decoded", ExportWarning, stacklevel=2
                )
            elif kind not in CODEX_KNOWN_RESPONSES:
                warnings.warn(f"{path}:{record['_line']}: unknown Codex response type: {kind}", ExportWarning, stacklevel=2)
                visible = Message("NOTICE", f"[Unsupported {kind} response; see source log]")
        elif record.get("type") == "event_msg":
            if kind == "item_completed":
                item = _mapping(payload.get("item"))
                item_type = item.get("type")
                if item_type not in CODEX_MESSAGE_ITEMS | CODEX_TOOL_ITEMS | CODEX_INTERNAL_ITEMS:
                    warnings.warn(f"{path}:{record['_line']}: unknown Codex completed item: {item_type}", ExportWarning, stacklevel=2)
                    visible = Message("NOTICE", f"[Unsupported {item_type} item; see source log]")
            elif kind == "thread_rolled_back":
                visible = Message(
                    "NOTICE", f"Conversation rolled back ({payload.get('num_turns', '?')} turns); earlier exchanges retained above."
                )
            elif kind not in {"user_message", "agent_message", "turn_aborted"} and isinstance(payload.get("message"), str):
                if kind != "error":
                    warnings.warn(f"{path}:{record['_line']}: unknown message event: {kind}", ExportWarning, stacklevel=2)
                visible = Message("NOTICE", f"{kind}:\n{payload['message']}")
        elif record.get("type") == "compacted":
            # Recover readable history when the source only retained a compacted
            # snapshot. Count occurrences within each snapshot to avoid replaying it.
            snapshot: Counter[Message] = Counter()
            for item in payload.get("replacement_history") or []:
                if not isinstance(item, dict) or item.get("type") != "message":
                    continue
                for recovered in _codex_messages(item):
                    if recovered.role == "NOTICE":
                        continue
                    snapshot[recovered] += 1
                    if snapshot[recovered] > history[recovered]:
                        yield _located(Message("NOTICE", "Following message recovered from compaction history."), record, path)
                        yield _located(recovered, record, path)
            history |= snapshot
            summary = payload.get("message")
            visible = (
                Message("SUMMARY", summary)
                if isinstance(summary, str) and summary
                else Message("NOTICE", "Context compacted. No readable summary is stored in this record; earlier exchanges are retained.")
            )
        if visible:
            history[visible] += 1
            yield _located(visible, record, path)


def _antigravity_session_dir(path: Path) -> Path | None:
    """Recognize brain/<id>/.system_generated/logs without guessing IDs from unrelated directories."""
    if path.parent.parts[-2:] == (".system_generated", "logs") and path.parents[2].parent.name == "brain":
        return path.parents[2]
    return None


def _antigravity_transcript(session: Path) -> Path | None:
    logs = session / ".system_generated" / "logs"
    for name in ("transcript_full.jsonl", "transcript.jsonl"):
        if (logs / name).is_file():
            return logs / name
    return None


def _antigravity_media(record: Record) -> Iterator[str]:
    for item in record.get("media") or []:
        media = _mapping(item)
        kind = str(media.get("mime_type") or "file").split("/")[0]
        reference = media.get("uri")
        if not isinstance(reference, str) or not reference or reference.startswith("data:"):
            reference = "embedded attachment; see source log"
        yield f"[{kind}: {reference}]"


_TRUNCATION = re.compile(r"<truncated \d+ bytes>")
_METADATA_TAGS = ("<ADDITIONAL_METADATA>", "<USER_SETTINGS_CHANGE>")
_REQUEST_END = re.compile(r"</USER_REQUEST>\s*(?=<ADDITIONAL_METADATA>|<USER_SETTINGS_CHANGE>|\Z)")


def _antigravity_request(content: str) -> str:
    body = content.strip()
    if body.startswith(_METADATA_TAGS):
        return ""
    if not body.startswith("<USER_REQUEST>"):
        return body
    body = body.removeprefix("<USER_REQUEST>")
    # The provider puts the outer closing tag on its own line. Prefer that
    # boundary over an inline example in the prompt or in the IDE context.
    boundaries = list(_REQUEST_END.finditer(body))
    separated = [match for match in boundaries if "\n" in match[0] or match.end() == len(body)]
    candidates = separated or boundaries
    if candidates:
        if len(candidates) > 1 and candidates[-1].end() != len(body):
            # Unescaped, identically framed tags could be quoted in either the
            # prompt or private metadata. Keep only the unambiguous prefix.
            warnings.warn("Ambiguous Antigravity request boundary; see source log", ExportWarning, stacklevel=2)
            return body[:candidates[0].start()].strip()
        return body[:candidates[-1].start()].strip()
    # A compact copy can truncate the closing tag. Retain just the known prefix.
    if not _TRUNCATION.search(body):
        warnings.warn("Missing Antigravity request boundary; see source log", ExportWarning, stacklevel=2)
    prefix = re.split(r"</USER_REQUEST>|<ADDITIONAL_METADATA>|<USER_SETTINGS_CHANGE>", body, maxsplit=1)[0]
    marker = _TRUNCATION.search(prefix)
    return (prefix[:marker.end()] if marker else prefix).strip()


def _antigravity_text(record: Record) -> str:
    content = record.get("content", "")
    if not isinstance(content, str):
        warnings.warn("Unsupported Antigravity content", ExportWarning, stacklevel=2)
        return ""
    if record["type"] == "USER_INPUT":
        return _antigravity_request(content)
    if record["type"] == "CHECKPOINT":
        summary = re.search(r"^<summary>\s*(.*?)\s*</summary>[ \t]*$", content.replace("\r\n", "\n").replace("\r", "\n"), re.M | re.S)
        return summary[1] if summary else ""
    return content.strip()


def _antigravity_record(record: Record, location: str, *, include_tools: bool, activity: bool, models: bool) -> Iterator[Entry]:
    kind, source = record.get("type"), record.get("source")
    # Track the projection of each retained field. A compact log marks the whole
    # field even when its only omission is in discarded metadata or tool arguments.
    retained = {"step_index": record.get("step_index")}
    if (kind, source) in {("USER_INPUT", "USER_EXPLICIT"), ("PLANNER_RESPONSE", "MODEL")}:
        content = _antigravity_text(record)
        media = list(_antigravity_media(record))
        retained.update(content=content, media=media)
        if kind == "PLANNER_RESPONSE" and models:
            retained["model"] = record.get("model")
            if model := record.get("model"):
                yield ModelChange(str(model))
        if message := _message("USER" if kind == "USER_INPUT" else "AGENT", [content, *media]):
            retained["created_at"] = record.get("created_at")
            yield message
        if kind == "PLANNER_RESPONSE" and (activity or include_tools):
            visible_calls = []
            for call in record.get("tool_calls") or []:
                if not isinstance(call, dict) or not isinstance(call.get("name"), str):
                    warnings.warn("Unsupported Antigravity tool call", ExportWarning, stacklevel=2)
                    continue
                target = _mapping(call.get("args")).get("Path")
                if activity and (use := _tool_use(call["name"], (target,) if isinstance(target, str) else ())):
                    visible_calls.append(use)
                    yield use
                if include_tools:
                    retained["created_at"] = record.get("created_at")
                    detail = _tool_message(call)
                    visible_calls.append(detail.text)
                    yield detail
            retained["tool_calls"] = visible_calls
    elif (kind, source) == ("GENERIC", "MODEL"):
        if include_tools:
            keys = ("step_index", "status", "content", "error")
            payload = {key: record[key] for key in keys if key in record}
            if record.get("media"):
                payload["media"] = list(_antigravity_media(record))
            retained.update({key: payload.get(key) for key in (*keys, "media")})
            retained["created_at"] = record.get("created_at")
            yield _tool_message(payload, result=True)
    elif (kind, source) == ("CHECKPOINT", "SYSTEM"):
        summary = _antigravity_text(record)
        retained.update(content=summary or record.get("content"), created_at=record.get("created_at"))
        yield Message("SUMMARY", summary) if summary else Message("NOTICE", "Context compacted.")
    elif (kind, source) != ("SYSTEM_MESSAGE", "SYSTEM"):
        warnings.warn(f"Unsupported Antigravity step: {kind} ({source})", ExportWarning, stacklevel=2)

    for key in retained.keys() & set(record.get("truncated_fields") or []):
        if _TRUNCATION.search(str(retained[key])) or not _TRUNCATION.search(str(record.get(key))):
            warnings.warn(f"{location}: truncated Antigravity {kind} field {key}", ExportWarning, stacklevel=2)


def _antigravity_entries(path: Path, *, include_tools: bool = False, activity: bool = True, models: bool = True) -> Iterator[Entry]:
    expected = 0
    for record in _records(path):
        location = f"{path}:{record['_line']}"
        index = record.get("step_index")
        if isinstance(index, int):
            if index > expected:
                count = _plural(index - expected, "step")
                warnings.warn(f"{location}: Antigravity transcript skips {count} before step {index}", ExportWarning, stacklevel=2)
            expected = index + 1
        for entry in _antigravity_record(record, location, include_tools=include_tools, activity=activity, models=models):
            if isinstance(entry, Message):
                yield replace(entry, source=str(path), line=record["_line"], timestamp=record.get("created_at"))
            else:
                yield entry


ANTIGRAVITY_TYPES = {"USER_INPUT", "PLANNER_RESPONSE", "CHECKPOINT", "GENERIC", "SYSTEM_MESSAGE"}


def _codex_header(record: Record) -> Record:
    if record.get("type") == "session_meta":
        return _mapping(record.get("payload"))
    # Flat rollouts store the session header and response items without envelopes.
    if "type" not in record and {"instructions", "id", "timestamp"} <= record.keys():
        return record
    return {}


def _record_formats(record: Record) -> set[SessionFormat]:
    record_type = record.get("type")
    if record_type in ANTIGRAVITY_TYPES and isinstance(record.get("step_index"), int) and "source" in record:
        return {SessionFormat.ANTIGRAVITY}
    if _codex_header(record):
        return {SessionFormat.CODEX}
    if record_type == "response_item":
        return {SessionFormat.CODEX}
    if record_type in {"compacted", "event_msg"}:
        return {SessionFormat.CODEX}
    if record_type in {"ai-title", "continued-in", "agent-name"}:
        return {SessionFormat.CLAUDE}
    if record_type in {"mode", "permission-mode", "bridge-session", "cost-state"} and record.get("sessionId"):
        return {SessionFormat.CLAUDE}
    if record_type in {"user", "assistant"} and isinstance(record.get("message"), dict):
        return {SessionFormat.CLAUDE}
    return set()


def detect_session_format(path: Path) -> SessionFormat:
    """Detect the format from structural records, not filename guesses."""

    formats: set[SessionFormat] = set()
    for record in _records(path):
        formats.update(_record_formats(record))
        if len(formats) > 1:
            raise SessionError(f"Session contains conflicting formats: {path}")

    if formats:
        return formats.pop()
    raise SessionError(f"Could not recognize session format: {path}")


def _record_session_ids(record: Record) -> set[str]:
    ids: set[str] = set()
    for key in ("sessionId", "session_id"):
        value = record.get(key)
        if isinstance(value, str):
            ids.add(value)

    payload = _mapping(record.get("payload"))
    keys = ("sessionId", "session_id", "id") if record.get("type") == "session_meta" else ("sessionId", "session_id")
    for key in keys:
        value = payload.get(key)
        if isinstance(value, str):
            ids.add(value)
    return ids


def _filename_matches(path: Path, session_id: str) -> bool:
    stem = path.stem
    return (
        stem == session_id
        or stem.endswith(f"-{session_id}")
        or (stem.startswith("rollout-") and stem.rsplit("_", 1)[0].endswith(f"-{session_id}"))
    )


def _codex_meta(path: Path) -> Record:
    """Read only the rollout header when discovering related log files."""
    try:
        with path.open(encoding="utf-8", errors="replace") as handle:
            record = _json_object(handle.readline())
    except OSError:
        return {}
    return _codex_header(record)


def _codex_id(meta: Record) -> str | None:
    value = meta.get("id") or meta.get("session_id")
    return value if isinstance(value, str) else None


def _storage_id(path: Path, thread: str) -> str:
    prefix, sep, suffix = path.stem.rpartition("_")
    return suffix if sep and prefix.endswith(f"-{thread}") else thread


def _codex_segment_order(paths: Sequence[Path], session_id: str) -> list[Path] | None:
    """One logical thread, one original rollout, unique physical segment IDs."""
    headers = [(path, _codex_meta(path)) for path in paths]
    if any(_codex_id(meta) != session_id for _, meta in headers):
        return None

    def order(pair: tuple[Path, Record]) -> tuple[bool, float]:
        path, meta = pair
        started = _time(meta.get("timestamp"))
        return _storage_id(path, session_id) != session_id, started.timestamp() if started else 0

    headers.sort(key=order)
    original, first = headers[0]
    known = {_storage_id(original, session_id)}
    for index, (path, meta) in enumerate(headers[1:], 1):
        storage = _storage_id(path, session_id)
        if not storage or storage in known or meta.get("forked_from_id"):
            return None
        if meta.get("history_base"):
            target = _mapping(meta["history_base"]).get("thread_id")
            if not isinstance(target, str) or target not in known:
                return None
        else:
            # Paginated Codex can start another context in the same thread.
            # Only accept a distinct storage file with explicit matching identity.
            previous, prior = headers[index - 1]
            started, last = _time(meta.get("timestamp")), _time(prior.get("timestamp"))
            if (
                session_id not in known or first.get("cwd") != meta.get("cwd")
                or any(m.get("history_mode") != "paginated" or m.get("session_id") != session_id for m in (first, meta))
                or not started or not last or started <= last
            ):
                return None
            # Conflicting live contexts cannot be linearized from their start times.
            with previous.open("rb") as handle:
                tail = deque(handle, maxlen=1)
            if tail and (finished := _time(_json_object(tail[0].decode("utf-8", "replace")).get("timestamp"))) and finished > started:
                return None
        known.add(storage)
    return [path for path, _ in headers]


def _rollouts(path: Path) -> Iterator[Path]:
    root = next((p for p in path.parents if p.name in {"sessions", "archived_sessions"}), None)
    if root is None:
        yield from path.parent.rglob("*.jsonl")
    else:
        for directory in ("sessions", "archived_sessions"):
            yield from (root.parent / directory).rglob("*.jsonl")


def codex_continuation_paths(path: Path, candidates: Iterable[Path] | None = None) -> list[Path]:
    """Resolve the selected thread independently of any inherited fork prefix."""
    session_id = _codex_id(_codex_meta(path))
    if not session_id:
        return [path]
    files = _rollouts(path) if candidates is None else candidates
    siblings = [p for p in files if session_id in p.name and _filename_matches(p, session_id)]
    paths = _codex_segment_order(_unique_resolved([path, *siblings]), session_id)
    if not paths:
        raise SessionError("Ambiguous Codex continuation files; use --single-file to export one file.")
    return paths


def _valid_checkpoint(path: Path, base: Record) -> bool:
    """Require both physical and logical boundaries before reading a fork prefix."""
    end, ordinal = base.get("end_byte_offset"), base.get("end_ordinal_exclusive")
    if type(end) is not int or type(ordinal) is not int or end <= 0 or ordinal <= 0:
        return False
    try:
        with path.open("rb") as handle:
            for line in handle:
                if handle.tell() >= end:
                    return handle.tell() == end and _json_object(line.decode("utf-8", "replace")).get("ordinal") == ordinal - 1
    except OSError:
        return False
    return False


def _codex_history(paths: list[Path]) -> list[tuple[Path, int | None]]:
    """Follow exact storage pointers backwards. Never import a parent's later turns."""
    inherited = []
    seen = set(paths)
    current = paths[0]
    while True:
        meta = _codex_meta(current)
        base = _mapping(meta.get("history_base"))
        if not meta.get("history_base"):
            break
        target = base.get("thread_id")
        matches = []
        if isinstance(target, str) and target:
            for candidate in _rollouts(current):
                if not candidate.stem.endswith(("-" + target, "_" + target)) and candidate.stem != target:
                    continue
                thread = _codex_id(_codex_meta(candidate))
                if thread and (thread == _codex_id(meta) or meta.get("forked_from_id")) and _storage_id(candidate, thread) == target:
                    matches.append(candidate.resolve())
        if len(matches) != 1 or matches[0] in seen or not _valid_checkpoint(matches[0], base):
            warnings.warn(
                f"{current}: linked Codex history is missing or invalid (thread {target})", ExportWarning, stacklevel=2
            )
            inherited.clear()
            break
        current = matches[0]
        seen.add(current)
        inherited.append((current, base["end_byte_offset"]))
    return [*reversed(inherited), *((path, None) for path in paths)]


def _matches_session_metadata(path: Path, session_id: str) -> bool:
    # This is primarily for Claude layouts whose filename is not the session
    # ID. Session metadata is near the beginning, so bounded inspection keeps
    # lookup cheap even with very large transcripts.
    try:
        with path.open(encoding="utf-8", errors="replace") as handle:
            records = filter(None, map(_json_object, handle))
            return any(session_id in _record_session_ids(record) for record in islice(records, 64))
    except OSError:
        return False


def _unique_resolved(paths: Iterable[Path]) -> list[Path]:
    resolved_paths: list[Path] = []
    seen: set[Path] = set()
    for path in paths:
        resolved = path.resolve()
        if resolved not in seen:
            seen.add(resolved)
            resolved_paths.append(resolved)
    return resolved_paths


def resolve_session(source: str, roots: Sequence[Path] = DEFAULT_SESSION_ROOTS) -> Path:
    """Resolve a direct file path or a session ID under the known log roots."""

    path = Path(source).expanduser()
    if path.exists():
        if not path.is_file():
            raise SessionError(f"Session source is not a file: {path}")
        return path.resolve()

    candidates: list[Path] = []
    filename_matches: list[Path] = []
    for root in roots:
        root = root.expanduser()
        if not root.is_dir():
            continue
        try:
            if root.name == "antigravity-cli":
                if path.name == source and (transcript := _antigravity_transcript(root / "brain" / source)):
                    filename_matches.append(transcript)
            else:
                candidates.extend(root.rglob("*.jsonl"))
        except OSError:
            continue

    # The normal case (Codex rollouts and current Claude sessions) puts the ID
    # in the filename. Do this cheap pass before opening any transcript: a
    # parent session ID is also copied into many Claude subagent records.
    filename_matches.extend(candidate for candidate in candidates if candidate.is_file() and _filename_matches(candidate, source))
    if filename_matches:
        matches = _unique_resolved(filename_matches)
    else:
        matches = _unique_resolved(
            candidate for candidate in candidates if candidate.is_file() and _matches_session_metadata(candidate, source)
        )

    if not matches:
        searched = ", ".join(str(root.expanduser()) for root in roots)
        raise SessionError(f"Session not found: {source} (searched {searched})")
    if len(matches) > 1:
        if joined := _codex_segment_order(matches, source):
            return joined[0]
        details = "\n".join(f"  {match}" for match in matches)
        raise SessionError(f"Multiple sessions matched {source!r}:\n{details}")
    return matches[0]


def entries_from(path: Path, session_format: SessionFormat | None = None, *, include_tools: bool = False) -> Iterator[Entry]:
    """Yield visible messages, tool uses, and model changes from *path* in source order."""

    yield from conversation_entries(path, single_session=True, session_format=session_format, include_tools=include_tools)


def messages_from(path: Path, session_format: SessionFormat | None = None) -> Iterator[Message]:
    """Yield visible messages from *path* in source order."""

    return (entry for entry in entries_from(path, session_format) if isinstance(entry, Message))


def continuation_paths(path: Path) -> list[Path]:
    """Follow only explicit Claude links, never titles, timestamps, or textual mentions."""
    successors: dict[str, set[str]] = {}
    predecessors: dict[str, set[str]] = {}
    for sibling in path.parent.glob("*.jsonl"):
        # Avoid parsing large tool results merely to discover a rare metadata record.
        try:
            with sibling.open(encoding="utf-8", errors="replace") as handle:
                for line in handle:
                    if '"continued-in"' not in line:
                        continue
                    try:
                        record = json.loads(line)
                    except ValueError:
                        continue
                    if not isinstance(record, dict) or record.get("type") != "continued-in":
                        continue
                    previous, following = record.get("sessionId"), record.get("continuedInSessionId")
                    if not isinstance(previous, str) or not isinstance(following, str):
                        continue
                    successors.setdefault(previous, set()).add(following)
                    predecessors.setdefault(following, set()).add(previous)
        except OSError as exc:
            warnings.warn(f"Cannot inspect continuation metadata in {sibling}: {exc}", ExportWarning, stacklevel=2)

    def next_id(links: dict[str, set[str]], current: str) -> str | None:
        targets = links.get(current, set())
        if len(targets) > 1:
            raise SessionError("Ambiguous continuation links; use --single-file to export one file.")
        return next(iter(targets), None)

    start = path.stem
    visited = set()
    while start in predecessors:
        if start in visited:
            raise SessionError("Cyclic continuation links; use --single-file.")
        visited.add(start)
        start = next_id(predecessors, start)
    paths = []
    visited.clear()
    while start:
        if start in visited:
            raise SessionError("Cyclic continuation links; use --single-file.")
        visited.add(start)
        if Path(start).name != start or "\\" in start or start in {".", ".."}:
            raise SessionError("Invalid linked session ID; use --single-file.")
        candidate = path if start == path.stem else path.parent / f"{start}.jsonl"
        if candidate.is_file():
            paths.append(candidate)
        else:
            warnings.warn(f"Linked session is missing: {start}", ExportWarning, stacklevel=2)
        start = next_id(successors, start)
    return paths


def _claude_conversation_entries(path: Path, single_session: bool, include_tools: bool) -> Iterator[Entry]:
    paths = [path] if single_session else continuation_paths(path)
    seen: set[str] = set()
    calls: dict[str, tuple[str, Record]] = {}
    for source in paths:
        if len(paths) > 1:
            yield Message("NOTICE", f"Session {source.stem}", source=str(source))
        yield from _claude_entries(source, seen, calls, include_tools=include_tools)


def conversation_entries(
    path: Path, *, single_session: bool = False, session_format: SessionFormat | None = None, include_tools: bool = False,
    activity: bool = True, models: bool = True,
) -> Iterator[Entry]:
    """Yield the selected entries from a session and its explicit continuations."""
    session_format = session_format or detect_session_format(path)
    if session_format is SessionFormat.ANTIGRAVITY:
        yield from _antigravity_entries(path, include_tools=include_tools, activity=activity, models=models)
        return
    if session_format is SessionFormat.CODEX:
        entries = _codex_entries(path, single_session, include_tools)
    else:
        entries = _claude_conversation_entries(path, single_session, include_tools)
    for entry in entries:
        if (activity or not isinstance(entry, ToolUse)) and (models or not isinstance(entry, ModelChange)):
            yield entry


def conversation_from(path: Path, *, single_session: bool = False) -> Iterator[Message]:
    return (entry for entry in conversation_entries(path, single_session=single_session) if isinstance(entry, Message))


# Session metadata ---------------------------------------------------------

AGENT_NAMES = {SessionFormat.CLAUDE: "Claude Code", SessionFormat.CODEX: "Codex", SessionFormat.ANTIGRAVITY: "Antigravity CLI"}
UUID_SUFFIX = re.compile(r"([0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12})$")


@dataclass(slots=True)
class SessionInfo:
    """What identifies a session to a person: where, when, and what it was about."""

    path: Path
    format: SessionFormat
    id: str
    title: str | None = None
    cwd: str | None = None
    branch: str | None = None
    started: datetime | None = None
    updated: datetime | None = None
    first_prompt: str | None = None
    interactive: bool = True
    last_path: Path | None = None


def _json_object(line: str) -> Record:
    try:
        record = json.loads(line)
    except ValueError:
        return {}
    return record if isinstance(record, dict) else {}


def _time(value: object) -> datetime | None:
    if not isinstance(value, str):
        return None
    try:
        return datetime.fromisoformat(value).astimezone()
    except ValueError:
        return None


def _one_line(text: str, limit: int = 80) -> str | None:
    for line in text.splitlines():
        line = " ".join(line.split())
        if line:
            return line if len(line) <= limit else line[: limit - 1].rstrip() + "…"
    return None


def _prompt_line(text: str) -> str | None:
    """A prompt as a one-line label; slash commands read as they were typed."""

    command = re.search(r"<command-name>(.*?)</command-name>", text, re.S)
    if command:
        args = re.search(r"<command-args>(.*?)</command-args>", text, re.S)
        text = command[1].strip() + (" " + args[1].strip() if args and args[1].strip() else "")
    return _one_line(text)


def _claude_info(path: Path) -> SessionInfo:
    info = SessionInfo(path, SessionFormat.CLAUDE, path.stem, interactive="subagents" not in path.parts)
    titles: dict[str, str] = {}
    try:
        with path.open(encoding="utf-8", errors="replace") as handle:
            for line in handle:
                # Tool results can make lines huge; parse only the few that matter.
                if not (
                    '"ai-title"' in line
                    or '"custom-title"' in line
                    or (info.cwd is None and '"cwd"' in line)
                    or (info.first_prompt is None and '"human"' in line)
                ):
                    continue
                record = _json_object(line)
                for kind, key in (("custom-title", "customTitle"), ("ai-title", "aiTitle")):
                    if record.get("type") == kind and isinstance(record.get(key), str) and record[key].strip():
                        titles[kind] = record[key].strip()
                if info.cwd is None and isinstance(record.get("cwd"), str):
                    info.cwd = record["cwd"]
                    info.branch = record.get("gitBranch") or None
                    info.started = _time(record.get("timestamp"))
                if info.first_prompt is None and record.get("type") == "user" and _mapping(record.get("origin")).get("kind") == "human":
                    info.first_prompt = _prompt_line("\n".join(_text_parts(_mapping(record.get("message")).get("content"), "text")))
    except OSError:
        pass
    info.title = titles.get("custom-title") or titles.get("ai-title")
    return info


def _session_index(index: Path) -> Record:
    try:
        if index.suffix == ".json":
            return _mapping(_json_object(index.read_text(encoding="utf-8")).get("conversations"))
        titles = {}
        with index.open(encoding="utf-8") as handle:
            for line in handle:
                record = _json_object(line)
                name = record.get("thread_name")
                if isinstance(record.get("id"), str) and isinstance(name, str) and name.strip():
                    titles[record["id"]] = name.strip()
        return titles
    except (OSError, UnicodeError):
        return {}


def _codex_info(path: Path, read_index: Callable[[Path], Record]) -> SessionInfo:
    match = UUID_SUFFIX.search(path.stem)
    info = SessionInfo(path, SessionFormat.CODEX, match[1] if match else path.stem)
    meta: Record = {}
    try:
        with path.open(encoding="utf-8", errors="replace") as handle:
            first = _json_object(handle.readline())
            meta = _codex_header(first)
            # The first prompt is near the top; do not read multi-megabyte rollouts to find it.
            for line in islice(handle, 400):
                if '"user' in line or '"UserMessage"' in line:
                    messages = _codex_representations(_codex_record(_json_object(line)))
                    info.first_prompt = next((_one_line(m.text) for _, m in messages if m.role == "USER"), None)
                    if info.first_prompt:
                        break
    except OSError:
        pass
    session_id = meta.get("id") or meta.get("session_id")
    if isinstance(session_id, str):
        info.id = session_id
    info.cwd = meta.get("cwd") if isinstance(meta.get("cwd"), str) else None
    info.branch = _mapping(meta.get("git")).get("branch") or None
    info.started = _time(meta.get("timestamp"))
    source = meta.get("source")
    info.interactive = source is None or (isinstance(source, str) and source != "exec" and meta.get("thread_source") != "subagent")
    for parent in (*path.parents, Path.home() / ".codex"):
        index = parent / "session_index.jsonl"
        if index.is_file():
            info.title = read_index(index).get(info.id)
            break
    return info


def _antigravity_info(path: Path, read_index: Callable[[Path], Record]) -> SessionInfo:
    session = _antigravity_session_dir(path)
    session_id = session.name if session else hashlib.sha256(os.fsencode(path.resolve())).hexdigest()
    info = SessionInfo(path, SessionFormat.ANTIGRAVITY, session_id)
    for record in _records(path):
        info.started = info.started or _time(record.get("created_at"))
        if record.get("type") == "USER_INPUT" and record.get("source") == "USER_EXPLICIT":
            info.first_prompt = _one_line(_antigravity_text(record))
            info.first_prompt = info.first_prompt or next(_antigravity_media(record), None)
            if info.first_prompt:
                break
    if session:
        metadata = session.parent.parent / "cache" / "conversation_metadata.json"
        item = _mapping(read_index(metadata).get(info.id))
        summary = _mapping(item.get("summary"))
        info.interactive = not (item.get("is_internal") or summary.get("Internal"))
        title = summary.get("Title")
        info.title = title.strip() if isinstance(title, str) and title.strip() else None
        uris = summary.get("WorkspaceURIs")
        if isinstance(uris, list) and uris and isinstance(uris[0], str):
            uri = uris[0].removeprefix("file://")
            if uri != uris[0]:
                if uri.startswith("localhost/"):
                    uri = uri[len("localhost"):]
                if uri.startswith("/") or os.name == "nt":
                    with suppress(OSError):
                        info.cwd = url2pathname(uri if uri.startswith("/") else "//" + uri)
    return info


def session_info(
    path: Path, session_format: SessionFormat | None = None, *, read_index: Callable[[Path], Record] = _session_index
) -> SessionInfo:
    """Describe a session without exporting it."""

    session_format = session_format or detect_session_format(path)
    if session_format is SessionFormat.ANTIGRAVITY:
        return _antigravity_info(path, read_index)
    return _claude_info(path) if session_format is SessionFormat.CLAUDE else _codex_info(path, read_index)


def session_title(info: SessionInfo, messages: Iterable[Message] = ()) -> str:
    if info.title or info.first_prompt:
        return info.title or info.first_prompt or ""
    first = next((message for message in messages if message.role == "USER"), None)
    return (_one_line(first.text) if first else None) or f"Session {info.id}"


# Rendering ----------------------------------------------------------------


def _home(path: str) -> str:
    home = str(Path.home())
    return "~" + path[len(home) :] if path == home or path.startswith(home + os.sep) else path


def _within(path: str | None, directory: str) -> bool:
    return path is not None and Path(path).is_relative_to(directory)


def _relative(path: str, cwd: str | None) -> str:
    if cwd and os.path.isabs(path) and _within(path, cwd):
        return os.path.relpath(path, cwd)
    return _home(path)


def _plural(count: int, word: str) -> str:
    return f"{count} {word}" + ("" if count == 1 else "s")


def _describe_model(model: ModelChange) -> str:
    return f"{model.model} ({model.effort} effort)" if model.effort else model.model


def activity_line(tools: Sequence[ToolUse], cwd: str | None = None, code: str = "") -> str | None:
    """Summarize one turn's tool use in a line; *code* wraps file names (e.g. a backtick)."""

    counts = Counter(tool.kind for tool in tools)
    files = list(dict.fromkeys(_relative(name, cwd) for tool in tools for name in tool.files))
    parts = []
    if counts["command"]:
        parts.append(_plural(counts["command"], "command"))
    if files:
        shown = ", ".join(f"{code}{name}{code}" for name in files[:6])
        parts.append(f"edited {shown}" + (f" and {len(files) - 6} more" if len(files) > 6 else ""))
    elif counts["edit"]:
        parts.append(_plural(counts["edit"], "edit"))
    if counts["web"]:
        parts.append(_plural(counts["web"], "web lookup"))
    if counts["agent"]:
        parts.append(_plural(counts["agent"], "subagent"))
    others = Counter(tool.name for tool in tools if tool.kind == "other")
    parts += [f"{name} ({count} calls)" if count > 1 else name for name, count in others.most_common(3)]
    if len(others) > 3:
        parts.append(_plural(len(others) - 3, "other tool"))
    return "Tool activity: " + "; ".join(parts) + "." if parts else None


def _blocks(entries: Iterable[Entry], cwd: str | None, activity: bool, code: str) -> Iterator[tuple[str, str]]:
    """Yield (kind, text) pairs: kind is a message role, "MODEL", or "ACTIVITY"."""

    tools: list[ToolUse] = []
    current: ModelChange | None = None

    def pending() -> Iterator[tuple[str, str]]:
        line = activity_line(tools, cwd, code) if activity else None
        tools.clear()
        if line:
            yield "ACTIVITY", line

    for entry in entries:
        if isinstance(entry, ToolUse):
            tools.append(entry)
        elif isinstance(entry, ModelChange):
            if entry.effort is None and current:
                entry = replace(entry, effort=current.effort)
            if current and entry != current:
                yield from pending()
                yield "MODEL", f"Switched to {_describe_model(entry)}."
            current = entry
        else:
            if entry.role not in {"AGENT", *TOOL_ROLES}:
                yield from pending()
            yield entry.role, entry.text
    yield from pending()


def _models(entries: Iterable[Entry]) -> list[ModelChange]:
    models: dict[ModelChange, None] = {}
    current: ModelChange | None = None
    for entry in entries:
        if isinstance(entry, ModelChange):
            if entry.effort is None and current:
                entry = replace(entry, effort=current.effort)
            current = entry
            models[entry] = None
    return list(models)


def _span(entries: Sequence[Entry], info: SessionInfo) -> str | None:
    times = [time for entry in entries if isinstance(entry, Message) and (time := _time(entry.timestamp))]
    start, end = min(times, default=info.started), max(times, default=None)
    if start is None:
        return None
    text = start.strftime("%Y-%m-%d %H:%M")
    if end and end.strftime("%Y-%m-%d %H:%M") != text:
        text += end.strftime(" to %H:%M") if end.date() == start.date() else end.strftime(" → %Y-%m-%d %H:%M")
    return text


def _fact(label: str, value: str, markdown: bool) -> str:
    return f"- **{label}:** {value}" if markdown else f"{label}: {value}"


def _source_facts(info: SessionInfo, markdown: bool) -> tuple[str, str]:
    code = "`" if markdown else ""
    return (
        _fact("Session", f"{AGENT_NAMES[info.format]} {code}{info.id}{code}", markdown),
        _fact("Log", f"{code}{_home(str(info.path))}{code}", markdown),
    )


def _header(info: SessionInfo, entries: Sequence[Entry], markdown: bool, activity: bool) -> list[str]:
    code = "`" if markdown else ""
    facts = []
    if info.cwd:
        facts.append(("Project", f"{code}{_home(info.cwd)}{code}" + (f" (branch {code}{info.branch}{code})" if info.branch else "")))
    if span := _span(entries, info):
        facts.append(("Date", span))
    if models := _models(entries):
        facts.append(("Models" if len(models) > 1 else "Model", ", then ".join(map(_describe_model, models))))
    header = "\n".join([*(_fact(label, value, markdown) for label, value in facts), *_source_facts(info, markdown)])
    note = "Visible conversation only: reasoning, tool calls and their output, and injected context are omitted."
    if any(isinstance(entry, Message) and entry.role in TOOL_ROLES for entry in entries):
        note = "Conversation with recorded tool calls and results: reasoning and injected context are omitted."
    if activity:
        note += " Each agent turn ends with a one-line summary of its tool activity."
    title = " ".join(session_title(info, (entry for entry in entries if isinstance(entry, Message))).splitlines())
    if markdown:
        return [f"# {title}", header, f"*{note}*", "---"]
    return [title, header, note]


def _quote(text: str) -> str:
    return "\n".join(f"> {line}" if line else ">" for line in text.splitlines())


def render(entries: Iterable[Entry], output_format: str = "markdown", *, info: SessionInfo | None = None, activity: bool = True) -> str:
    """Render a conversation as markdown or plain text (merged turns), or JSON (one object per message)."""

    entries = list(entries)
    if output_format == "json":
        return json.dumps([asdict(entry) for entry in entries if isinstance(entry, Message)], ensure_ascii=False, indent=2)
    markdown = output_format == "markdown"
    parts = _header(info, entries, markdown, activity) if info else []
    speaker = None
    for kind, text in _blocks(entries, info.cwd if info else None, activity, "`" if markdown else ""):
        if kind in TOOL_ROLES:
            label = "Tool result" if kind == "TOOL_RESULT" else "Tool call"
            if markdown:
                fence = "`" * max(3, max((len(run) + 1 for run in re.findall(r"`+", text)), default=0))
                parts.append(f"### {label}\n\n{fence}json\n{text}\n{fence}")
            else:
                parts.append(f"{label.upper()}:\n{text}")
        elif kind in {"NOTICE", "MODEL"}:
            parts.append(_quote(text) if markdown else f"[{text}]")
        elif kind == "ACTIVITY":
            parts.append(f"*{text}*" if markdown else f"[{text}]")
        else:
            # Consecutive messages from one speaker form a single section.
            if kind == speaker:
                parts.append(text)
            elif markdown:
                parts += [f"## {kind.title()}", text]
            else:
                parts.append(f"{kind}:\n{text}")
            speaker = kind
    return "\n\n".join(parts)


# Choosing a session -------------------------------------------------------

RECENT_LIMIT = 300


def _interactive_sessions(roots: Sequence[Path], limit: int | None = None) -> Iterator[SessionInfo]:
    """Iterate by last activity, optionally bounding the number of files inspected."""

    found: list[tuple[float, Path, SessionFormat]] = []
    for root in roots:
        root = root.expanduser()
        candidates = [(path, SessionFormat.CLAUDE) for path in (root / "projects").glob("*/*.jsonl")]
        if (root / "sessions").is_dir():
            candidates += [(path, SessionFormat.CODEX) for path in (root / "sessions").rglob("*.jsonl")]
        if root.name == "antigravity-cli":
            for session in (root / "brain").glob("*"):
                if path := _antigravity_transcript(session):
                    candidates.append((path, SessionFormat.ANTIGRAVITY))
        for path, session_format in candidates:
            try:
                found.append((path.stat().st_mtime, path, session_format))
            except OSError:
                continue
    found.sort(key=lambda item: item[0], reverse=True)
    selected: set[Path] = set()
    codex_files = [path for _, path, fmt in found if fmt == SessionFormat.CODEX]
    for root in roots:
        codex_files.extend((root.expanduser() / "archived_sessions").rglob("*.jsonl"))
    # Index standard rollout names once. --last can search well beyond the picker window.
    by_thread: dict[str, list[Path]] = {}
    for file in codex_files:
        if thread_id := UUID_SUFFIX.search(file.stem.partition("_")[0]):
            by_thread.setdefault(thread_id[1], []).append(file)
    read_index = cache(_session_index)
    for mtime, path, session_format in found[:limit]:
        if path in selected:
            continue
        # A discovered log can disappear before the picker reads its first prompt.
        try:
            with warnings.catch_warnings():
                warnings.simplefilter("ignore", ExportWarning)
                if session_format == SessionFormat.CODEX:
                    thread_id = UUID_SUFFIX.search(path.stem.partition("_")[0])
                    candidates = by_thread[thread_id[1]] if thread_id else codex_files
                    thread = codex_continuation_paths(path, candidates)
                    selected.update(thread)
                    info = session_info(thread[0], session_format, read_index=read_index)
                    info.last_path = thread[-1]
                    for segment in thread[1:]:
                        if info.first_prompt or not info.interactive:
                            break
                        info.first_prompt = session_info(segment, session_format, read_index=read_index).first_prompt
                else:
                    info = session_info(path, session_format, read_index=read_index)
        except (OSError, SessionError):
            continue
        if info.interactive and info.first_prompt:
            info.updated = datetime.fromtimestamp(mtime).astimezone()
            yield info


def recent_sessions(roots: Sequence[Path] = DEFAULT_SESSION_ROOTS, limit: int = RECENT_LIMIT) -> list[SessionInfo]:
    return list(_interactive_sessions(roots, limit))


def _project(directory: str) -> Path:
    path = Path(directory).resolve()
    for parent in (path, *path.parents):
        git = parent / ".git"
        if git.is_file() or (git / "HEAD").is_file():
            return parent
    return path


def last_session(roots: Sequence[Path] = DEFAULT_SESSION_ROOTS) -> Path:
    here = _project(os.getcwd())
    for info in _interactive_sessions(roots):
        if info.cwd and Path(info.cwd).is_absolute() and _project(info.cwd) == here:
            return info.last_path or info.path
    raise SessionError(f"No interactive session found for {here}. Run agent-export to browse recent sessions.")


PREVIEW_BYTES = 128 * 1024


def _preview_messages(data: bytes, fmt: SessionFormat) -> Iterator[Message]:
    calls = {}
    for raw in data.splitlines():
        record = _json_object(raw.decode("utf-8", "replace"))
        if not record:
            continue
        if fmt == SessionFormat.CODEX:
            yield from (message for _, message in _codex_representations(_codex_record(record)))
        elif fmt == SessionFormat.CLAUDE:
            yield from (m for m in _claude_record(record, calls) if isinstance(m, Message))
        else:
            entries = _antigravity_record(record, "preview", include_tools=False, activity=False, models=False)
            yield from (m for m in entries if isinstance(m, Message))


def _preview(first: str, last: str, provider: str) -> None:
    """Sample complete records at the edges without exporting the whole conversation."""
    try:
        with Path(first).open("rb") as handle:
            start = handle.read(PREVIEW_BYTES)
        with Path(last).open("rb") as handle:
            size = handle.seek(0, os.SEEK_END)
            handle.seek(max(0, size - PREVIEW_BYTES))
            end = handle.read(PREVIEW_BYTES)
        fmt = SessionFormat(provider)
        with warnings.catch_warnings(record=True) as caught:
            opening = next((m for m in _preview_messages(start, fmt) if m.role == "USER"), None)
            closing = next((m for m in reversed(list(_preview_messages(end, fmt))) if m.role in {"USER", "AGENT"}), None)
        if opening:
            print("## First prompt\n\n" + opening.text[:1600])
        if closing and closing != opening:
            print(f"\n## Latest {closing.role.lower()} message\n\n" + closing.text[-2400:])
        if not opening and not closing:
            print("No visible messages in the preview sample. Press Enter to export the full conversation.")
        if caught:
            print("\nSome records in this preview could not be read.")
    except (OSError, ValueError, TypeError, KeyError) as exc:
        print(f"Preview unavailable: {exc}")


def _picker_row(info: SessionInfo, here: str) -> str:
    when = info.updated.strftime("%b %d %H:%M") if info.updated else ""
    folder = "." if info.cwd and Path(info.cwd) == Path(here) else _home(info.cwd or "?")
    folder = folder if len(folder) <= 28 else "…" + folder[-27:]
    title = " ".join((info.title or info.first_prompt or info.id).split())
    label = f"{when:<12}  │ {info.format.value:<11} │  {folder:<28}  {title}"
    return f"{info.path}\t{label}\t{info.last_path or info.path}\t{info.format.value}"


def pick_session(roots: Sequence[Path] = DEFAULT_SESSION_ROOTS) -> Path:
    """Show recent sessions in fzf with the current project first."""

    fzf = shutil.which("fzf")
    if not fzf:
        raise SessionError("Pass a session ID or JSONL path, or install fzf to choose from recent sessions.")
    here = os.getcwd()
    project = _project(here)
    sessions = sorted(recent_sessions(roots), key=lambda info: not info.cwd or _project(info.cwd) != project)
    if not sessions:
        raise SessionError("No recent sessions found.")
    script = "from scripts_agent_export import _preview; import sys; _preview(*sys.argv[1:])"
    preview = f"{shlex.quote(sys.executable)} -c {shlex.quote(script)} {{1}} {{3}} {{4}} 2>&1"
    if shutil.which("bat"):
        preview += " | bat --language=markdown --color=always --style=plain --paging=never"
    result = subprocess.run(
        [
            fzf,
            "--delimiter=\t",
            "--with-nth=2",
            "--tiebreak=index",
            "--layout=reverse",
            "--prompt=session> ",
            "--header=Enter exports · Esc cancels",
            "--preview",
            preview,
            "--preview-window=right,55%,wrap",
        ],
        input="".join(_picker_row(info, here) + "\n" for info in sessions),
        stdout=subprocess.PIPE,
        text=True,
        check=False,
    )
    if result.returncode != 0 or not result.stdout.strip():
        raise typer.Exit(130 if result.returncode == 130 else 1)
    return Path(result.stdout.split("\t", 1)[0].strip())


# Command line -------------------------------------------------------------

FORMAT_SUFFIXES = {"markdown": ".md", "text": ".txt", "json": ".json"}
SUFFIX_FORMATS = {".md": "markdown", ".markdown": "markdown", ".txt": "text", ".json": "json"}


def _slug(text: str, limit: int = 60) -> str:
    ascii_text = unicodedata.normalize("NFKD", text).encode("ascii", "ignore").decode()
    slug = re.sub(r"[^a-z0-9]+", "-", ascii_text.lower()).strip("-")
    return slug if len(slug) <= limit else slug[:limit].rsplit("-", 1)[0]


def default_filename(info: SessionInfo, title: str, suffix: str = ".md") -> str:
    """DATE-TITLE.md, dated by when the session started."""

    date = (info.started or info.updated or datetime.now().astimezone()).strftime("%Y-%m-%d")
    return f"{date}-{_slug(title) or _slug(info.id[:8]) or 'session'}{suffix}"


def _same_source(candidate: Path, info: SessionInfo, output_format: str) -> bool:
    """Read provenance only from the generated header or the first JSON message."""
    if candidate.is_symlink() or not candidate.is_file():
        return False
    try:
        with candidate.open(encoding="utf-8") as handle:
            if output_format == "json":
                messages = json.load(handle)
                return isinstance(messages, list) and bool(messages) and _mapping(messages[0]).get("source") == str(info.path)
            markdown = output_format == "markdown"
            title, separator = handle.readline(), handle.readline()
            if (markdown and not title.startswith("# ")) or separator != "\n":
                return False
            session_line, log_line = _source_facts(info, markdown)
            for line in handle:
                if not line.strip():
                    break
                if line.rstrip("\n") == session_line:
                    return handle.readline().rstrip("\n") == log_line
    except (OSError, ValueError):
        pass
    return False


def _save_named(path: Path, info: SessionInfo, output_format: str, text: str) -> Path:
    """Claim new filenames exclusively. Publish complete exports by atomic replacement."""
    short_id = _slug(info.id[:8]) or "session"
    with TemporaryDirectory(dir=path.parent) as staging:
        pending = Path(staging) / "export"
        pending.write_text(text, encoding="utf-8")
        for index in count():
            candidate = path
            if index:
                suffix = short_id if index == 1 else f"{short_id}-{index}"
                candidate = path.with_stem(f"{path.stem}-{suffix}")
            try:
                candidate.touch(exist_ok=False)
            except FileExistsError:
                if not _same_source(candidate, info, output_format):
                    continue
                reserved = False
            else:
                reserved = True
            try:
                pending.replace(candidate)
            except OSError:
                if reserved:
                    candidate.unlink(missing_ok=True)
                raise
            return candidate


def _stdout_is_terminal() -> bool:
    return sys.stdout.isatty()


def _shown(path: Path) -> str:
    try:
        return str(path.resolve().relative_to(Path.cwd().resolve()))
    except ValueError:
        return _home(str(path))


app = typer.Typer(add_completion=False, rich_markup_mode=None, context_settings={"help_option_names": ["-h", "--help"]})


@app.command(epilog="Saves DATE-TITLE.md here, or writes to stdout when piped. The output filename sets the default format.")
def export(
    source: Annotated[str | None, typer.Argument(metavar="SESSION", help="Session ID or JSONL path.", show_default=False)] = None,
    last: Annotated[bool, typer.Option("--last", help="Use the latest interactive session in this project.")] = False,
    output: Annotated[
        str | None, typer.Option("--output", "-o", metavar="PATH", help="File, existing directory, or '-' for stdout.", show_default=False)
    ] = None,
    output_format: Annotated[
        str | None, typer.Option("--format", "-f", metavar="FORMAT", help="markdown, text, or json.", show_default=False)
    ] = None,
    tools: Annotated[
        str | None, typer.Option("--tools", metavar="MODE", help="none, summary (default), or full calls and results.", show_default=False)
    ] = None,
    single_file: Annotated[bool, typer.Option("--single-file", help="Export just the selected log.")] = False,
    strict: Annotated[bool, typer.Option("--strict", help="Cancel on completeness warnings.")] = False,
    activity: Annotated[bool | None, typer.Option("--activity/--no-activity", hidden=True)] = None,
    include_tools: Annotated[bool, typer.Option("--include-tools", hidden=True)] = False,
    single_session: Annotated[bool, typer.Option("--single-session/--no-single-session", hidden=True)] = False,
    no_strict: Annotated[bool, typer.Option("--no-strict", hidden=True)] = False,
) -> None:
    """Export a Claude, Codex or Antigravity conversation. Omit SESSION to browse recent sessions."""
    if last and source is not None:
        raise typer.BadParameter("Choose either SESSION or --last.", param_hint="--last")
    if tools is not None:
        if tools not in {"none", "summary", "full"}:
            raise typer.BadParameter("Choose none, summary, or full.", param_hint="--tools")
        if activity is not None or include_tools:
            raise typer.BadParameter("Choose --tools or the older activity and tool flags.", param_hint="--tools")
        include_tools = tools == "full"
        activity = tools == "summary"
    activity = activity is not False
    single_session = single_file or single_session
    strict = strict and not no_strict
    if output_format not in {None, *FORMAT_SUFFIXES}:
        raise typer.BadParameter("Choose markdown, text, or json", param_hint="--format")
    try:
        explicit = Path(output).expanduser() if output and output != "-" else None
        auto_name = explicit.is_dir() if explicit else output != "-" and _stdout_is_terminal()
        if explicit and not auto_name:
            output_format = output_format or SUFFIX_FORMATS.get(explicit.suffix.lower())
        output_format = output_format or "markdown"
        choose = last_session if last else pick_session
        path = resolve_session(source.strip()) if source is not None else choose()
        with warnings.catch_warnings(record=True) as caught:
            warnings.simplefilter("always", ExportWarning)
            session_format = detect_session_format(path)
            entries = list(
                conversation_entries(
                    path, single_session=single_session, session_format=session_format, include_tools=include_tools,
                    activity=activity and output_format != "json", models=output_format != "json",
                )
            )
            info = session_info(path, session_format)
            if not single_session:
                first_source = next((entry.source for entry in entries if isinstance(entry, Message) and entry.source), None)
                if first_source and Path(first_source) != path:
                    info = session_info(Path(first_source), session_format)
        diagnostics = list(dict.fromkeys(str(warning.message) for warning in caught))
        for diagnostic in diagnostics:
            typer.echo(f"Warning: {diagnostic}", err=True)
        if strict and diagnostics:
            raise SessionError("Export cancelled by --strict because completeness warnings occurred.")

        messages = [entry for entry in entries if isinstance(entry, Message)]
        info.title = session_title(info, messages)
        text = render(entries, output_format, info=info, activity=activity) + "\n"
        if not messages:
            typer.echo("No conversation messages found in this session.", err=True)
        if auto_name:
            name = default_filename(info, info.title, FORMAT_SUFFIXES[output_format])
            destination = _save_named((explicit or Path.cwd()) / name, info, output_format, text)
        elif explicit:
            destination = explicit
            resolved = destination.resolve()
            if resolved == path or resolved.suffix == ".jsonl":
                raise SessionError("Refusing to overwrite a session log; choose a .md, .txt, or .json output file.")
            destination.write_text(text, encoding="utf-8")
        else:
            typer.echo(text, nl=False)
            return
        tokens = len(text) // 4
        size = f"{tokens / 1000:.0f}k" if tokens >= 1000 else str(tokens)
        logs = len({m.source for m in messages if m.source}) or 1
        roles = Counter(m.role for m in messages)
        replies = "1 reply" if roles["AGENT"] == 1 else f"{roles['AGENT']} replies"
        details = " · ".join((
            AGENT_NAMES[session_format], _plural(logs, "log"), _plural(roles["USER"], "prompt"), replies, f"≈{size} tokens",
        ))
        typer.echo(f"Saved {_shown(destination)}\n{details}", err=True)
    except (SessionError, OSError) as exc:
        typer.echo(str(exc), err=True)
        raise typer.Exit(1) from exc


def main() -> None:
    app()


if __name__ == "__main__":
    main()
