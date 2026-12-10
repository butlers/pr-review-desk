# PR Review Desk

A local web app for working through AI-written pull request reviews. It reads review reports from a folder, lists the
PRs in a queue, and lets you post the suggested comments, dismiss them, re-check them after new commits, and approve
the PR, all through the `gh` CLI.

It has two modes, switched from the top bar (or `c`):

- **Review**: the review's TL;DR, its findings with the code they point at, ready-to-post comments, and Approve.
- **Changes**: a GitHub-style diff with a file tree, syntax highlighting and word-level changes. Click any line (or
  shift-click / drag the `+` for a range) to leave a comment, post it on its own, or collect comments and submit them
  as one review (Comment, Approve or Request changes).
- **Ask Claude** (`⌘J`): a chat panel beside either view. Ask about the whole PR, or about a line or range with the
  `?` in the diff's gutter or **Ask Claude** in the line composer. Line threads show a card under their line, and a
  review comment Claude drafts can go straight into your review. Each thread is its own `claude` session, so
  **Continue in Ghostty** picks it up with its history. Claude only reads code here; it can't edit files or post.

Everything runs on `127.0.0.1`; nothing is hosted.

## Requirements

- Python 3.9+ (standard library only)
- [`gh`](https://cli.github.com/), signed in
- `git`. Each repo you watch needs a local clone; the desk makes its own if you don't point it at one
- Optional: [Claude Code](https://claude.com/claude-code) at `~/.local/bin/claude`, which the watcher and the
  re-check feature call to produce reviews

## Setup

```sh
python3 server.py                               # serves http://127.0.0.1:47821
```

On first start the desk copies the starter flow from `flow.starter/` into `flow/`. Open the **Flow** tab, and in
**Find PRs** add the GitHub repos to watch: type `owner/name` or paste the repo's link, and optionally the path to a
local clone. Without a path the desk clones the repo itself, in the background, into `repos/<owner>/<name>` (not
committed). From then on the watcher reviews every open PR in those repos that isn't yours, a bot's or a draft,
double-checks each review, and shows a Mac notification. See [Shape your review flow](#shape-your-review-flow) to
change any of it.

`desk.config.json` is optional (copy `desk.config.example.json`; not committed):

| Key | Meaning |
|---|---|
| `repo`, `repo_checkout` | Older installs only: on first start they become the first entry in the repo list, and are ignored after that. `pr-watch` still uses `repo` |
| `watch_channel` | `pr-watch` only: the channel name shown in the watch bar |
| `linear_workspace` | Linear workspace slug for ticket links (optional) |
| `reviews_dir` | Where review reports live (default `~/.claude/pr-reviews`) |
| `runner` | What the watcher runs each tick: `"flow"`, your review flow (the default). `"pr-watch"` is deprecated: it runs a `pr-watch` skill on the `repo` above only |
| `ghostty_app` | Path to Ghostty, for the report's "Open in Ghostty" button (default `/Applications/Ghostty.app`) |
| `chat_effort` | Effort for Ask Claude answers: `low` (default, a few seconds), `medium`, `high` |
| `chat_model` | Model for Ask Claude, e.g. `sonnet` (default: your Claude Code default) |

Each repo has its own folder, `<reviews_dir>/repos/<owner>/<name>/`. Reviews are JSON files in its `desk/<number>.json`.
Desk state (edits, dismissals, pending comments, viewed files) is kept beside them in `<number>.desk.json`, and parsed
diffs are cached per commit in `diffs/`. Reviews from before several repos were supported are moved into the first
repo's folder once, after a backup copy of the whole folder (`<reviews_dir>.bak-<date>`).

All repos share one queue. Each review shows its repo, and with more than one repo, chips above the queue filter by
repo. Switching a repo off stops new reviews; removing it keeps its reviews, marked "not watched".

## Shape your review flow

The watcher runs your **review flow**: an ordered list of steps, checked every 10 minutes. Open the **Flow** tab
(third tab, or `f`) to edit it. Each step has an on/off switch, free-text instructions, and attached skills.

| Step | What it does | Settings |
|---|---|---|
| **Find PRs** | Picks up to 3 new PRs per tick across all repos, oldest first. Always on. | Repos to watch, source (`all` every open PR, `review-requested`, `label`, `slack` links in a channel), skip your own and bots' PRs, working hours, Slack's first-run look-back |
| **Review** | Writes the review report. Always on, and always first after Find PRs. | |
| **Double-check** | Tries to refute each critical item and drops the ones it can. Skipped when nothing is critical. | |
| Custom steps | Anything else, such as "run the tests". Each may add one section to the report, shown under the TL;DR. | Name |
| **Notify** | Tells you a review is ready. Always last. | Mac notification, Slack DM and the user to DM |

Drag cards to reorder the steps in between, and use **+ Add a step** for a custom one.

### The files

The flow lives in `flow/` (not committed), one markdown file per step, named in run order:

```
flow/01-find.md
flow/02-review.md
flow/03-double-check.md
flow/04-notify.md
```

Each file is front matter, one `key: value` per line with JSON values, followed by the step's instructions:

```markdown
---
step: review
name: Review
enabled: true
skills: ["my-review-skill"]
---

Focus on what a user would see break. Report at most 5 items.
```

You can edit the files in any editor (**Open folder** reveals them), copy the folder to share a flow, or keep it in
your own git repo. If a file doesn't parse, the Flow tab shows which one and why, and the watcher doesn't run until
it's fixed. **Reset to starter** puts back the files from `flow.starter/`.

### Attach skills

Under **Skills this step uses**, add any Claude skill found in `~/.claude/skills/` or your checkout's
`.claude/skills/`. The step tells Claude to invoke each attached skill, then follow your instructions. This is the
easiest way to bring a review setup you already have: attach your existing skill to Review, and put only what's
different in the instructions.

### The 🔒 contract

Every step except Find PRs runs with a short desk contract placed after the PR details. It fixes what the desk
needs to read back: the report's exact layout, what Double-check and custom steps may change, and the one-line reply.
You can't edit it, so your instructions and skills can change how a review is done but can't break the Review
screen. The Review step shows its contract in a locked 🔒 block under the instructions. You don't need to repeat any
of it in your own instructions.

### Try on a PR

**▶ Try on <repo> #<n>** runs every enabled step between Find PRs and Notify on one PR, using the flow as it is now. Type a
PR number beside the button, or it uses the PR selected in the queue. With several repos, pick the repo beside it. Each card shows its
progress, and the result appears below the editor. **Keep this review** replaces the real report; **Discard** throws
it away. A Try never sends notifications and never touches the real review until you keep it. If a step fails,
the **log** link shows each call's prompt and output.

### Logs

Each step's call is appended to `logs/<n>.log` in the repo's folder (a Try uses `try-<n>.log`), with the prompt, output, exit
code and time taken. After each step the report as it stood is copied to `logs/<n>.<step>.md`.

### First run

When you add a repo, every open PR in it that isn't yours, a bot's or a draft is reviewed, three per tick, oldest
first, however old. A draft is picked up once it's marked ready for review. With the Slack source, the first read looks
back `look_back_days` days (2 by default), and after that only reads what's new since the last tick.

## Security

The server only answers requests whose `Host` is local, and every write needs a per-install token (`.desk-token`,
created on first run, not committed). Posting to GitHub always asks for a second click to confirm.

The flow's steps run `claude` with auto permissions, and they read text the PR's author wrote: the title, description,
comments and code. Prefer a dedicated checkout (or the desk's own clone) for each repo, and take care with **Every open PR** on a public
repo, where anyone can open a PR. The steps are denied `gh` commands that review, comment on, edit, merge or close.

Ask Claude runs `claude` in the repo's checkout with read tools only: Read, Grep, Glob and read-only `git`/search
commands. Edits, web access, MCP servers and `gh` are off. It uses your Claude Code login, so it counts against your
subscription unless the desk's environment sets `ANTHROPIC_API_KEY`.

## Keyboard

| Key | Action |
|---|---|
| `c` | Toggle Review / Changes |
| `[` / `]` | Previous / next PR (Changes) |
| `j` / `k`, `→` / `←` | Next / previous file (Changes) |
| `q` | Show the PR queue (Changes) |
| `/` | Filter files (Changes) |
| `⌘↵` | Add the comment you're writing to your review |
| `⌘J` | Open Ask Claude, or ask about the lines you're commenting on |
