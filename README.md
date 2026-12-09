# PR Review Desk

A local web app for working through AI-written pull request reviews. It reads review reports from a folder, lists the
PRs in a queue, and lets you post the suggested comments, dismiss them, re-check them after new commits, and approve
the PR, all through the `gh` CLI.

It has two modes, switched from the top bar (or `c`):

- **Review**: the review's TL;DR, its findings with the code they point at, ready-to-post comments, and Approve.
- **Changes**: a GitHub-style diff with a file tree, syntax highlighting and word-level changes. Click any line (or
  shift-click / drag the `+` for a range) to leave a comment, post it on its own, or collect comments and submit them
  as one review (Comment, Approve or Request changes).

Everything runs on `127.0.0.1`; nothing is hosted.

## Requirements

- Python 3.9+ (standard library only)
- [`gh`](https://cli.github.com/), signed in
- `git`, and a local clone of the repo you review (used for code snippets and diffs)
- Optional: [Claude Code](https://claude.com/claude-code) at `~/.local/bin/claude`, which the watcher and the
  re-check feature call to produce reviews

## Setup

```sh
cp desk.config.example.json desk.config.json   # then edit it
python3 server.py                               # serves http://127.0.0.1:47821
```

`desk.config.json` (not committed):

| Key | Meaning |
|---|---|
| `repo` | `owner/name` of the repo whose PRs you review (required) |
| `repo_checkout` | Path to a local clone of that repo, used read-only for snippets and diffs |
| `watch_channel` | The channel name the watcher reads PR links from, shown in the UI |
| `linear_workspace` | Linear workspace slug for ticket links (optional) |
| `reviews_dir` | Where review reports live (default `~/.claude/pr-reviews`) |

Reviews are JSON files in `<reviews_dir>/desk/<number>.json`. Desk state (edits, dismissals, pending comments, viewed
files) is kept beside them in `<number>.desk.json`, and parsed diffs are cached per commit in `<reviews_dir>/diffs/`.

## Security

The server only answers requests whose `Host` is local, and every write needs a per-install token (`.desk-token`,
created on first run, not committed). Posting to GitHub always asks for a second click to confirm.

## Keyboard

| Key | Action |
|---|---|
| `c` | Toggle Review / Changes |
| `[` / `]` | Previous / next PR (Changes) |
| `j` / `k` | Next / previous file (Changes) |
| `q` | Show the PR queue (Changes) |
| `/` | Filter files (Changes) |
| `⌘↵` | Add the comment you're writing to your review |
