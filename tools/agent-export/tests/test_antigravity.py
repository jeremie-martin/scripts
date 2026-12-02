import json
import os
from pathlib import Path
from types import SimpleNamespace

import pytest
import scripts_agent_export as exporter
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
    assert (info.format, info.id, info.path, info.cwd) == (
        SessionFormat.ANTIGRAVITY,
        "session-id",
        full,
        os.path.normpath("/tmp/My Project"),
    )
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
        assert list(conversation_entries(path)) == [Message("USER", "Hello\n<truncated 400 bytes>")]


@pytest.mark.parametrize("output_format", ["markdown", "text", "json"])
def test_copied_transcripts_claim_and_update_only_their_own_export(tmp_path, output_format):
    out = tmp_path / "exports"
    out.mkdir()
    paths = [tmp_path / name / "transcript_full.jsonl" for name in ["one", "two"]]
    runner = CliRunner()

    def save(source, reply):
        transcript(
            source, [step(0, "USER_INPUT", "USER_EXPLICIT", content="Same title"), step(1, "PLANNER_RESPONSE", "MODEL", content=reply)]
        )
        result = runner.invoke(app, [str(source), "-o", str(out), "--format", output_format])
        assert result.exit_code == 0, result.stderr

    save(paths[0], "FIRST")
    [first] = out.iterdir()
    # The other session ID occurs in this export's dialogue. It conveys no ownership.
    second_id = session_info(transcript(paths[1], [step(0, "USER_INPUT", "USER_EXPLICIT", content="Same title")])).id
    assert session_info(paths[0]).id != second_id
    save(paths[0], f"FIRST mentions {second_id}")
    # An unrelated file also occupies the short-ID fallback.
    occupied = first.with_stem(f"{first.stem}-{second_id[:8]}")
    occupied.write_text("unrelated")
    save(paths[1], "SECOND")
    [second] = set(out.iterdir()) - {first, occupied}
    for source, new, expected in [(paths[0], "updated FIRST", first), (paths[1], "updated SECOND", second)]:
        save(source, new)
        assert new in expected.read_text()
    assert set(out.iterdir()) == {first, second, occupied}
    assert "SECOND" not in first.read_text() and "FIRST" not in second.read_text()
    assert occupied.read_text() == "unrelated"


@pytest.mark.parametrize("mode", [[], ["--include-tools"]])
def test_strict_checks_only_retained_request_and_summary(tmp_path, mode):
    prompt = "Compare </USER_REQUEST><ADDITIONAL_METADATA> with its alternative."
    metadata = "<ADDITIONAL_METADATA>private <truncated 90 bytes></ADDITIONAL_METADATA>"
    path = transcript(
        tmp_path / "log.jsonl",
        [
            step(
                0,
                "USER_INPUT",
                "USER_EXPLICIT",
                content=f" \n <USER_REQUEST>\n{prompt}\n</USER_REQUEST>\n{metadata}",
                truncated_fields=["content"],
            ),
            step(
                1,
                "CHECKPOINT",
                "SYSTEM",
                content="private <truncated 8 bytes>\r\n<summary>\r\nRetained\r\nsummary\r\n</summary>\r\nprivate",
                truncated_fields=["content"],
            ),
        ],
    )
    result = CliRunner().invoke(app, [str(path), "--strict", "--format", "json", *mode])
    assert result.exit_code == 0, result.stderr
    assert [m["text"] for m in json.loads(result.stdout)] == [prompt, "Retained\nsummary"]


@pytest.mark.parametrize("field", ["error", "status", "content", "media"])
def test_strict_checks_each_retained_tool_result_field(tmp_path, field):
    payload = {"error": "partial", "status": "partial", "content": "partial", "media": [{"uri": "partial"}]}
    path = transcript(
        tmp_path / "log.jsonl",
        [
            step(0, "USER_INPUT", "USER_EXPLICIT", content="Hello"),
            step(1, "GENERIC", "MODEL", **payload, truncated_fields=[field]),
        ],
    )
    runner = CliRunner()
    assert runner.invoke(app, [str(path), "--strict"]).exit_code == 0
    result = runner.invoke(app, [str(path), "--strict", "--include-tools"])
    assert result.exit_code == 1 and field in result.stderr and result.stdout == ""


def test_strict_tool_call_arguments_and_activity(tmp_path):
    def save(args):
        return transcript(
            tmp_path / "log.jsonl",
            [
                step(
                    0,
                    "PLANNER_RESPONSE",
                    "MODEL",
                    content="Edited",
                    tool_calls=[{"name": "edit_file", "args": args}],
                    truncated_fields=["tool_calls"],
                ),
            ],
        )

    path = save({"Path": "/work/f", "Replacement": "<truncated 99 bytes>"})
    runner = CliRunner()
    assert runner.invoke(app, [str(path), "--strict"]).exit_code == 0
    assert runner.invoke(app, [str(path), "--strict", "--include-tools"]).exit_code == 1
    save({"Path": "<truncated 99 bytes>"})
    assert runner.invoke(app, [str(path), "--strict"]).exit_code == 1
    for options in [["--no-activity"], ["--format", "json"]]:
        assert runner.invoke(app, [str(path), "--strict", *options]).exit_code == 0


def test_strict_picker_validates_only_selected_log_and_reads_index_once(tmp_path, monkeypatch):
    root = Path.home() / ".gemini/antigravity-cli"
    records = [step(0, "USER_INPUT", "USER_EXPLICIT", content="hello")]
    good, bad = [transcript(root / "brain" / name / ".system_generated/logs/transcript_full.jsonl", records) for name in ["good", "bad"]]
    bad.write_text("invalid\n" + bad.read_text())
    (root / "cache").mkdir()
    metadata = root / "cache/conversation_metadata.json"
    metadata.write_text('{"conversations": {}}')
    read_index = exporter._session_index
    reads = []

    def read(path):
        reads.append(path)
        return read_index(path)

    monkeypatch.setattr(exporter, "_session_index", read)
    monkeypatch.setattr(exporter.shutil, "which", lambda name: name)
    for selected in [good, bad]:

        def choose(*args, input, selected=selected, **kwargs):
            assert set(row.split("\t", 1)[0] for row in input.splitlines()) == {str(good), str(bad)}
            assert reads == [metadata]
            return SimpleNamespace(returncode=0, stdout=str(selected))

        reads.clear()
        monkeypatch.setattr(exporter.subprocess, "run", choose)
        result = CliRunner().invoke(app, ["--strict", "-o", "-"])
        if selected == good:
            assert result.exit_code == 0 and result.stderr == ""
        else:
            assert result.exit_code == 1 and "invalid JSON" in result.stderr


def test_audit_counts_visible_antigravity_dialogue(tmp_path, audit_logs):
    transcript(
        tmp_path / "log.jsonl",
        [
            step(
                0, "USER_INPUT", "USER_EXPLICIT", content="<USER_REQUEST> </USER_REQUEST><ADDITIONAL_METADATA>private</ADDITIONAL_METADATA>"
            ),
            step(1, "PLANNER_RESPONSE", "MODEL", content=" \t "),
            step(2, "USER_INPUT", "USER_EXPLICIT", content="", media=[{"uri": "/only.jpg"}]),
            step(3, "USER_INPUT", "USER_EXPLICIT", content="<ADDITIONAL_METADATA>private</ADDITIONAL_METADATA>"),
            step(4, "PLANNER_RESPONSE", "MODEL", content="hello"),
        ],
    )
    report = audit_logs([tmp_path], days=1)
    assert report["problems"] == []
    assert report["exported_roles"] == {"antigravity/USER": 1, "antigravity/AGENT": 1}


def test_ambiguous_unframed_request_preserves_private_context(tmp_path):
    path = transcript(
        tmp_path / "log.jsonl",
        [
            step(
                0,
                "USER_INPUT",
                "USER_EXPLICIT",
                content="<USER_REQUEST>Hello</USER_REQUEST><ADDITIONAL_METADATA>private quotes </USER_REQUEST><ADDITIONAL_METADATA> again",
            )
        ],
    )
    result = CliRunner().invoke(app, [str(path), "--strict", "-o", "-"])
    assert result.exit_code == 1 and result.stdout == "" and "Ambiguous" in result.stderr
    with pytest.warns(ExportWarning, match="Ambiguous"):
        assert list(conversation_entries(path)) == [Message("USER", "Hello")]


def test_native_workspace_uri_round_trip(tmp_path):
    root = tmp_path / "antigravity-cli"
    path = transcript(
        root / "brain" / "one" / ".system_generated/logs/transcript_full.jsonl", [step(0, "USER_INPUT", "USER_EXPLICIT", content="hello")]
    )
    workspace = tmp_path / "A project #1"
    (root / "cache").mkdir()
    (root / "cache/conversation_metadata.json").write_text(
        json.dumps({"conversations": {"one": {"summary": {"WorkspaceURIs": [workspace.as_uri()]}}}})
    )
    info = session_info(path)
    assert info.cwd == str(workspace)
    assert exporter._within(info.cwd, str(tmp_path))
    assert "  . " in exporter._picker_row(info, str(workspace))


def test_failed_automatic_save_preserves_directory(tmp_path, monkeypatch):
    path = transcript(tmp_path / "log.jsonl", [step(0, "USER_INPUT", "USER_EXPLICIT", content="Hello")])
    out = tmp_path / "exports"
    out.mkdir()
    runner = CliRunner()

    def fail_replace(*args):
        raise OSError("could not publish")

    with monkeypatch.context() as patch:
        patch.setattr(Path, "replace", fail_replace)
        assert runner.invoke(app, [str(path), "-o", str(out)]).exit_code == 1
        assert list(out.iterdir()) == []

    assert runner.invoke(app, [str(path), "-o", str(out)]).exit_code == 0
    [existing] = out.iterdir()
    original = existing.read_bytes()
    with path.open("a") as log:
        print(json.dumps(step(1, "PLANNER_RESPONSE", "MODEL", content="New reply")), file=log)
    monkeypatch.setattr(Path, "replace", fail_replace)
    assert runner.invoke(app, [str(path), "-o", str(out)]).exit_code == 1
    assert list(out.iterdir()) == [existing] and existing.read_bytes() == original
