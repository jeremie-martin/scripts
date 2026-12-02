import json
from pathlib import Path

import pytest
from scripts_agent_export import (
    ExportWarning,
    Message,
    ModelChange,
    SessionFormat,
    ToolUse,
    app,
    conversation_entries,
    detect_session_format,
    recent_sessions,
    resolve_session,
    session_info,
)
from typer.testing import CliRunner


def step(index, kind, source, **fields):
    return {"step_index": index, "type": kind, "source": source, "status": "DONE", "created_at": "2026-12-01T13:00:00Z", **fields}


def transcript(path, records):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("".join(json.dumps(record) + "\n" for record in records))
    return path


def test_export_antigravity_transcript(tmp_path):
    request = "<USER_REQUEST>\nExplain </USER_REQUEST> tags.\n</USER_REQUEST>\n<ADDITIONAL_METADATA>private</ADDITIONAL_METADATA>"
    call = {"name": "edit_file", "args": {"Path": "/project/file.txt", "Replacement": "edited"}}
    path = transcript(
        tmp_path / "copied.jsonl",
        [
            step(0, "USER_INPUT", "USER_EXPLICIT", content=request, media=[{"mime_type": "image/jpeg", "uri": "/example.jpg"}]),
            step(1, "SYSTEM_MESSAGE", "SYSTEM", content="private"),
            step(2, "PLANNER_RESPONSE", "MODEL", model="gemini", content="I'll check.", thinking="private", tool_calls=[call]),
            step(
                3, "GENERIC", "MODEL", content="tool output", error="tool error", media=[{"mime_type": "image/png", "uri": "data:private"}]
            ),
            step(4, "CHECKPOINT", "SYSTEM", content="private\n<summary>\nChanges so far\n</summary>\nprivate"),
            step(5, "PLANNER_RESPONSE", "MODEL", model="gemini", content="Done"),
        ],
    )
    assert detect_session_format(path) is SessionFormat.ANTIGRAVITY
    entries = list(conversation_entries(path))
    assert entries == [
        Message("USER", "Explain </USER_REQUEST> tags.\n\n[image: /example.jpg]"),
        ModelChange("gemini"),
        Message("AGENT", "I'll check."),
        ToolUse("edit", "edit_file", ("/project/file.txt",)),
        Message("SUMMARY", "Changes so far"),
        ModelChange("gemini"),
        Message("AGENT", "Done"),
    ]
    result = CliRunner().invoke(app, [str(path), "--include-tools", "--format", "json", "--strict", "-o", "-"])
    assert result.exit_code == 0, result.stderr
    assert "private" not in result.stdout
    messages = json.loads(result.stdout)
    assert [(m["role"], m["line"]) for m in messages] == [
        ("USER", 1),
        ("AGENT", 3),
        ("TOOL_CALL", 3),
        ("TOOL_RESULT", 4),
        ("SUMMARY", 5),
        ("AGENT", 6),
    ]
    assert all(m["source"] == str(path) and m["timestamp"] == "2026-12-01T13:00:00Z" for m in messages)
    assert json.loads(messages[2]["text"]) == call
    assert json.loads(messages[3]["text"]) == {
        "step_index": 3,
        "status": "DONE",
        "content": "tool output",
        "error": "tool error",
        "media": ["[image: embedded attachment; see source log]"],
    }


def test_antigravity_discovery_and_picker_metadata(tmp_path):
    root = tmp_path / ".gemini" / "antigravity-cli"
    logs = root / "brain" / "session-id" / ".system_generated" / "logs"
    records = [step(0, "USER_INPUT", "USER_EXPLICIT", content="<USER_REQUEST>Hello</USER_REQUEST>")]
    compact = transcript(logs / "transcript.jsonl", records)
    full = transcript(logs / "transcript_full.jsonl", records)
    transcript(root / "history.jsonl", [{"sessionId": "session-id", "content": "irrelevant"}])
    internal = root / "brain" / "internal-id" / ".system_generated" / "logs" / "transcript_full.jsonl"
    transcript(internal, records)
    (root / "cache").mkdir()
    metadata = root / "cache" / "conversation_metadata.json"
    metadata.write_text(
        json.dumps(
            {
                "conversations": {
                    "session-id": {"summary": {"Title": "Project notes", "WorkspaceURIs": ["file:///tmp/My%20Project"]}},
                    "internal-id": {"is_internal": True},
                }
            }
        )
    )

    assert resolve_session("session-id", [root]) == full
    [info] = recent_sessions([root])
    assert (info.format, info.id, info.path, info.cwd) == (SessionFormat.ANTIGRAVITY, "session-id", full, "/tmp/My Project")
    assert (info.title, info.first_prompt) == ("Project notes", "Hello")
    assert info.started.timestamp() == 1796130000
    assert info.updated is not None

    full.unlink()
    metadata.unlink()
    assert resolve_session("session-id", [root]) == compact
    info = session_info(compact)
    assert (info.title, info.first_prompt, info.id) == (None, "Hello", "session-id")


@pytest.mark.parametrize(
    ("record", "warning"),
    [
        (step(1, "USER_INPUT", "USER_EXPLICIT", content="hello"), "skips 1 step"),
        (step(0, "USER_INPUT", "USER_EXPLICIT", content="hello", truncated_fields=["content"]), "truncated"),
        (step(1, "NEW_TYPE", "MODEL", content="private"), "Unsupported Antigravity step"),
    ],
)
def test_antigravity_strict_preserves_destination(tmp_path: Path, record: dict, warning: str):
    initial = [step(0, "USER_INPUT", "USER_EXPLICIT", content="hello")] if record["type"] == "NEW_TYPE" else []
    path = transcript(tmp_path / "transcript.jsonl", [*initial, record])
    destination = tmp_path / "export.md"
    destination.write_text("original")
    result = CliRunner().invoke(app, [str(path), "--strict", "-o", str(destination)])
    assert result.exit_code == 1 and warning in result.stderr
    assert destination.read_text() == "original"


def test_antigravity_truncation_only_in_hidden_fields(tmp_path):
    path = transcript(
        tmp_path / "compact.jsonl",
        [
            step(0, "PLANNER_RESPONSE", "MODEL", content="Answer", thinking="...", truncated_fields=["thinking"]),
            step(1, "GENERIC", "MODEL", content="...", truncated_fields=["content"]),
        ],
    )
    result = CliRunner().invoke(app, [str(path), "--strict", "-o", "-"])
    assert result.exit_code == 0 and result.stderr == ""
    with pytest.warns(ExportWarning, match="truncated Antigravity GENERIC"):
        list(conversation_entries(path, include_tools=True))


def test_antigravity_compact_request_with_missing_boundary(tmp_path):
    path = transcript(
        tmp_path / "transcript.jsonl",
        [
            step(
                0,
                "USER_INPUT",
                "USER_EXPLICIT",
                content="<USER_REQUEST>Hello\n<truncated 400 bytes>\nprivate\n</ADDITIONAL_METADATA>",
                truncated_fields=["content"],
            ),
        ],
    )
    with pytest.warns(ExportWarning, match="truncated"):
        assert list(conversation_entries(path)) == [Message("USER", "Hello")]
