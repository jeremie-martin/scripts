# agent-export

Export visible Claude, Codex, and Antigravity CLI conversations from local session logs.

## Install and update

From the repository root:

```sh
uv tool install --editable tools/agent-export
```

Source edits are live. After changing dependencies or entry points, repeat the command
with `--reinstall`. Use `uv tool uninstall scripts-agent-export` to uninstall.
For an installation independent of this checkout, use wheels as described in
the root README. Shared-library consumers must include the clipboard wheel.

## Use

```sh
agent-export SESSION_ID        # saves ./DATE-TITLE.md, e.g. 2026-09-22-review-prompt-add-improvements.md
agent-export                   # choose a recent session with fzf (this project's sessions first)
agent-export --last            # most recent interactive session in this project
agent-export SESSION_ID > x.md # piped or redirected output is markdown on stdout
```

For Claude and Codex, use the session ID printed when the session closes. For
Antigravity CLI, use the conversation ID from `~/.gemini/antigravity-cli/brain/<id>/`
or select the conversation by project and title in the picker. All three providers
also accept a direct path to a JSONL transcript. In a terminal, the transcript is saved in the current directory under
the session's start date and title. The save confirmation reports the provider,
source log count, prompt and reply counts, and estimated token count on stderr.
For automatically named files, re-exporting updates an existing transcript when
its header or JSON messages identify the same source log. If a name is already
taken, the exporter adds a short session ID and, if needed, a number. An empty
JSON array carries no source information, so a later export preserves that file.
An explicit output filename writes to the path you chose.

```sh
agent-export SESSION_ID -o notes/         # into a directory, with the default name
agent-export SESSION_ID -o session.json   # format follows the extension (.md, .txt, .json)
agent-export SESSION_ID -o -              # stdout, even in a terminal
agent-export --last -f json               # override format (markdown, text, json)
agent-export SESSION_ID --tools full      # tool calls, arguments, and results
agent-export SESSION_ID --tools none      # omit activity summaries
agent-export PATH --single-file           # just this log, without linked history
agent-export SESSION_ID --strict          # refuse to export if anything may be missing
```

The picker and `--last` select interactive sessions with a prompt, excluding
`codex exec` runs and subagents. A project is the nearest Git working tree or,
outside Git, the exact working directory. `--last` searches by last log update
and fails if the project has no match. Use it without a session ID or path.

The picker needs `fzf` and uses `bat` when available. Its preview samples the
first and last 128 KiB for an opening prompt and recent reply. Large records
can fall outside the sample. Enter exports the full selection.

`--tools summary` is the default. Markdown and text include activity summaries.
JSON contains individual messages, so `summary` and `none` give the same JSON.
`full` replaces summaries with recorded tool details in all formats.

Older commands still accept `--single-session`, `--no-activity` and
`--include-tools`. The latter retains both summaries and details unless paired
with `--no-activity`. Use these tool flags separately from `--tools`.

## What a transcript contains

The export is meant as context for another agent, so it keeps what was said and
compresses what was done:

- A header with the title, project directory and git branch, date range, every model
  and reasoning effort used, the session ID, and the source log path.
- The conversation in turns: one `## User` or `## Agent` section per speaker change,
  including slash commands, questions and choices, submitted answers, proposed plans
  and approvals, messages queued while the agent was working, readable summaries,
  and attachment references.
- One line at the end of each agent turn summarizing its tool use, such as
  `Tool activity: 28 commands; edited src/server.py, README.md; 2 web lookups.`
  This typically adds 1–3% to the transcript.
- A quoted note where the model or effort changed, or where a turn was interrupted,
  rolled back, or compacted.

By default, model reasoning, tool calls and their output, and injected setup context
are omitted. Add `--tools full` to include recorded tool calls, arguments, and
results in source order, including executable tool scripts, shell calls, and web
search calls. Codex's separately recorded nested tool results are retained even
when the surrounding script did not return them. Tool details appear as labeled
JSON blocks in Markdown and text.
Only details present in the source logs can be exported; truncated tool output
cannot be recovered.

All modes omit Claude API request snapshots, tool definitions, and Codex's injected
repository instructions and configuration updates. The export gets Codex model and
reasoning effort from the turn context. Adding tool details preserves the same
visible conversation.

The `text` format has the same structure without markdown; `json` is one object per
message with its source file, JSONL line, and timestamp. With `--tools full`,
tool messages have the roles `TOOL_CALL` and `TOOL_RESULT`; their `text` field
contains the recorded payload serialized as JSON, including call IDs when present.

## How session history is selected

Claude continuations follow explicit links in both directions. Copied messages
are deduplicated by UUID. Pending questions and plans can receive answers in
later files.

Codex stores a conversation under a thread ID. Each resume can have its own
storage ID. ID lookup, the picker and direct paths use the same ordering across
active and archived rollouts. The picker shows one row per resolved Codex thread.
The export keeps the thread's original title and start date and marks each file
boundary. Earlier exchanges remain visible after a rollback or a resume from an
older checkpoint.

Some paginated rollouts start another segment without a history checkpoint.
The exporter keeps these segments together when the thread and session IDs
agree, storage IDs are distinct, and the project and chronology are consistent.
It marks the missing checkpoint and treats the segment as a fresh context.
Conflicting logs remain ambiguous. To inspect just one file, pass its path
with `--single-file`.

A fork keeps its own identity. When it references inherited history, the exporter
checks the parent file's byte offset and record ordinal and reads only the prefix
ending at that checkpoint. Later parent turns and sibling branches stay separate.
Missing, cyclic or inconsistent links warn and prevent a strict export.
`--single-file` skips inherited history as well as resumes.

Codex response, event and completed-item records are matched by occurrence
within a turn. Repeated replies survive. Interruptions, goal context and
subagent updates appear as notices. Tool search and recorded collaboration
results are available with `--tools full`. Older flat Codex rollouts use
the same message and tool extraction rules.

Antigravity CLI writes its transcripts in `brain/<id>/.system_generated/logs/`.
ID lookup and the picker prefer `transcript_full.jsonl` and fall back to
`transcript.jsonl` when only the compact copy exists. An explicit JSONL path
exports that file. Outside the provider directory, the exporter derives the ID
from the resolved file path so copies with identical filenames can be exported
together. The export keeps user requests, replies, attachment references,
and readable checkpoint summaries. It omits model thinking and injected IDE
context. With `--tools full`, it also includes the calls and results recorded
in the transcript. Skipped step numbers and truncation affecting the selected
export produce warnings and prevent a `--strict` export. Truncation confined
to discarded IDE context or thinking is ignored. If a damaged or unframed
request has multiple indistinguishable boundaries, the exporter warns and keeps
the prefix it can identify as user text. Strict checks apply to the selected
conversation, including any joined files.

Images, audio, and documents retain references or explicit embedded-attachment
placeholders; their binary contents are not included. Some Codex compactions
contain only encrypted summaries: the export marks that limitation and preserves
the readable history. Unknown conversation blocks, malformed JSON lines, and missing
linked sessions or Codex history produce warnings on stderr. A partial Codex write that is
followed by the complete record loses nothing and is skipped silently. Questions
embedded inside executable tool scripts cannot currently be reconstructed; detected
calls produce a warning. This is a readable transcript, not a lossless backup; keep
the original JSONL files when archival completeness matters.

To audit format coverage against recent local logs without printing their text:

```bash
uv run --project tools/agent-export python tools/agent-export/dev/audit_agent_export.py --days 7
uv run --project tools/agent-export --locked pytest tools/agent-export/tests
```

The audit selects files by modification time and inspects their full history,
including subagent logs as format samples. It checks both export modes, then joins
interactive conversations and checks both modes again. It reports structural
counts, warnings, Codex machine events attributed to the user, missing human
dialogue or recognized dialogue-tool calls, and missing tool details. It omits
conversation text. It exits nonzero on
problems. This checks format coverage; it cannot guarantee support for future
agent log formats. Unknown conversation records still warn, and `--strict` refuses
to write an incomplete export.


## Develop

```sh
uv run --project tools/agent-export --locked pytest tools/agent-export/tests
uv build tools/agent-export
```

The project lockfile controls the development environment. `uv tool install`
resolves the declared package requirements separately; it does not consume that lockfile.
