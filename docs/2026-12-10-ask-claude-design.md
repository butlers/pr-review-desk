# PR Review Desk: Ask Claude

## Why

Asking Claude about a PR meant leaving the desk for Ghostty. Ask Claude brings that conversation
into the desk, beside the diff, so a question about a line, a concept or the whole change never
needs another window.

## What was picked

The combination of two concepts from the design canvas: a chat panel docked on the right (A), and
threads anchored to lines in the diff (B).

- **The panel is where you talk.** It lists threads: "Whole PR" first, then one per line or range
  you've asked about. Picking one switches the conversation.
- **The diff is where the review comment goes.** A line thread shows a compact card under its line:
  a short excerpt and, when Claude drafted one, a suggested review comment with **Add to review**
  (a pending line comment, same as typing it yourself) and **Edit first** (opens the line composer
  with the text).

## Goals

- Ask about a line or range in two moves: select it (click, shift-click or drag the `+`), then
  **Ask Claude** in the line composer, the `?` in the gutter, or ⌘J.
- Answers stream in as they're written.
- A thread can carry on in Ghostty with its whole history (`claude --resume`).
- Nothing reaches GitHub without the usual review flow.

## Non-goals

- Claude editing files or running anything but read-only git and search.
- Sharing threads with anyone: they live in the desk's state folder only.
- Line links in answers that jump the diff (later).

## How it works

**Storage.** Threads live in `<n>.chat.json` beside the desk state, not in `<n>.desk.json`, so a
long answer being saved never races a viewed-file or draft write. Each thread keeps its anchor
(`path`, `side`, `line`, optional `start_line`/`start_side`, `head`), its Claude session id and
its messages.

**Running Claude.** One headless `claude -p` per message, in the repo checkout, with
`--output-format stream-json --include-partial-messages`. The first message starts the session
with `--session-id <uuid>`; later ones `--resume` it. Tools are limited to Read, Grep, Glob and
read-only git/search Bash commands; edits, web access and the `gh` posting commands are denied,
and MCP servers are skipped (`--strict-mcp-config`). It runs on the same Claude login as the
terminal, so it uses the subscription unless an `ANTHROPIC_API_KEY` is set for the desk.

**Context.** The first message tells Claude the PR, head SHA, merge base, the report's path, and for
a line thread the anchored lines from the diff. It asks for short answers that cite `path:line`,
and, for line threads, puts any suggested review comment in a fenced `review-comment` block, which
the desk lifts out into the suggestion box.

**Streaming.** A background thread reads the JSON lines into an in-memory job (text so far, the tool
in use, error). The page polls `GET …/chat?thread=<id>` while a job runs. When it ends, the
final answer is saved to the thread.

**One session per thread.** A line thread stays about its lines, and Ghostty resumes exactly the
thread you're looking at. The trade-off: line threads don't see what was said in Whole PR.

## Calls I made (check these)

1. Read-only Claude, as the composer says.
2. One Claude session per thread, not one per PR.
3. The panel works in both modes; inline cards only exist in Changes mode, where the diff is.
4. A thread whose head is older than the diff keeps its conversation but loses its inline card,
   and the panel marks it "older commit".
5. Ten minutes per answer, then it's stopped.
