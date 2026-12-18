import json
from pathlib import Path

import pytest
import scripts_agent_export
from scripts_agent_export import (
    ExportWarning,
    Message,
    ModelChange,
    SessionError,
    SessionFormat,
    ToolUse,
    app,
    codex_continuation_paths,
    continuation_paths,
    conversation_from,
    detect_session_format,
    entries_from,
    messages_from,
    recent_sessions,
    render,
    resolve_session,
    session_info,
)
from typer.testing import CliRunner


def write_jsonl(path: Path, records: list[dict[str, object]]) -> Path:
    path.write_text("\n".join(json.dumps(record) for record in records) + "\n")
    return path


def test_claude_export_keeps_human_and_text_blocks_only(tmp_path: Path) -> None:
    path = write_jsonl(
        tmp_path / "claude.jsonl",
        [
            {"type": "file-history-snapshot", "snapshot": {}},
            {"type": "user", "isMeta": True, "message": {"content": [{"type": "text", "text": "hidden"}]}},
            {
                "type": "user",
                "origin": {"kind": "task-notification"},
                "message": {"content": [{"type": "text", "text": "<task-notification>hidden</task-notification>"}]},
            },
            {"type": "user", "origin": {"kind": "human"}, "message": {"content": [{"type": "text", "text": "Hello"}]}},
            {
                "type": "assistant",
                "message": {
                    "content": [
                        {"type": "thinking", "thinking": "private"},
                        {"type": "text", "text": "Visible answer"},
                        {"type": "tool_use", "name": "Read"},
                    ]
                },
            },
            {"type": "user", "message": {"content": [{"type": "tool_result", "content": "private"}]}},
            {"type": "assistant", "message": {"content": [{"type": "text", "text": "Done"}]}},
        ],
    )

    assert detect_session_format(path) is SessionFormat.CLAUDE
    assert list(messages_from(path)) == [Message("USER", "Hello"), Message("AGENT", "Visible answer"), Message("AGENT", "Done")]


def test_codex_export_ignores_setup_reasoning_and_tools(tmp_path: Path) -> None:
    path = write_jsonl(
        tmp_path / "rollout-2026-session-id.jsonl",
        [
            {"type": "session_meta", "payload": {"session_id": "session-id", "originator": "codex-tui"}},
            {
                "type": "response_item",
                "payload": {"type": "message", "role": "developer", "content": [{"type": "input_text", "text": "private"}]},
            },
            {
                "type": "response_item",
                "payload": {"type": "message", "role": "user", "content": [{"type": "input_text", "text": "<environment_context>private"}]},
            },
            {
                "type": "response_item",
                "payload": {
                    "type": "message",
                    "role": "assistant",
                    "phase": "analysis",
                    "content": [{"type": "output_text", "text": "private"}],
                },
            },
            {
                "type": "response_item",
                "payload": {"type": "reasoning", "summary": [{"type": "summary_text", "text": "private"}]},
            },
            {
                "type": "response_item",
                "payload": {"type": "message", "role": "user", "content": [{"type": "input_text", "text": "Hello Codex"}]},
            },
            {
                "type": "response_item",
                "payload": {
                    "type": "message",
                    "role": "assistant",
                    "content": [{"type": "output_text", "text": "Visible reply"}, {"type": "output_image", "url": "private"}],
                },
            },
            {"type": "event_msg", "payload": {"type": "custom_tool_call_output", "output": "private"}},
        ],
    )

    assert detect_session_format(path) is SessionFormat.CODEX
    assert render(messages_from(path), "text") == "USER:\nHello Codex\n\nAGENT:\nVisible reply\n\n[output_image: private]"


def test_resolve_session_matches_filename_and_reports_ambiguity(tmp_path: Path) -> None:
    claude = tmp_path / ".claude"
    codex = tmp_path / ".codex"
    claude.mkdir()
    codex.mkdir()
    first = write_jsonl(claude / "session-id.jsonl", [{"type": "user", "message": {"content": "hello"}}])

    assert resolve_session("session-id", (claude, codex)) == first.resolve()

    write_jsonl(codex / "rollout-session-id.jsonl", [{"type": "session_meta", "payload": {"originator": "codex-tui"}}])
    with pytest.raises(SessionError, match="Multiple sessions"):
        resolve_session("session-id", (claude, codex))


def test_resolve_session_prefers_canonical_filename_over_metadata_matches(tmp_path: Path) -> None:
    claude = tmp_path / ".claude"
    claude.mkdir()
    canonical = write_jsonl(claude / "session-id.jsonl", [{"type": "user", "message": {"content": "hello"}}])
    write_jsonl(
        claude / "subagent.jsonl",
        [{"type": "user", "sessionId": "session-id", "message": {"content": "copied metadata"}}],
    )

    assert resolve_session("session-id", (claude,)) == canonical.resolve()


def test_resolve_session_accepts_explicit_path(tmp_path: Path) -> None:
    path = write_jsonl(tmp_path / "direct.jsonl", [])
    assert resolve_session(str(path)) == path.resolve()


def claude(role: str, content: object, **metadata: object) -> dict:
    return {"type": role, "message": {"content": content}, **metadata}


def response(kind: str, **payload: object) -> dict:
    return {"type": "response_item", "payload": {"type": kind, **payload}}


def event(kind: str, **payload: object) -> dict:
    return {"type": "event_msg", "payload": {"type": kind, **payload}}


def test_strict_session_lookup_ignores_corrupt_unrelated_logs_and_tool_ids(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    path = write_jsonl(
        tmp_path / "renamed.jsonl",
        [
            {"type": "session_meta", "payload": {"id": "session-id", "originator": "codex-tui"}},
            response("message", role="user", content="Hello"),
        ],
    )
    bad = tmp_path / "unrelated.jsonl"
    bad.write_text('{"truncated":\n')
    monkeypatch.setattr(scripts_agent_export, "resolve_session", lambda source: resolve_session(source, (tmp_path,)))
    result = CliRunner().invoke(app, ["session-id", "--strict", "-o", "-"])
    assert result.exit_code == 0, result.stderr
    assert "Hello" in result.stdout
    assert result.stderr == ""

    write_jsonl(bad, [response("custom_tool_call", id="session-id")])
    assert resolve_session("session-id", (tmp_path,)) == path


def test_commands_questions_answers_plan_and_approval(tmp_path: Path) -> None:
    question = {"question": "Which color?", "options": [{"label": "Blue", "description": "Cool"}, {"label": "Red"}]}
    path = write_jsonl(
        tmp_path / "session.jsonl",
        [
            claude("user", "<command-name>/plan</command-name><command-args>Build a clock.\nInclude alarms.</command-args>"),
            claude("assistant", [{"type": "tool_use", "id": "q", "name": "AskUserQuestion", "input": {"questions": [question]}}]),
            claude(
                "user",
                [{"type": "tool_result", "tool_use_id": "q", "content": "tool wrapper"}],
                toolUseResult={"questions": [question], "answers": {"Which color?": "Green, actually"}},
            ),
            claude("assistant", [{"type": "tool_use", "id": "p", "name": "ExitPlanMode", "input": {"plan": "Make a green clock."}}]),
            claude("user", [{"type": "tool_result", "tool_use_id": "p", "content": "User has approved your plan. More plumbing."}]),
            claude("assistant", [{"type": "tool_use", "id": "edit", "name": "Write", "input": {"content": "private code"}}]),
            claude("user", [{"type": "tool_result", "tool_use_id": "edit", "content": "private code"}]),
        ],
    )
    assert list(messages_from(path)) == [
        Message("USER", "/plan\n\nBuild a clock.\nInclude alarms."),
        Message("AGENT", "Which color?\n- Blue: Cool\n- Red"),
        Message("USER", "Which color?\nGreen, actually"),
        Message("AGENT", "Proposed plan:\n\nMake a green clock."),
        Message("USER", "Approved the plan."),
    ]


def test_human_meta_and_unknown_origin_are_preserved(tmp_path: Path) -> None:
    path = write_jsonl(
        tmp_path / "session.jsonl",
        [
            claude("user", "Please stop", isMeta=True, origin={"kind": "human"}),
            claude("user", "Queued reply", origin={"kind": "future-human-kind"}),
            claude("user", "Internal context", isMeta=True),
            claude("user", "Task finished", origin={"kind": "task-notification"}),
        ],
    )
    assert list(messages_from(path)) == [Message("USER", "Please stop"), Message("USER", "Queued reply")]


def test_mixed_setup_and_user_prompt_preserves_prompt(tmp_path: Path) -> None:
    path = write_jsonl(
        tmp_path / "session.jsonl",
        [
            response(
                "message",
                role="user",
                content=[
                    {"type": "input_text", "text": "<environment_context>cwd</environment_context>\nActual request"},
                    {"type": "input_text", "text": "Another instruction"},
                ],
            )
        ],
    )
    assert list(messages_from(path)) == [Message("USER", "Actual request\n\nAnother instruction")]


def test_summaries_and_command_output_are_labelled(tmp_path: Path) -> None:
    summary = "This session is being continued from a previous conversation.\nSummary: clock built."
    path = write_jsonl(
        tmp_path / "session.jsonl",
        [
            claude("user", summary),
            {"type": "system", "subtype": "away_summary", "content": "Work recap"},
            claude("user", "<local-command-stdout>Enabled plan mode</local-command-stdout>"),
        ],
    )
    assert list(messages_from(path)) == [
        Message("SUMMARY", summary),
        Message("SUMMARY", "Work recap"),
        Message("NOTICE", "Enabled plan mode"),
    ]


@pytest.mark.parametrize("name", ["request_user_input", "functions.request_user_input", "request_user_input_async"])
def test_codex_questions_and_answers(tmp_path: Path, name: str) -> None:
    args = {"questions": [{"id": "color", "title": "Which color?", "options": ["Blue", "Green"]}]}
    path = write_jsonl(
        tmp_path / "session.jsonl",
        [
            response("function_call", name=name, call_id="q", arguments=json.dumps(args)),
            response("function_call_output", call_id="q", output=json.dumps({"answers": {"color": {"answers": ["Green"]}}})),
        ],
    )
    assert list(messages_from(path)) == [Message("AGENT", "Which color?\n- Blue\n- Green"), Message("USER", "Which color?\nGreen")]


def test_async_ack_is_not_user_approval(tmp_path: Path) -> None:
    path = write_jsonl(
        tmp_path / "session.jsonl",
        [
            response("function_call", name="request_user_input_async", call_id="q", arguments='{"questions":[{"title":"Proceed?"}]}'),
            response("function_call_output", call_id="q", output='{"accepted":true}'),
            response("message", role="user", content="No, wait."),
        ],
    )
    assert list(messages_from(path)) == [Message("AGENT", "Proceed?"), Message("USER", "No, wait.")]


def test_refusal_and_unfamiliar_dialogue_result_survive(tmp_path: Path) -> None:
    path = write_jsonl(
        tmp_path / "session.jsonl",
        [
            claude("assistant", [{"type": "tool_use", "id": "p", "name": "ExitPlanMode", "input": {"plan": "Do it"}}]),
            claude("user", [{"type": "tool_result", "tool_use_id": "p", "content": "User rejected this plan: use blue."}]),
        ],
    )
    assert "User rejected this plan: use blue." in render(messages_from(path))
    assert "Approved" not in render(messages_from(path))


def test_codex_mirrors_are_deduplicated_but_repeated_user_text_is_not(tmp_path: Path) -> None:
    records = []
    for _ in range(2):
        records.extend(
            [
                response("message", role="user", content="yes"),
                event("user_message", message="yes"),
                event("item_completed", item={"type": "UserMessage", "content": [{"type": "text", "text": "yes"}]}),
            ]
        )
    records.extend(
        [
            event("agent_message", message="Done"),
            response("message", role="assistant", content="Done"),
            event("item_completed", item={"type": "AgentMessage", "content": [{"type": "Text", "text": "Done"}]}),
            event("task_complete", last_agent_message="Done"),
            event("agent_message", message="Only in event"),
            event("item_completed", item={"type": "AgentMessage", "content": [{"type": "Text", "text": "Only in item"}]}),
            event("task_complete", last_agent_message="Only in completion"),
        ]
    )
    path = write_jsonl(tmp_path / "session.jsonl", records)
    assert list(messages_from(path)) == [
        Message("USER", "yes"),
        Message("USER", "yes"),
        Message("AGENT", "Done"),
        Message("AGENT", "Only in event"),
        Message("AGENT", "Only in item"),
        Message("AGENT", "Only in completion"),
    ]


def test_attachment_reference_survives_without_binary_or_mirror_duplicate(tmp_path: Path) -> None:
    path = write_jsonl(
        tmp_path / "session.jsonl",
        [
            response(
                "message",
                role="user",
                content=[
                    {"type": "input_text", "text": "Look at this"},
                    {"type": "input_image", "image_url": "data:image/png;base64,SECRET_BINARY"},
                ],
            ),
            event("user_message", message="Look at this", images=["SECRET_BINARY"]),
        ],
    )
    messages = list(messages_from(path))
    assert len(messages) == 1
    assert "embedded attachment" in messages[0].text
    assert "SECRET_BINARY" not in messages[0].text


def test_compaction_does_not_replay_history_but_recovers_missing_messages(tmp_path: Path) -> None:
    history = [
        {"type": "message", "role": "user", "content": "Original"},
        {"type": "message", "role": "user", "content": "Recovered"},
        {"type": "compaction", "encrypted_content": "SECRET"},
    ]
    path = write_jsonl(
        tmp_path / "session.jsonl",
        [
            response("message", role="user", content="Original"),
            {"type": "compacted", "payload": {"message": "Readable summary", "replacement_history": history}},
            {"type": "compacted", "payload": {"message": "", "replacement_history": history}},
        ],
    )
    messages = list(messages_from(path))
    assert [m.text for m in messages if m.role == "USER"] == ["Original", "Recovered"]
    assert Message("SUMMARY", "Readable summary") in messages
    assert "No readable summary" in messages[-1].text
    assert "SECRET" not in render(messages)


def test_continuations_both_directions_deduplicate_by_uuid_only(tmp_path: Path) -> None:
    first = write_jsonl(
        tmp_path / "first.jsonl",
        [
            claude("user", "Original", uuid="original"),
            claude("user", "Repeated", uuid="shared"),
            {"type": "continued-in", "sessionId": "first", "continuedInSessionId": "second"},
        ],
    )
    second = write_jsonl(
        tmp_path / "second.jsonl",
        [
            claude("user", "Repeated", uuid="shared"),
            claude("user", "Repeated", uuid="new"),
        ],
    )
    assert continuation_paths(first) == continuation_paths(second) == [first, second]
    assert [m.text for m in conversation_from(second) if m.role == "USER"] == ["Original", "Repeated", "Repeated"]
    assert len(list(conversation_from(second, single_session=True))) == 2


def test_missing_continuation_warns(tmp_path: Path) -> None:
    path = write_jsonl(
        tmp_path / "first.jsonl",
        [
            claude("user", "Original"),
            {"type": "continued-in", "sessionId": "first", "continuedInSessionId": "missing"},
        ],
    )
    with pytest.warns(ExportWarning, match="Linked session is missing"):
        assert continuation_paths(path) == [path]


def test_continuation_cycle_fails(tmp_path: Path) -> None:
    path = write_jsonl(
        tmp_path / "first.jsonl",
        [
            {"type": "continued-in", "sessionId": "first", "continuedInSessionId": "second"},
            {"type": "continued-in", "sessionId": "second", "continuedInSessionId": "first"},
        ],
    )
    with pytest.raises(SessionError, match="Cyclic"):
        continuation_paths(path)


def codex_rollout(path: Path, records: list[dict], *, day: str, base: str | None = None, session_id: str = "thread") -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    meta = {"id": session_id, "originator": "codex-tui", "timestamp": f"2026-10-{day}T10:00:00Z"}
    if base:
        meta["history_base"] = {"thread_id": base, "end_ordinal_exclusive": 3, "end_byte_offset": 100}
    return write_jsonl(path, [{"type": "session_meta", "payload": meta}, *records])


def test_codex_resumes_across_dates_keep_history_and_source_locations(tmp_path: Path) -> None:
    root = tmp_path / ".codex"
    first = codex_rollout(
        root / "sessions/2026/10/01/rollout-2026-10-01-thread.jsonl",
        [
            event("task_started", turn_id="first-turn"),
            response("message", id="u1", role="user", content="Original"),
            {**response("message", id="a1", role="assistant", content="Done"), "ordinal": 4},
        ],
        day="01",
    )
    second = codex_rollout(
        root / "sessions/2026/10/02/rollout-2026-10-02-thread_resume1.jsonl",
        [
            event("task_started", turn_id="second-turn"),
            {**response("message", id="u2", role="user", content="Continue"), "ordinal": 4},
            {
                "type": "compacted",
                "payload": {"replacement_history": [{"type": "message", "role": "user", "content": "Original"}]},
            },
            response("message", id="a2", role="assistant", content="Done"),
        ],
        day="02",
        base="thread",
    )
    third = codex_rollout(
        root / "archived_sessions/rollout-2026-10-03-thread_resume2.jsonl",
        [event("task_started", turn_id="third-turn"), response("message", role="user", content="Latest")],
        day="03",
        base="thread",
    )
    codex_rollout(
        first.parent / "rollout-2026-10-01-fork.jsonl",
        [response("message", role="user", content="Separate fork")],
        day="01",
        base="thread",
        session_id="fork",
    )
    expected = [
        Message("USER", "Original"), Message("AGENT", "Done"), Message("USER", "Continue"),
        Message("AGENT", "Done"), Message("USER", "Latest"),
    ]
    assert resolve_session("thread", [root]) == first
    for selected in (first, second, third):
        assert codex_continuation_paths(selected) == [first, second, third]
        messages = [m for m in conversation_from(selected) if m.role in {"USER", "AGENT"}]
        assert messages == expected
        assert [(m.source, m.line) for m in messages] == [
            (str(first), 3), (str(first), 4), (str(second), 3), (str(second), 5), (str(third), 3),
        ]
    assert [m.text for m in conversation_from(first, single_session=True)] == ["Original", "Done"]
    result = CliRunner().invoke(app, [str(third)])
    assert result.exit_code == 0
    assert "2026-10-01" in result.stdout
    assert "Latest" in result.stdout
    assert "earlier exchanges retained" in result.stdout


def test_codex_resume_preserves_question_lookup_and_mirror_deduplication(tmp_path: Path) -> None:
    first = codex_rollout(
        tmp_path / "rollout-2026-10-01-thread.jsonl",
        [
            event("task_started", turn_id="turn"),
            response("message", role="assistant", content="Picking a color"),
            response(
                "function_call", name="request_user_input", call_id="q",
                arguments=json.dumps({"questions": [{"id": "color", "title": "Which color?"}]}),
            ),
        ],
        day="01",
    )
    codex_rollout(
        tmp_path / "rollout-2026-10-02-thread_resume.jsonl",
        [
            event("agent_message", message="Picking a color"),
            response("function_call_output", call_id="q", output=json.dumps({"answers": {"color": {"answers": ["Green"]}}})),
        ],
        day="02",
        base="thread",
    )
    assert [m for m in conversation_from(first) if m.role != "NOTICE"] == [
        Message("AGENT", "Picking a color"), Message("AGENT", "Which color?"), Message("USER", "Which color?\nGreen"),
    ]


def test_codex_resume_missing_base_warns_and_strict_refuses_output(tmp_path: Path) -> None:
    path = codex_rollout(
        tmp_path / "rollout-2026-10-02-thread_resume.jsonl",
        [response("message", role="user", content="Latest")],
        day="02",
        base="thread",
    )
    assert resolve_session("thread", [tmp_path]) == path
    with pytest.warns(ExportWarning, match="linked Codex history is missing"):
        assert [m.text for m in conversation_from(path)] == ["Latest"]
    output = tmp_path / "out.md"
    result = CliRunner().invoke(app, [str(path), "--strict", "-o", str(output)])
    assert result.exit_code == 1
    assert not output.exists()
    assert "linked Codex history is missing" in result.stderr
    assert CliRunner().invoke(app, [str(path), "--strict", "--single-session"]).exit_code == 0


def test_codex_unlinked_logs_with_same_id_remain_ambiguous(tmp_path: Path) -> None:
    first = codex_rollout(tmp_path / "rollout-2026-10-01-thread.jsonl", [], day="01")
    codex_rollout(tmp_path / "rollout-2026-10-02-thread_other.jsonl", [], day="02")
    with pytest.raises(SessionError, match="Multiple sessions"):
        resolve_session("thread", [tmp_path])
    with pytest.raises(SessionError, match="Ambiguous Codex"):
        list(conversation_from(first))
    assert list(conversation_from(first, single_session=True)) == []


def test_unknown_conversation_block_warns_and_preserves_text(tmp_path: Path) -> None:
    path = write_jsonl(
        tmp_path / "session.jsonl",
        [
            response(
                "message",
                role="user",
                content=[
                    {"type": "future_text", "text": "Important request"},
                ],
            )
        ],
    )
    with pytest.warns(ExportWarning, match="future_text"):
        assert "Important request" in render(messages_from(path))


def test_source_locations_and_formats(tmp_path: Path) -> None:
    path = write_jsonl(tmp_path / "session.jsonl", [claude("user", "Hello", timestamp="2026-09-10T10:00:00Z")])
    messages = list(messages_from(path))
    assert json.loads(render(messages, "json")) == [
        {
            "role": "USER",
            "text": "Hello",
            "source": str(path),
            "line": 1,
            "timestamp": "2026-09-10T10:00:00Z",
        }
    ]
    assert render(messages, "markdown") == "## User\n\nHello"


def test_cli_warns_for_corrupt_logs_and_strict_prevents_output(tmp_path: Path) -> None:
    from typer.testing import CliRunner

    path = write_jsonl(tmp_path / "session.jsonl", [claude("user", "Hello")])
    with path.open("a") as handle:
        handle.write('{"truncated":')
    runner = CliRunner()
    result = runner.invoke(app, [str(path), "--single-session"])
    assert result.exit_code == 0
    assert "Hello" in result.stdout
    assert "invalid JSON" in result.stderr
    output = tmp_path / "output.md"
    result = runner.invoke(app, [str(path), "--strict", "-o", str(output)])
    assert result.exit_code == 1
    assert not output.exists()


def test_cli_output_and_invalid_format(tmp_path: Path) -> None:
    from typer.testing import CliRunner

    path = write_jsonl(tmp_path / "session.jsonl", [claude("user", "Hello")])
    output = tmp_path / "output.md"
    runner = CliRunner()
    result = runner.invoke(app, [str(path), "-o", str(output)])
    assert result.exit_code == 0
    text = output.read_text()
    assert text.startswith("# Hello\n")
    assert "Claude Code `session`" in text
    assert text.endswith("## User\n\nHello\n")
    assert runner.invoke(app, [str(path), "--format", "invalid"]).exit_code != 0
    assert runner.invoke(app, [str(path), "-o", str(path)]).exit_code != 0


def test_identical_event_only_and_response_only_messages_in_different_turns_survive(tmp_path: Path) -> None:
    path = write_jsonl(
        tmp_path / "session.jsonl",
        [
            event("task_started", turn_id="first"),
            event("user_message", message="yes"),
            event("task_started", turn_id="second"),
            response("message", role="user", content="yes"),
        ],
    )
    assert list(messages_from(path)) == [Message("USER", "yes"), Message("USER", "yes")]


def test_plan_item_matches_proposed_plan_response(tmp_path: Path) -> None:
    path = write_jsonl(
        tmp_path / "session.jsonl",
        [
            response("message", role="assistant", content="<proposed_plan>\nBuild a clock\n</proposed_plan>"),
            event("item_completed", item={"type": "Plan", "text": "Build a clock"}),
        ],
    )
    assert list(messages_from(path)) == [Message("AGENT", "Build a clock")]


def test_orphan_claude_question_result_and_plan_are_recovered(tmp_path: Path) -> None:
    path = write_jsonl(
        tmp_path / "session.jsonl",
        [
            claude(
                "user",
                [{"type": "tool_result", "tool_use_id": "q", "content": "plumbing"}],
                toolUseResult={"answers": {"Which color?": "Green"}},
            ),
            claude(
                "user",
                [{"type": "tool_result", "tool_use_id": "p", "content": "plumbing"}],
                toolUseResult={"plan": "Build a green clock", "isAgent": False},
            ),
        ],
    )
    assert list(messages_from(path)) == [
        Message("USER", "Which color?\nGreen"),
        Message("AGENT", "Approved plan:\n\nBuild a green clock"),
        Message("USER", "Approved the plan."),
    ]


def test_local_images_and_file_delivery_are_preserved(tmp_path: Path) -> None:
    path = write_jsonl(
        tmp_path / "codex.jsonl",
        [
            event("item_completed", item={"type": "UserMessage", "content": [{"type": "local_image", "path": "/tmp/image.png"}]}),
        ],
    )
    assert list(messages_from(path)) == [Message("USER", "[local_image: /tmp/image.png]")]
    path = write_jsonl(
        tmp_path / "claude.jsonl",
        [
            claude(
                "assistant",
                [
                    {
                        "type": "tool_use",
                        "id": "file",
                        "name": "SendUserFile",
                        "input": {"caption": "Your report", "files": ["/tmp/report.pdf"]},
                    }
                ],
            ),
        ],
    )
    assert list(messages_from(path)) == [Message("AGENT", "Your report\n\n[file: /tmp/report.pdf]")]


def test_metadata_only_session_is_empty_not_unrecognized(tmp_path: Path) -> None:
    path = write_jsonl(tmp_path / "session.jsonl", [{"type": "mode", "sessionId": "empty", "mode": "normal"}])
    assert list(messages_from(path)) == []


def test_claude_copied_question_call_still_connects_to_new_answer(tmp_path: Path) -> None:
    call = claude(
        "assistant",
        [{"type": "tool_use", "id": "q", "name": "AskUserQuestion", "input": {"questions": [{"question": "Which color?"}]}}],
        uuid="shared",
    )
    write_jsonl(tmp_path / "first.jsonl", [call, {"type": "continued-in", "sessionId": "first", "continuedInSessionId": "second"}])
    path = write_jsonl(
        tmp_path / "second.jsonl",
        [
            call,
            claude(
                "user",
                [{"type": "tool_result", "tool_use_id": "q", "content": "plumbing"}],
                toolUseResult={"answers": {"Which color?": "Blue"}},
            ),
        ],
    )
    assert [m for m in conversation_from(path) if m.role != "NOTICE"] == [
        Message("AGENT", "Which color?"),
        Message("USER", "Which color?\nBlue"),
    ]


def test_executable_question_call_warns_but_plain_mentions_do_not(tmp_path: Path) -> None:
    path = write_jsonl(tmp_path / "session.jsonl", [response("custom_tool_call", name="exec", input='text("request_user_input")')])
    assert list(messages_from(path)) == []
    path = write_jsonl(
        tmp_path / "session.jsonl", [response("custom_tool_call", name="exec", input="await tools.request_user_input({questions: qs})")]
    )
    with pytest.warns(ExportWarning, match="question inside executable"):
        assert list(messages_from(path)) == []


def test_quoted_question_code_is_not_executed(tmp_path: Path) -> None:
    import warnings

    path = write_jsonl(
        tmp_path / "session.jsonl",
        [response("custom_tool_call", name="exec", input='await tools.apply_patch("await tools.request_user_input({questions: []})")')],
    )
    with warnings.catch_warnings(record=True) as caught:
        assert list(messages_from(path)) == []
    assert not caught


def test_unknown_response_and_message_event_are_visible_and_warn(tmp_path: Path) -> None:
    path = write_jsonl(
        tmp_path / "session.jsonl",
        [
            response("future_interaction"),
            event("future_user_reply", message="Important reply"),
        ],
    )
    with pytest.warns(ExportWarning):
        exported = render(messages_from(path))
    assert "Unsupported future_interaction" in exported
    assert "Important reply" in exported


@pytest.mark.parametrize("include_tools", [False, True])
def test_codex_tool_definitions_and_configuration_updates_are_omitted(tmp_path: Path, include_tools: bool) -> None:
    path = write_jsonl(
        tmp_path / "session.jsonl",
        [
            response("additional_tools", id="definitions", role="developer", tools=[{"name": "private-tool"}]),
            {"type": "turn_context", "payload": {"model": "gpt-a", "effort": "high"}},
            response("message", role="user", content="Hello"),
            response("configuration_update", reasoning={"effort": "high"}),
            response("message", role="assistant", content="Done"),
        ],
    )
    args = [str(path), "--strict", "-o", "-"]
    if include_tools:
        args.append("--include-tools")
    result = CliRunner().invoke(app, args)
    assert result.exit_code == 0, result.stderr
    assert result.stderr == ""
    assert "- **Model:** gpt-a (high effort)" in result.stdout
    assert result.stdout.endswith("## User\n\nHello\n\n## Agent\n\nDone\n")
    assert "private-tool" not in result.stdout


def test_cli_refuses_output_symlink_to_another_session(tmp_path: Path) -> None:
    from typer.testing import CliRunner

    path = write_jsonl(tmp_path / "session.jsonl", [claude("user", "Hello")])
    other = write_jsonl(tmp_path / "other.jsonl", [claude("user", "Keep me")])
    output = tmp_path / "output.md"
    output.symlink_to(other)
    result = CliRunner().invoke(app, [str(path), "-o", str(output)])
    assert result.exit_code == 1
    assert "Keep me" in other.read_text()


def test_unrelated_ambiguous_links_do_not_block_export(tmp_path: Path) -> None:
    path = write_jsonl(tmp_path / "session.jsonl", [claude("user", "Hello")])
    write_jsonl(
        tmp_path / "other.jsonl",
        [
            {"type": "continued-in", "sessionId": "other", "continuedInSessionId": "a"},
            {"type": "continued-in", "sessionId": "other", "continuedInSessionId": "b"},
        ],
    )
    assert continuation_paths(path) == [path]
    with pytest.raises(SessionError, match="Ambiguous"):
        continuation_paths(tmp_path / "other.jsonl")


def test_invalid_link_target_is_not_followed(tmp_path: Path) -> None:
    path = write_jsonl(
        tmp_path / "session.jsonl",
        [
            {"type": "continued-in", "sessionId": "session", "continuedInSessionId": "../elsewhere"},
        ],
    )
    with pytest.raises(SessionError, match="Invalid linked"):
        continuation_paths(path)


def test_claude_turns_merge_with_activity_and_model_switches(tmp_path: Path) -> None:
    def reply(model: str, *blocks: dict) -> dict:
        return claude("assistant", list(blocks), effort="high") | {"message": {"model": model, "content": list(blocks)}}

    path = write_jsonl(
        tmp_path / "session.jsonl",
        [
            claude("user", "Fix it", origin={"kind": "human"}, cwd="/work/app", gitBranch="main", timestamp="2026-09-10T10:00:00Z"),
            reply("opus", {"type": "text", "text": "Looking."}),
            reply("opus", {"type": "tool_use", "id": "b", "name": "Bash", "input": {"command": "ls"}}),
            reply("opus", {"type": "tool_use", "id": "r", "name": "Read", "input": {"file_path": "/work/app/a.py"}}),
            reply("opus", {"type": "tool_use", "id": "e", "name": "Edit", "input": {"file_path": "/work/app/src/a.py"}}),
            reply("opus", {"type": "tool_use", "id": "m", "name": "mcp__docs__read", "input": {}}),
            reply("opus", {"type": "text", "text": "Fixed."}),
            claude("user", "Thanks", origin={"kind": "human"}, timestamp="2026-09-10T10:30:00Z"),
            reply("sonnet", {"type": "text", "text": "Welcome."}),
            {"type": "ai-title", "aiTitle": "Fix the app", "sessionId": "session"},
        ],
    )
    entries = list(entries_from(path))
    assert ModelChange("opus", "high") in entries
    assert ToolUse("edit", "Edit", ("/work/app/src/a.py",)) in entries
    assert not any(isinstance(entry, ToolUse) and entry.name == "Read" for entry in entries)

    info = session_info(path)
    assert (info.title, info.cwd, info.branch, info.first_prompt) == ("Fix the app", "/work/app", "main", "Fix it")
    text = render(entries, info=info)
    assert text.startswith("# Fix the app\n")
    assert "- **Project:** `/work/app` (branch `main`)" in text
    assert "- **Models:** opus (high effort), then sonnet (high effort)" in text
    body = text.split("---\n\n", 1)[1]
    assert body == (
        "## User\n\nFix it\n\n## Agent\n\nLooking.\n\nFixed.\n\n"
        "*Tool activity: 1 command; edited `src/a.py`; mcp__docs__read.*\n\n"
        "## User\n\nThanks\n\n> Switched to sonnet (high effort).\n\n## Agent\n\nWelcome."
    )
    assert "Tool activity" not in render(entries, info=info, activity=False)


def test_codex_exec_scripts_and_turn_context_become_activity(tmp_path: Path) -> None:
    script = 'text(await tools.exec_command({cmd:"ls"})); await tools.write_stdin({}); await tools.exec_command({cmd:"pwd"});'
    patch = 'await tools.apply_patch("*** Begin Patch\\n*** Update File: /work/x.py\\n@@\\n*** Add File: y.py\\n*** End Patch")'
    path = write_jsonl(
        tmp_path / "rollout-2026-01a0c761-a235-7662-948b-685893febde4.jsonl",
        [
            {"type": "session_meta", "payload": {"id": "01a0c761-a235-7662-948b-685893febde4", "originator": "codex-tui", "cwd": "/work"}},
            {"type": "turn_context", "payload": {"model": "gpt-a", "effort": "medium"}},
            response("message", role="user", content=[{"type": "input_text", "text": "Go"}]),
            response("custom_tool_call", name="exec", input=script),
            response("custom_tool_call", name="exec", input=patch),
            response("function_call", name="wait", arguments="{}"),
            response("web_search_call"),
            response("message", role="assistant", content=[{"type": "output_text", "text": "Done"}]),
            {"type": "turn_context", "payload": {"model": "gpt-b", "effort": "medium"}},
        ],
    )
    text = render(entries_from(path), info=session_info(path))
    assert "*Tool activity: 2 commands; edited `x.py`, `y.py`; 1 web lookup.*" in text
    assert text.endswith("> Switched to gpt-b (medium effort).")


def test_model_header_inherits_effort_from_the_active_model(tmp_path: Path) -> None:
    path = write_jsonl(
        tmp_path / "session.jsonl",
        [
            {"type": "turn_context", "payload": {"model": "gpt-a", "effort": "high"}},
            response("message", role="user", content="Hello"),
            {"type": "turn_context", "payload": {"model": "gpt-b", "effort": "low"}},
            {"type": "turn_context", "payload": {"model": "gpt-a", "effort": "high"}},
            {"type": "turn_context", "payload": {"model": "gpt-c"}},
            response("message", role="assistant", content="Done"),
        ],
    )
    text = render(entries_from(path), info=session_info(path))
    assert "- **Models:** gpt-a (high effort), then gpt-b (low effort), then gpt-c (high effort)" in text
    assert "> Switched to gpt-c (high effort)." in text


def test_rewritten_codex_fragment_is_silent_but_lost_records_warn(tmp_path: Path) -> None:
    full = json.dumps(
        {"ordinal": 5, "type": "response_item", "payload": {"type": "custom_tool_call", "id": "ctc_1", "input": "x"}}, separators=(",", ":")
    )
    fragment = full[:-10]
    path = tmp_path / "session.jsonl"
    path.write_text(f"{fragment}\n{full}\n")
    with warnings_recorded() as caught:
        list(scripts_agent_export._records(path))
    assert caught == []
    path.write_text(f"{fragment}\n")
    with warnings_recorded() as caught:
        list(scripts_agent_export._records(path))
    assert len(caught) == 1


def warnings_recorded():
    import warnings

    class Recorder:
        def __enter__(self) -> list[str]:
            self._context = warnings.catch_warnings(record=True)
            self._caught = self._context.__enter__()
            warnings.simplefilter("always", ExportWarning)
            self.messages: list[str] = []
            return self.messages

        def __exit__(self, *exc: object) -> None:
            self.messages += [str(item.message) for item in self._caught]
            self._context.__exit__(*exc)

    return Recorder()


def test_cli_saves_dated_titled_markdown_when_run_in_a_terminal(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    def session(name: str) -> Path:
        return write_jsonl(
            tmp_path / f"{name}.jsonl",
            [
                claude("user", "Hello", origin={"kind": "human"}, cwd="/w", timestamp="2026-09-10T10:00:00Z"),
                {"type": "ai-title", "aiTitle": "Review: prompt-add (v2)!", "sessionId": name},
            ],
        )

    first, second = session("aaaaaaaa-1"), session("bbbbbbbb-2")
    out = tmp_path / "out"
    out.mkdir()
    monkeypatch.chdir(out)
    monkeypatch.setattr(scripts_agent_export, "_stdout_is_terminal", lambda: True)
    runner = CliRunner()
    date = scripts_agent_export._time("2026-09-10T10:00:00Z").strftime("%Y-%m-%d")
    expected = out / f"{date}-review-prompt-add-v2.md"

    result = runner.invoke(app, [str(first)])
    assert result.exit_code == 0, result.stderr
    assert expected.is_file()
    assert f"Saved {expected.name}\nClaude Code · 1 log · 1 prompt · 0 replies · ≈" in result.stderr
    assert runner.invoke(app, [str(first)]).exit_code == 0  # Re-export replaces its own file.
    assert runner.invoke(app, [str(second)]).exit_code == 0  # Another session never does.
    assert {path.name for path in out.iterdir()} == {expected.name, f"{date}-review-prompt-add-v2-bbbbbbbb.md"}

    assert runner.invoke(app, [str(first), "-o", str(tmp_path)]).exit_code == 0
    assert (tmp_path / expected.name).is_file()
    assert runner.invoke(app, [str(first), "-o", "t.json"]).exit_code == 0
    assert json.loads((out / "t.json").read_text())[0]["text"] == "Hello"
    result = runner.invoke(app, [str(first), "-o", "-"])
    assert result.stdout.startswith("# Review: prompt-add (v2)!")


def test_cli_prints_markdown_when_piped(tmp_path: Path) -> None:
    path = write_jsonl(tmp_path / "session.jsonl", [claude("user", "Hello")])
    result = CliRunner().invoke(app, [str(path)])
    assert result.exit_code == 0
    assert result.stdout.startswith("# Hello\n") and "## User\n\nHello" in result.stdout
    assert list(tmp_path.iterdir()) == [path]


def test_recent_sessions_lists_interactive_sessions_with_titles(tmp_path: Path) -> None:
    claude_root, codex_root = tmp_path / ".claude", tmp_path / ".codex"
    (claude_root / "projects" / "p" / "c1" / "subagents").mkdir(parents=True)
    write_jsonl(
        claude_root / "projects" / "p" / "c1.jsonl",
        [claude("user", "Build it", origin={"kind": "human"}, cwd="/w"), {"type": "custom-title", "customTitle": "Named"}],
    )
    command = "<command-message>review</command-message>\n<command-name>/review</command-name>\n<command-args>42</command-args>"
    write_jsonl(claude_root / "projects" / "p" / "c3.jsonl", [claude("user", command, origin={"kind": "human"})])
    write_jsonl(claude_root / "projects" / "p" / "c2.jsonl", [claude("user", [{"type": "tool_result"}])])
    write_jsonl(claude_root / "projects" / "p" / "c1" / "subagents" / "agent.jsonl", [claude("user", "x", origin={"kind": "human"})])
    day = codex_root / "sessions" / "2026" / "09" / "10"
    day.mkdir(parents=True)
    ids = {name: f"0000000{index}-0000-0000-0000-000000000000" for index, name in enumerate(["cli", "exec", "sub", "empty"])}
    for name, source in [("cli", "cli"), ("exec", "exec"), ("sub", {"subagent": {}}), ("empty", "cli")]:
        prompt = [] if name == "empty" else [event("user_message", message=f"\n  {name} prompt\nmore")]
        if name == "cli":  # Newer Codex records the prompt only as a response item, after injected context.
            prompt = [
                response("message", role="user", content=[{"type": "input_text", "text": "<environment_context>x</environment_context>"}]),
                response("message", role="user", content=[{"type": "input_text", "text": "\n  cli prompt\nmore"}]),
            ]
        meta = {"type": "session_meta", "payload": {"id": ids[name], "originator": "codex-tui", "source": source, "cwd": "/w"}}
        write_jsonl(day / f"rollout-2026-{ids[name]}.jsonl", [meta, *prompt])
    (codex_root / "session_index.jsonl").write_text(json.dumps({"id": ids["cli"], "thread_name": "Codex title"}) + "\n")

    sessions = recent_sessions([claude_root, codex_root])
    assert sorted(((info.format, info.title, info.first_prompt) for info in sessions), key=str) == [
        (SessionFormat.CLAUDE, "Named", "Build it"),
        (SessionFormat.CLAUDE, None, "/review 42"),
        (SessionFormat.CODEX, "Codex title", "cli prompt"),
    ]


def test_picker_requires_fzf_and_returns_the_chosen_path(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    root = tmp_path / ".claude"
    (root / "projects" / "p").mkdir(parents=True)
    path = write_jsonl(root / "projects" / "p" / "s.jsonl", [claude("user", "Hi", origin={"kind": "human"}, cwd=str(tmp_path))])
    monkeypatch.setattr(scripts_agent_export.shutil, "which", lambda name: None)
    with pytest.raises(SessionError, match="install fzf"):
        scripts_agent_export.pick_session([root])

    rows: list[str] = []

    def fake_fzf(command: list[str], *, input: str, **kwargs: object) -> object:
        rows.append(input)
        return type("Result", (), {"returncode": 0, "stdout": input.splitlines()[0] + "\n"})()

    monkeypatch.setattr(scripts_agent_export.shutil, "which", lambda name: f"/usr/bin/{name}")
    monkeypatch.setattr(scripts_agent_export.subprocess, "run", fake_fzf)
    monkeypatch.chdir(tmp_path)
    assert scripts_agent_export.pick_session([root]) == path
    assert rows[0].split("\t")[1].split()[-2:] == [".", "Hi"]


@pytest.mark.parametrize("output_format", ["markdown", "text", "json"])
@pytest.mark.parametrize("provider", ["claude", "codex"])
def test_include_tools_cli(tmp_path: Path, provider: str, output_format: str) -> None:
    if provider == "claude":
        records = [
            claude("user", "Run the command"),
            claude("assistant", [
                {"type": "text", "text": "Checking now"},
                {"type": "thinking", "thinking": "hidden reasoning"},
                {"type": "tool_use", "id": "call-1", "name": "Bash", "input": {"command": "echo tool-input"}},
            ]),
            claude("user", [{"type": "tool_result", "tool_use_id": "call-1", "content": "tool-output ```", "is_error": True}]),
            claude("assistant", "Finished"),
        ]
    else:
        records = [
            response("message", role="user", content="Run the command"),
            response("message", role="assistant", content="Checking now"),
            response("reasoning", summary=[{"type": "summary_text", "text": "hidden reasoning"}]),
            response("function_call", call_id="call-1", name="functions.exec_command", arguments='{"cmd":"echo tool-input"}'),
            response("function_call_output", call_id="call-1", output="tool-output ```"),
            response("message", role="assistant", content="Finished"),
        ]
    path = write_jsonl(tmp_path / "session.jsonl", records)
    runner = CliRunner()
    default = runner.invoke(app, [str(path), "--format", output_format, "-o", "-"])
    assert default.exit_code == 0, default.output
    assert "tool-input" not in default.stdout and "tool-output" not in default.stdout
    detailed = runner.invoke(app, [str(path), "--include-tools", "--no-activity", "--format", output_format, "-o", "-"])
    assert detailed.exit_code == 0, detailed.output
    assert "hidden reasoning" not in detailed.stdout
    assert "Tool activity:" not in detailed.stdout
    assert detailed.stdout.index("Checking now") < detailed.stdout.index("tool-input") < detailed.stdout.index("tool-output")
    assert detailed.stdout.index("tool-output") < detailed.stdout.index("Finished")
    if output_format == "json":
        messages = json.loads(detailed.stdout)
        assert [m["role"] for m in messages] == ["USER", "AGENT", "TOOL_CALL", "TOOL_RESULT", "AGENT"]
        assert messages[2]["source"] == str(path)
        assert messages[2]["line"] is not None
        assert json.loads(messages[2]["text"])["type"] in {"tool_use", "function_call"}
    elif output_format == "markdown":
        assert "````json" in detailed.stdout  # Embedded fences cannot close a tool block.
        assert "Conversation with recorded tool calls and results" in detailed.stdout


def test_include_codex_custom_native_and_event_tools(tmp_path: Path) -> None:
    path = write_jsonl(tmp_path / "session.jsonl", [
        response("custom_tool_call", call_id="exec-1", name="exec", input="await tools.example({})"),
        event("custom_tool_call_output", call_id="exec-1", output="first result"),
        response("custom_tool_call_output", call_id="exec-1", output="first result"),
        event("custom_tool_call_output", call_id="exec-2", output="event only"),
        response("local_shell_call", call_id="shell-1", action={"command": ["pwd"]}),
        response("local_shell_call_output", call_id="shell-1", output="/project"),
        response("web_search_call", id="web-1", action={"query": "example"}),
    ])
    messages = [e for e in entries_from(path, include_tools=True) if isinstance(e, Message)]
    assert [json.loads(m.text)["type"] for m in messages] == [
        "custom_tool_call", "custom_tool_call_output", "custom_tool_call_output",
        "local_shell_call", "local_shell_call_output", "web_search_call",
    ]
    assert sum("first result" in m.text for m in messages) == 1


def test_include_tools_claude_continuations_and_attachments(tmp_path: Path) -> None:
    call = claude("assistant", [{"type": "tool_use", "id": "read-1", "name": "Read", "input": {"file_path": "picture.png"}}], uuid="call")
    first = write_jsonl(tmp_path / "first.jsonl", [
        call, {"type": "continued-in", "sessionId": "first", "continuedInSessionId": "second"},
    ])
    write_jsonl(tmp_path / "second.jsonl", [
        call,
        claude("user", [{"type": "tool_result", "tool_use_id": "read-1", "content": [
            {"type": "image", "source": {"type": "base64", "data": "binary-content"}},
        ]}]),
    ])
    entries = list(scripts_agent_export.conversation_entries(first, include_tools=True))
    messages = [e for e in entries if isinstance(e, Message) and e.role in {"TOOL_CALL", "TOOL_RESULT"}]
    assert len(messages) == 2
    assert "embedded attachment" in messages[1].text
    assert "binary-content" not in render(entries)
    single = list(scripts_agent_export.conversation_entries(first, include_tools=True, single_session=True))
    assert not any(isinstance(e, Message) and e.role == "TOOL_RESULT" for e in single)


def test_include_tools_keeps_distinct_unidentified_results_and_arbitrary_arguments(tmp_path: Path) -> None:
    path = write_jsonl(tmp_path / "session.jsonl", [
        response("function_call", name="example", arguments={"type": ["arbitrary", "data"]}),
        event("function_call_output", output="event output"),
        response("function_call_output", output="different response output"),
    ])
    messages = [e for e in entries_from(path, include_tools=True) if isinstance(e, Message)]
    assert len(messages) == 3
    assert json.loads(messages[0].text)["arguments"] == {"type": ["arbitrary", "data"]}
    assert json.loads(messages[1].text)["output"] == "event output"
    assert json.loads(messages[2].text)["output"] == "different response output"


@pytest.mark.parametrize("include_tools", [False, True])
def test_claude_request_snapshots_never_become_conversation(tmp_path: Path, include_tools: bool) -> None:
    path = write_jsonl(tmp_path / "session.jsonl", [
        claude("user", "Build a clock", uuid="prompt"),
        {"type": "api-request-blob", "message": {"role": "user", "content": [
            {"type": "text", "text": "SECRET setup and replayed history"},
            {"type": "tool_addition", "tool": {"type": "tool_definition", "definition": {"name": "Bash"}}},
        ]}},
        {"type": "api-request-blob", "message": {"role": "assistant", "content": [
            {"type": "thinking", "thinking": "SECRET reasoning"},
            {"type": "tool_use", "id": "replayed", "name": "Bash", "input": {"command": "SECRET replay"}},
        ]}},
        claude("assistant", [{"type": "text", "text": "Done"}], uuid="reply"),
    ])
    with warnings_recorded() as caught:
        assert list(messages_from(path)) == [Message("USER", "Build a clock"), Message("AGENT", "Done")]
    assert caught == []
    result = CliRunner().invoke(app, [str(path), "--strict", *(["--include-tools"] if include_tools else [])])
    assert result.exit_code == 0, result.stderr
    assert "SECRET" not in result.stdout
    assert "Unsupported" not in result.stdout
    assert "Tool activity" not in result.stdout


def queued_prompt(text: object, *, source_id: str, origin: str | None = "human", **metadata: object) -> dict:
    return {
        "type": "attachment", "uuid": f"delivery-{source_id}", "timestamp": "2026-10-21T10:01:00Z",
        "attachment": {
            "type": "queued_command", "source_uuid": source_id, "prompt": text,
            **({"origin": {"kind": origin}} if origin else {}),
        }, **metadata,
    }


@pytest.mark.parametrize("include_tools", [False, True])
def test_claude_queued_followups_preserve_order_and_identity(tmp_path: Path, include_tools: bool) -> None:
    path = write_jsonl(tmp_path / "session.jsonl", [
        claude("user", "Start", uuid="start"),
        claude("assistant", [{"type": "text", "text": "Working"}]),
        queued_prompt("yes", source_id="q1"),
        queued_prompt("yes", source_id="q1", uuid="redelivery"),
        queued_prompt("yes", source_id="q2"),
        queued_prompt("Internal job result", source_id="job", origin="task-notification"),
        queued_prompt("Internal peer message", source_id="peer", origin="peer"),
        queued_prompt("<task-notification>Internal</task-notification>", source_id="old-job", origin=None),
        queued_prompt("Legacy human reply", source_id="old-human", origin=None),
        queued_prompt([{"type": "text", "text": "See this"}, {"type": "image", "source": {"type": "base64", "data": "SECRET"}}],
                      source_id="image"),
        claude("user", "yes", uuid="q1"),  # Another representation of the delivered prompt.
        claude("assistant", [{"type": "text", "text": "Finished"}]),
    ])
    with warnings_recorded() as caught:
        entries = list(scripts_agent_export.conversation_entries(path, include_tools=include_tools))
    assert caught == []
    messages = [e for e in entries if isinstance(e, Message)]
    assert messages == [
        Message("USER", "Start"), Message("AGENT", "Working"), Message("USER", "yes"), Message("USER", "yes"),
        Message("USER", "Legacy human reply"), Message("USER", "See this\n\n[image: embedded attachment; see source log]"),
        Message("AGENT", "Finished"),
    ]
    assert messages[2].line == 3
    assert messages[2].timestamp == "2026-10-21T10:01:00Z"
    assert "SECRET" not in render(entries)


@pytest.mark.parametrize("include_tools", [False, True])
def test_claude_continuation_keeps_pending_dialogue_and_original_header(tmp_path: Path, include_tools: bool) -> None:
    first = write_jsonl(tmp_path / "first.jsonl", [
        claude("user", "Start", uuid="start", origin={"kind": "human"}, cwd="/project", timestamp="2026-10-20T10:00:00Z"),
        claude("assistant", [{"type": "tool_use", "id": "q", "name": "AskUserQuestion",
                              "input": {"questions": [{"question": "Which color?"}]}}], uuid="question"),
        {"type": "ai-title", "aiTitle": "Original title"},
        {"type": "continued-in", "sessionId": "first", "continuedInSessionId": "second"},
    ])
    second = write_jsonl(tmp_path / "second.jsonl", [
        claude("user", [{"type": "tool_result", "tool_use_id": "q", "content": "Green"}], uuid="answer"),
        queued_prompt("Continue", source_id="followup"),
        {"type": "system", "subtype": "compact_boundary", "uuid": "boundary"},
        claude("user", "Recap: using green", isCompactSummary=True, uuid="summary"),
        claude("assistant", [{"type": "text", "text": "Done"}], uuid="done"),
    ])
    for selected in (first, second):
        entries = list(scripts_agent_export.conversation_entries(selected, include_tools=include_tools))
        assert [e for e in entries if isinstance(e, Message) and e.role in {"USER", "AGENT", "SUMMARY"}] == [
            Message("USER", "Start"), Message("AGENT", "Which color?"), Message("USER", "Continue"),
            Message("SUMMARY", "Recap: using green"), Message("AGENT", "Done"),
        ]
        # Free-text results remain notices, rather than being invented as approvals.
        assert any(isinstance(e, Message) and e.text == "AskUserQuestion result:\nGreen" for e in entries)
        result = CliRunner().invoke(app, [str(selected), "--strict", *(["--include-tools"] if include_tools else [])])
        assert result.exit_code == 0, result.stderr
        assert result.stdout.startswith("# Original title\n")
        assert "Claude Code `first`" in result.stdout
        assert "Context compacted" in result.stdout


def test_codex_resume_can_reference_previous_segment_storage_id(tmp_path: Path) -> None:
    first = codex_rollout(tmp_path / "sessions/2026/10/01/rollout-2026-10-01-thread.jsonl", [
        event("task_started", turn_id="first"), response("message", role="user", content="Start"),
    ], day="01")
    second = codex_rollout(tmp_path / "sessions/2026/10/02/rollout-2026-10-02-thread_segment-2.jsonl", [
        event("task_started", turn_id="second"), response("message", role="user", content="Follow up"),
    ], day="02", base="thread")
    third = codex_rollout(tmp_path / "archived_sessions/rollout-2026-10-03-thread_segment-3.jsonl", [
        event("task_started", turn_id="third"), response("message", role="user", content="Latest"),
    ], day="03", base="segment-2")
    assert resolve_session("thread", [tmp_path]) == first
    for selected in (first, second, third):
        assert codex_continuation_paths(selected) == [first, second, third]
        assert [m.text for m in conversation_from(selected) if m.role == "USER"] == ["Start", "Follow up", "Latest"]
        assert CliRunner().invoke(app, [str(selected), "--strict"]).exit_code == 0


def test_codex_setup_and_answer_envelopes_are_readable(tmp_path: Path) -> None:
    setup = "# AGENTS.md instructions for /project\n\n<INSTRUCTIONS>SECRET setup</INSTRUCTIONS>"
    reply = '<send_user_message_question_reply>\n[{"question":"Which color?","answer":"Green"}]\n</send_user_message_question_reply>'
    path = write_jsonl(tmp_path / "session.jsonl", [
        response("message", role="user", content=setup),
        response("message", role="user", content=setup + "\n\nActual prompt"),
        response("message", role="user", content=reply),
        event("item_completed", item={"type": "UserMessage", "content": [{"type": "Text", "text": reply}]}),
        response("message", role="user", content="# AGENTS.md instructions are useful to discuss"),
    ])
    assert list(messages_from(path)) == [
        Message("USER", "Actual prompt"), Message("USER", "Which color?\nGreen"),
        Message("USER", "# AGENTS.md instructions are useful to discuss"),
    ]


@pytest.mark.parametrize("instructions_first", [False, True])
def test_codex_mixed_setup_blocks_preserve_the_prompt_in_either_order(tmp_path: Path, instructions_first: bool) -> None:
    instructions = "# AGENTS.md instructions for /project\n\n<INSTRUCTIONS>SECRET instructions</INSTRUCTIONS>\n\n"
    environment = "<environment_context>SECRET environment</environment_context>\n\n"
    setup = instructions + environment if instructions_first else environment + instructions
    path = write_jsonl(tmp_path / "session.jsonl", [response("message", role="user", content=setup + "Actual prompt")])
    assert list(messages_from(path)) == [Message("USER", "Actual prompt")]


def test_codex_detailed_export_keeps_nested_tool_results_without_reasoning(tmp_path: Path) -> None:
    path = write_jsonl(tmp_path / "session.jsonl", [
        response("custom_tool_call", name="exec", id="ctc-1", call_id="call-1", input='await tools.exec_command({cmd: "pwd"})'),
        event("item_completed", item={"type": "CommandExecution", "id": "exec-1", "command": ["pwd"],
                                      "aggregated_output": "/project", "exit_code": 0}),
        event("item_completed", item={"type": "FileChange", "id": "patch-1", "changes": {"clock.py": {"diff": "+print('hi')"}}}),
        event("item_completed", item={"type": "Reasoning", "text": "SECRET reasoning"}),
        event("item_completed", item={"type": "ImageView", "id": "image-1", "content": [
            {"type": "image", "source": {"type": "base64", "data": "SECRET binary"}},
        ]}),
        response("custom_tool_call_output", call_id="call-1", output=[]),
        response("message", role="assistant", content="Done"),
    ])
    detailed = list(entries_from(path, include_tools=True))
    messages = [e for e in detailed if isinstance(e, Message)]
    assert [json.loads(m.text)["type"] for m in messages if m.role in scripts_agent_export.TOOL_ROLES] == [
        "custom_tool_call", "CommandExecution", "FileChange", "ImageView", "custom_tool_call_output",
    ]
    assert [m.line for m in messages] == [1, 2, 3, 5, 6, 7]
    assert '"aggregated_output": "/project"' in render(detailed)
    assert "SECRET" not in render(detailed)
    assert [m for m in messages if m.role not in scripts_agent_export.TOOL_ROLES] == list(messages_from(path))


def test_codex_completed_tool_with_matching_call_id_is_a_mirror(tmp_path: Path) -> None:
    path = write_jsonl(tmp_path / "session.jsonl", [
        response("function_call", name="exec_command", id="fc-1", call_id="call-1", arguments='{"cmd":"pwd"}'),
        event("item_completed", item={"type": "CommandExecution", "id": "call-1", "aggregated_output": "/project"}),
        response("function_call_output", call_id="call-1", output="/project"),
    ])
    messages = [e for e in entries_from(path, include_tools=True) if isinstance(e, Message)]
    assert [m.role for m in messages] == ["TOOL_CALL", "TOOL_RESULT"]


def test_future_codex_completed_item_warns_and_strict_keeps_existing_output(tmp_path: Path) -> None:
    path = write_jsonl(tmp_path / "session.jsonl", [event("item_completed", item={"type": "FutureMessage"})])
    with pytest.warns(ExportWarning, match="unknown Codex completed item: FutureMessage"):
        assert "Unsupported FutureMessage item" in render(messages_from(path))
    output = tmp_path / "existing.md"
    output.write_text("Keep this export")
    result = CliRunner().invoke(app, [str(path), "--strict", "-o", str(output)])
    assert result.exit_code == 1
    assert output.read_text() == "Keep this export"


def test_audit_checks_both_modes_and_joins_without_exposing_text(tmp_path: Path, audit_logs) -> None:

    write_jsonl(tmp_path / "first.jsonl", [
        claude("user", "PRIVATE prompt", origin={"kind": "human"}, uuid="prompt"),
        queued_prompt("PRIVATE followup", source_id="followup"),
        claude("assistant", [{"type": "tool_use", "id": "bash", "name": "Bash", "input": {"command": "PRIVATE command"}}]),
        {"type": "continued-in", "sessionId": "first", "continuedInSessionId": "second"},
    ])
    write_jsonl(tmp_path / "second.jsonl", [
        claude("user", [{"type": "tool_result", "tool_use_id": "bash", "content": "PRIVATE result"}]),
        claude("assistant", [{"type": "text", "text": "PRIVATE reply"}]),
    ])
    report = audit_logs([tmp_path], days=1)
    assert report["problems"] == []
    assert report["totals"]["files"] == 2
    assert report["totals"]["joined_conversations_checked"] == 1
    assert report["totals"]["joined_source_files"] == 2
    assert report["exported_roles"] == {"claude/USER": 2, "claude/AGENT": 1}
    assert report["detailed_tool_roles"] == {"claude/TOOL_CALL": 1, "claude/TOOL_RESULT": 1}
    assert "PRIVATE" not in json.dumps(report)


def test_audit_reports_missing_history_only_visible_when_joining(tmp_path: Path, audit_logs) -> None:
    write_jsonl(tmp_path / "first.jsonl", [
        claude("user", "PRIVATE prompt", origin={"kind": "human"}),
        {"type": "continued-in", "sessionId": "first", "continuedInSessionId": "missing"},
    ])
    report = audit_logs([tmp_path], days=1)
    assert len(report["problems"]) == 1
    assert report["problems"][0]["mode"] == "joined"
    assert "Linked session is missing" in report["problems"][0]["warning"]
    assert "PRIVATE" not in json.dumps(report)


def paginated(path: Path, thread: str, day: int, *records: dict, **fields: object) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    header = {
        "type": "session_meta",
        "payload": {
            "id": thread, "session_id": thread, "history_mode": "paginated", "cwd": "/work",
            "timestamp": f"2026-12-{day:02d}T09:00:00Z", **fields,
        },
    }
    return write_jsonl(path, [dict(record, ordinal=i) for i, record in enumerate((header, *records))])


def test_paginated_thread_has_one_identity_across_lookup_picker_and_export(tmp_path: Path) -> None:
    root = tmp_path / ".codex"
    day = root / "sessions/2026/12/15"
    prompt = response("message", role="user", content="Continue")
    base = paginated(day / "rollout-a-thread.jsonl", "thread", 15, prompt, event("turn_aborted", reason="cancelled"))
    fresh = paginated(day / "rollout-b-thread_second.jsonl", "thread", 16, prompt)
    resume = paginated(root / "archived_sessions/rollout-c-thread_third.jsonl", "thread", 17,
                       response("message", role="assistant", content="Done"), history_base={"thread_id": "second"})
    last = paginated(root / "sessions/2026/12/18/rollout-d-thread_fourth.jsonl", "thread", 18,
                     prompt, history_base={"thread_id": "third"})
    assert resolve_session("thread", [root]) == base
    assert [info.path for info in recent_sessions([root])] == [base]
    for path in (base, fresh, resume, last):
        messages = list(conversation_from(path))
        assert [m.source for m in messages if m.role in {"USER", "AGENT"}] == list(map(str, (base, fresh, resume, last)))
        assert sum("No history checkpoint" in m.text for m in messages) == 1
        assert {m.source for m in conversation_from(path, single_session=True)} == {str(path)}
    result = CliRunner().invoke(app, [str(last), "--strict"])
    assert result.exit_code == 0
    assert "2026-12-15" in result.stdout and "Done" in result.stdout


@pytest.mark.parametrize("conflict", [
    {"history_mode": "legacy"}, {"session_id": "different"}, {"cwd": "/other"}, {"forked_from_id": "other"},
    {"history_base": {"thread_id": "unknown"}}, {"timestamp": "2026-12-01T09:00:00Z"},
])
def test_paginated_conflicting_roots_stay_ambiguous(tmp_path: Path, conflict: dict) -> None:
    first = paginated(tmp_path / "rollout-a-thread.jsonl", "thread", 1)
    paginated(tmp_path / "rollout-b-thread_second.jsonl", "thread", 2, **conflict)
    with pytest.raises(SessionError, match="Multiple sessions"):
        resolve_session("thread", [tmp_path])
    with pytest.raises(SessionError, match="Ambiguous"):
        list(conversation_from(first))


def checkpoint(path: Path, thread: str) -> dict:
    data = path.read_bytes()
    return {"thread_id": thread, "end_byte_offset": len(data), "end_ordinal_exclusive": len(data.splitlines())}


def test_fork_uses_only_validated_prefix_and_keeps_its_identity(tmp_path: Path, audit_logs) -> None:
    parent = paginated(tmp_path / "archived_sessions/rollout-a-parent.jsonl", "parent", 1,
                       response("message", role="user", content="Earlier"))
    base = checkpoint(parent, "parent")
    with parent.open("a") as handle:
        handle.write(json.dumps(response("message", role="assistant", content="PRIVATE later reply")) + "\n")
    child = paginated(tmp_path / "sessions/rollout-b-child.jsonl", "child", 2,
                      response("message", role="assistant", content="Branch"), forked_from_id="parent", history_base=base)
    grandchild = paginated(tmp_path / "sessions/rollout-c-grandchild.jsonl", "grandchild", 3,
                           response("message", role="user", content="Continue"), forked_from_id="child",
                           history_base=checkpoint(child, "child"))
    messages = list(conversation_from(grandchild))
    assert [(m.text, m.source) for m in messages if m.role != "NOTICE"] == [
        ("Earlier", str(parent)), ("Branch", str(child)), ("Continue", str(grandchild)),
    ]
    assert messages[0].source == str(grandchild)
    assert [m.text for m in conversation_from(child, single_session=True)] == ["Branch"]
    result = CliRunner().invoke(app, [str(child), "--strict"])
    assert result.exit_code == 0
    assert "2026-12-02" in result.stdout and "PRIVATE" not in result.stdout
    report = audit_logs([tmp_path], days=1)
    assert report["problems"] == []
    assert report["totals"]["joined_conversations_checked"] == 3


@pytest.mark.parametrize("key", ["end_byte_offset", "end_ordinal_exclusive"])
def test_fork_rejects_inconsistent_checkpoint(tmp_path: Path, key: str) -> None:
    parent = paginated(tmp_path / "rollout-a-parent.jsonl", "parent", 1, response("message", role="user", content="Parent"))
    base = checkpoint(parent, "parent")
    base[key] -= 1
    child = paginated(tmp_path / "rollout-b-child.jsonl", "child", 2, response("message", role="user", content="Child"),
                      forked_from_id="parent", history_base=base)
    with pytest.warns(ExportWarning, match="missing or invalid"):
        assert [m.text for m in conversation_from(child)] == ["Child"]
    assert CliRunner().invoke(app, [str(child), "--strict"]).exit_code == 1


@pytest.mark.parametrize("include_tools", [False, True])
def test_machine_envelopes_do_not_impersonate_the_user(tmp_path: Path, include_tools: bool, audit_logs) -> None:
    aborted = "<turn_aborted>Interrupted</turn_aborted>"
    notification = '<subagent_notification>{"agent_id":"x","status":{"completed":"Done"}}</subagent_notification>'
    path = paginated(tmp_path / "sessions/rollout-a-thread.jsonl", "thread", 1,
                     response("message", role="user", content="<recommended_plugins>setup</recommended_plugins>"),
                     response("message", role="user", content=aborted),
                     event("turn_aborted", reason="cancelled"),
                     event("task_started", turn_id="second"),
                     event("item_completed", item={"type": "UserMessage", "content": aborted}),
                     response("message", role="user", content=notification),
                     event("user_message", message=notification),
                     response("message", role="user", content="Explain " + aborted))
    assert list(entries_from(path, include_tools=include_tools)) == [
        Message("NOTICE", "Turn interrupted: cancelled"), Message("NOTICE", "Turn interrupted"),
        Message("NOTICE", "Subagent completed\n\nDone"), Message("USER", "Explain " + aborted),
    ]
    assert recent_sessions([tmp_path])[0].first_prompt == "Explain " + aborted
    assert audit_logs([tmp_path], days=1)["problems"] == []


def test_codex_search_collaboration_skill_and_snapshots(tmp_path: Path) -> None:
    path = write_jsonl(tmp_path / "tools.jsonl", [
        response("ghost_snapshot", id="hidden"),
        response("message", role="user", content=[{"type": "skill", "name": "review", "path": "/internal"}]),
        response("tool_search_call", call_id="s"), response("tool_search_output", call_id="s"),
        response("function_call", call_id="a", name="spawn_agent"),
        event("item_completed", item={"type": "CollabAgentToolCall", "id": "a"}),
        event("item_completed", item={"type": "CollabAgentToolCall", "id": "b"}),
    ])
    assert list(messages_from(path)) == [Message("USER", "$review")]
    detailed = [m for m in entries_from(path, include_tools=True) if isinstance(m, Message)]
    assert [m.role for m in detailed] == ["USER", "TOOL_CALL", "TOOL_RESULT", "TOOL_CALL", "TOOL_RESULT"]
    assert json.loads(detailed[-1].text)["id"] == "b"
    assert CliRunner().invoke(app, [str(path), "--strict", "--include-tools"]).exit_code == 0


def test_flat_rollout_uses_the_same_message_and_tool_reader(tmp_path: Path) -> None:
    path = write_jsonl(tmp_path / "rollout-a-thread.jsonl", [
        {"id": "thread", "timestamp": "2025-08-01T12:00:00Z", "instructions": "private"},
        {"record_type": "state"}, {"type": "message", "role": "user", "content": "Question"},
        {"type": "function_call", "name": "shell", "call_id": "call"},
        {"type": "reasoning", "content": "private"}, {"type": "message", "role": "assistant", "content": "Answer"},
    ])
    assert session_info(path).first_prompt == "Question"
    assert list(messages_from(path)) == [Message("USER", "Question"), Message("AGENT", "Answer")]
    assert [m.role for m in entries_from(path, include_tools=True) if isinstance(m, Message)] == ["USER", "TOOL_CALL", "AGENT"]


def test_unlinked_paginated_segments_cannot_overlap(tmp_path: Path) -> None:
    paginated(tmp_path / "rollout-a-thread.jsonl", "thread", 1,
              {**event("task_complete"), "timestamp": "2026-12-03T00:00:00Z"})
    paginated(tmp_path / "rollout-b-thread_second.jsonl", "thread", 2)
    with pytest.raises(SessionError, match="Multiple sessions"):
        resolve_session("thread", [tmp_path])


def test_fork_of_resume_follows_physical_storage_and_excludes_later_parent(tmp_path: Path) -> None:
    parent = paginated(tmp_path / "rollout-a-parent.jsonl", "parent", 1, response("message", role="user", content="First"))
    resume = paginated(tmp_path / "rollout-b-parent_storage.jsonl", "parent", 2,
                       response("message", role="assistant", content="Next"), history_base=checkpoint(parent, "parent"))
    child = paginated(tmp_path / "rollout-c-child.jsonl", "child", 3, response("message", role="user", content="Branch"),
                      forked_from_id="parent", history_base=checkpoint(resume, "storage"))
    paginated(tmp_path / "rollout-d-parent_after.jsonl", "parent", 4,
              response("message", role="user", content="Later"), history_base=checkpoint(resume, "storage"))
    assert [m.text for m in conversation_from(child) if m.role != "NOTICE"] == ["First", "Next", "Branch"]


def test_cyclic_fork_never_imports_a_partial_chain(tmp_path: Path) -> None:
    a = tmp_path / "rollout-a-one.jsonl"
    b = tmp_path / "rollout-b-two.jsonl"
    base = {"thread_id": "two", "end_byte_offset": 100, "end_ordinal_exclusive": 2}
    for _ in range(2):
        paginated(a, "one", 1, response("message", role="user", content="One"), forked_from_id="two", history_base=base)
        paginated(b, "two", 2, response("message", role="user", content="Two"), forked_from_id="one", history_base=checkpoint(a, "one"))
        base = checkpoint(b, "two")
    with pytest.warns(ExportWarning, match="missing or invalid"):
        assert [m.text for m in conversation_from(a)] == ["One"]


def test_codex_mixed_roles_stay_separate_in_export_and_picker(tmp_path: Path) -> None:
    prompt = "<recommended_plugins>setup</recommended_plugins>Actual prompt"
    path = paginated(tmp_path / "sessions/rollout-a-thread.jsonl", "thread", 1,
                     response("message", role="user", content=[
                         {"type": "input_text", "text": "<goal_context><objective>Ship it</objective></goal_context>"},
                         {"type": "input_text", "text": prompt},
                     ]),
                     event("user_message", message="Actual prompt"),
                     event("error", message="Service unavailable"))
    assert list(messages_from(path)) == [
        Message("NOTICE", "Current goal: Ship it"), Message("USER", "Actual prompt"), Message("NOTICE", "error:\nService unavailable"),
    ]
    assert recent_sessions([tmp_path])[0].first_prompt == "Actual prompt"
    assert CliRunner().invoke(app, [str(path), "--strict"]).exit_code == 0


def test_help_shows_the_primary_interface() -> None:
    result = CliRunner().invoke(app, ["-h"])
    assert result.exit_code == 0
    for option in ("[SESSION]", "--last", "-f", "--tools", "--single-file", "--strict"):
        assert option in result.stdout
    for option in ("--include-tools", "--no-activity", "--single-session", "--no-strict", "<bool>"):
        assert option not in result.stdout


@pytest.mark.parametrize(("mode", "old"), [("none", ["--no-activity"]), ("summary", []), ("full", ["--include-tools", "--no-activity"])])
def test_tools_modes_match_existing_commands(tmp_path: Path, mode: str, old: list[str]) -> None:
    path = write_jsonl(tmp_path / "session.jsonl", [
        response("message", role="user", content="Hello"),
        response("function_call", name="shell", call_id="s", arguments="details"),
        response("function_call_output", call_id="s", output="result"),
        response("message", role="assistant", content="Done"),
    ])
    runner = CliRunner()
    args = [str(path), "-f", "text", "-o", "-"]
    result = runner.invoke(app, [*args, "--tools", mode])
    assert result.exit_code == 0
    assert result.stdout == runner.invoke(app, [*args, *old]).stdout
    assert ("Tool activity:" in result.stdout) == (mode == "summary")
    assert ("details" in result.stdout) == (mode == "full")


@pytest.mark.parametrize("args", [["--last", "id"], ["--tools", "all"], ["--tools", "none", "--include-tools"]])
def test_invalid_options_fail_before_selecting_a_session(args: list[str]) -> None:
    result = CliRunner().invoke(app, args)
    assert result.exit_code == 2 and "Error:" in result.stderr


def test_last_stays_in_current_git_project_and_skips_unattended_runs(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    project = tmp_path / "project"
    (project / "src").mkdir(parents=True)
    (project / ".git").mkdir()
    (project / ".git/HEAD").write_text("ref: refs/heads/main\n")
    nested = project / "nested"
    nested.mkdir()
    (nested / ".git").write_text("gitdir: ../.git/worktrees/nested\n")
    monkeypatch.chdir(project / "src")
    logs = Path.home() / ".codex/sessions"
    for i, (name, cwd, source) in enumerate([
        ("older", project, "cli"), ("latest", project, "cli"), ("unrelated", nested, "cli"),
        ("auto", project, "exec"), ("child", project, {"subagent": {}}),
    ], 1):
        path = paginated(logs / f"rollout-a-{name}.jsonl", name, i, response("message", role="user", content=name),
                         cwd=str(cwd), source=source)
        scripts_agent_export.os.utime(path, (i, i))
    result = CliRunner().invoke(app, ["--last", "-f", "json"])
    assert result.exit_code == 0
    assert [m["text"] for m in json.loads(result.stdout)] == ["latest"]
    monkeypatch.chdir(tmp_path)
    result = CliRunner().invoke(app, ["--last"])
    assert result.exit_code == 1 and not result.stdout
    assert "No interactive session" in result.stderr


def test_single_file_and_save_summary(tmp_path: Path) -> None:
    prompt = response("message", role="user", content="Ask")
    paginated(tmp_path / "rollout-a-thread.jsonl", "thread", 1, prompt)
    last = paginated(tmp_path / "rollout-b-thread_next.jsonl", "thread", 2, response("message", role="assistant", content="Done"),
                     history_base={"thread_id": "thread"})
    runner = CliRunner()
    result = runner.invoke(app, [str(last), "-o", str(tmp_path / "out.json")])
    assert result.exit_code == 0 and not result.stdout
    assert "Codex · 2 logs · 1 prompt · 1 reply" in result.stderr
    result = runner.invoke(app, [str(last), "--single-file", "-f", "json"])
    assert result.exit_code == 0
    assert [m["text"] for m in json.loads(result.stdout)] == ["Done"]


def test_picker_preview_samples_edges_and_reports_failures(tmp_path: Path, capsys: pytest.CaptureFixture) -> None:
    start = write_jsonl(tmp_path / "first.jsonl", [response("message", role="user", content="Opening question")])
    end = write_jsonl(tmp_path / "last.jsonl", [
        response("message", role="user", content="Outside sample"),
        response("reasoning", content="private" * scripts_agent_export.PREVIEW_BYTES),
        response("message", role="assistant", content="Closing reply"),
    ])
    scripts_agent_export._preview(str(start), str(end), "codex")
    preview = capsys.readouterr().out
    assert "Opening question" in preview and "Closing reply" in preview
    assert "Outside sample" not in preview and "private" not in preview
    scripts_agent_export._preview(str(start), str(tmp_path / "gone"), "codex")
    assert "Preview unavailable" in capsys.readouterr().out


def test_last_searches_past_picker_limit_and_selects_latest_segment(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.chdir(tmp_path)
    root = Path.home() / ".codex/sessions"
    thread = "00000001-1234-1234-1234-123456789012"
    first = paginated(root / f"rollout-a-{thread}.jsonl", thread, 1, response("message", role="user", content="Original"),
                      cwd=str(tmp_path))
    last = paginated(root / f"rollout-b-{thread}_second.jsonl", thread, 2, response("message", role="assistant", content="Latest"),
                     cwd=str(tmp_path), history_base=checkpoint(first, thread))
    for i in range(scripts_agent_export.RECENT_LIMIT):
        other = f"{i:08x}-abcd-abcd-abcd-123456789012"
        path = paginated(root / f"rollout-a-{other}.jsonl", other, 3, response("message", role="user", content="Other"),
                         cwd=str(tmp_path / "elsewhere"))
        scripts_agent_export.os.utime(path, (2000000000, 2000000000))
    result = CliRunner().invoke(app, ["--last", "--single-file", "-f", "json"])
    assert result.exit_code == 0
    assert [(m["source"], m["text"]) for m in json.loads(result.stdout)] == [(str(last), "Latest")]
