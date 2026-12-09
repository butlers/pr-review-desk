# Review flow settings: design

## Why

PR Review Desk is public now, but a stranger who clones it gets the screens with nothing to fill them.
The reviewing itself lives outside the repo, in two personal Claude skills:

- A watcher skill: the ordered steps. It reads Slack for new PRs, filters them, reviews each one,
  runs a skeptic pass, writes the report, turns it into desk JSON, and sends a Slack DM and a Mac notification.
- A review skill: how one review is judged: contract first, a product lens, verifying
  each finding, and the owner's voice.

Both are hard-wired to one company: the Slack channel and user IDs, the repo, the team's Linear ticket prefix,
and the owner's voice. The desk only runs `claude -p "Run one tick of the watcher skill"` every 10 minutes and
reads the files that come out.

The goal is that anyone can shape **both** halves from inside the desk: which steps run and in what order,
and how each step behaves, through their own instructions and their own Claude skills. Editing should be easy,
and so should reconfiguring later.

## Goals

- A **Flow** tab, the third tab after Review and Changes, where the user edits their review flow.
- The flow is an ordered list of steps. Each step has an on/off switch, free-text instructions, and attached
  Claude skills.
- Built-in steps: **Find PRs**, **Review**, **Double-check** and **Notify**. Users can add **custom steps**,
  such as "run the tests" or "check the linked Figma".
- Steps can be reordered, within the rules below.
- **Try on a PR**: run the flow on one PR to test changes, without touching the real review.
- The flow is stored as plain markdown files, so it can be edited in any editor, shared and versioned.
- A generic **starter flow** ships in the repo. The owner's own flow becomes their own local, uncommitted
  flow and keeps working exactly as it does today.

## Non-goals

- Editing the rest of `desk.config.json` (repo, checkout path) from the UI. It stays a file for now.
- A library or marketplace of shared flows. Sharing a flow means copying the folder.
- Several flows, for example one per repo. There is one flow per desk.
- Changing the Review or Changes tabs, apart from two small additions: extra sections written by custom steps
  are shown under the TL;DR, and step failures appear on the watch bar.

## Anti-goals: things that would make this a failure even if it works

- A user's edit breaks the Review screen: the report doesn't parse, and the PR silently never appears.
  The format the desk parses must not be editable, and a parse failure must be visible.
- The owner's current reviews get worse after migrating. The migrated flow has to produce the same reports.
- A flow run posts to GitHub on its own. Posting stays a desk action the user clicks.

## Approaches considered

1. **Step cards in a Flow tab, saved as files** (picked). A visual editor over a `flow/` folder of markdown
   files. It's easy for newcomers, files make it shareable and git-friendly, and attaching skills lets people
   bring an existing setup without rewriting it.
2. **Files only, no UI.** Much less to build, but hard to discover and easy to break, for example by
   deleting the review step.
3. **One big prompt text box.** The simplest to build, the easiest to break, and unreadable once it grows.
   Dropped.

For where the editor lives, the user saw mockups and picked a **third tab** (Review · Changes · Flow) over a
⚙ settings drawer. Writing instructions needs room, and the tab is easy to find.

## What the user sees: the Flow tab

The tab strip gains a third tab, `⚙ Flow`, whose count reads "N steps". `c` still toggles between Review and
Changes only. The Flow tab is reached by click or with `f`.

The page has a header and a two-column body.

- **Header:** "Your review flow", a pill reading "saved to flow/ · edited <time>", **Open folder** (reveals
  `flow/` in Finder), **Reset to starter** (armed double-click confirm), and **▶ Try on #<n>**, which defaults
  to the PR selected in the queue.
- **Left column:** the steps as a connected vertical list. Each card shows a drag grip, a number, the name,
  a one-line summary (the source, "1 skill · 14 lines", "off"), and an on/off switch. Below the list is
  **+ Add a step**, which creates a custom step named "New step".
- **Right column:** the editor for the selected step.
  - Name. Built-in step names are fixed; custom step names can be edited.
  - The file path pill, the on/off switch, and Delete for custom steps.
  - Step-specific controls, if any (below).
  - **Skills this step uses:** chips with ✕, plus "+ add". Adding opens a list of skills found in
    `~/.claude/skills/*/SKILL.md` and `<repo_checkout>/.claude/skills/*/SKILL.md`, each with the first line
    of its `description`.
  - **Instructions:** a monospace textarea that grows with its text.
  - On Review only, a gold **🔒 Added by the desk** box. It holds one sentence plus "See exactly what's added",
    which expands to show the exact desk-owned text appended to this step.
  - The footer reads "⌘S saves · the next run uses it". It saves automatically 800 ms after typing stops,
    and ⌘S saves at once.

### Step-specific controls

- **Find PRs:** where new PRs come from, as a segmented choice.
  - **Review requested from me:** `gh search prs --review-requested=@me --state=open`.
  - **A Slack channel:** a channel name field. Needs the Slack connector in Claude.
  - **A label:** a label name field.
  - **Every open PR:** every open PR in the repo.
  - There is also a "Skip my own PRs and bots" toggle, on by default, and a working-hours setting: days and
    a start and end hour, defaulting to Mon–Fri 09–17. The watcher already enforces working hours; this
    moves the hard-coded values into the flow.
- **Notify:** checkboxes are out (the user asked for none anywhere), so this is two toggle switches:
  **Mac notification**, and **Slack DM to me** (needs the Slack connector, plus a "my Slack user" field).
  With both off, the PR simply appears in the queue.
- **First run** (Find PRs, for every source): "Look back" in days, default 2. On a fresh desk, with no
  `last_ts` and an empty `reviewed`, only PRs created or posted in that window are picked up. After that, a
  PR that's already been seen is never picked up again. *(Designer's call: it stops a stranger's first start
  from working through a whole backlog of open PRs.)*
- **Review**, **Double-check** and custom steps have no extra controls.

### Rules the editor enforces

- Find PRs is always first and cannot be moved, deleted or turned off.
- Review cannot be deleted or turned off. Without it the desk has nothing to show.
- Notify is always last and cannot be moved, so the DM and the Mac notification always describe the final
  report.
- Double-check and custom steps can be dragged anywhere between Review and Notify. Double-check and Notify can
  be turned off. Built-in steps can't be deleted; custom steps can.
- A drop onto an invalid spot snaps back, with a one-line reason under the list.

## Storage

```
flow.starter/            committed: the generic starter flow
  01-find.md
  02-review.md
  03-double-check.md
  04-notify.md
flow/                    gitignored: the user's flow. Copied from flow.starter/ on first start if missing.
```

Each step is one markdown file with front matter:

```markdown
---
step: review            # find | review | double-check | notify | custom
name: Review            # display name; editable only for custom
enabled: true
skills: [my-review-skill]
# step-specific keys, e.g. for find:
# source: review-requested | slack | label | all
# slack_channel: "#pull-requests"
# label: needs-review
# skip_own_and_bots: true
# hours: {days: [1,2,3,4,5], start: 9, end: 17}
# notify: {mac: true, slack_dm: false, slack_user: ""}
---
Free-text instructions, written by the user.
```

- The two-digit filename prefix is the order. Reordering in the UI rewrites the prefixes.
- The desk reads the folder fresh at the start of each run, so editing files directly works. The Flow tab
  re-reads when it's opened and when the window gets focus.
- Python 3.9 stdlib has no YAML, so front matter is a small `key: value` parser limited to the keys above.
  Lists and the `hours` and `notify` maps are written as inline JSON. The desk writes the files itself, so it
  can keep to that subset.
- A file the desk can't parse shows as an error card in the list, with the file name and the reason. It
  doesn't block the other steps, but runs are refused until it's fixed: a run with a missing Review step
  would be worse than no run.

## How a run works

Today one `claude -p` session runs the whole watcher skill. Instead, **the desk drives the steps itself**,
one `claude -p` call per step per PR. That's what makes per-step instructions, step order, Try on a PR, and
clear per-step failures possible. (This is the designer's call; see "Left to the builder" for what stays
flexible.)

Per watcher tick:

1. **Find PRs.** The desk does this itself, with no Claude call, for review-requested, label and all-open:
   `gh` lists the PRs, then the desk applies the existing state rules (already reviewed, ≥2 failures, drafts
   parked, at most 3 per tick, oldest first). For a **Slack channel** source it runs one `claude -p` that
   reads the channel since `last_ts` and replies with JSON `{"prs": [...], "newest_ts": "..."}`, then
   applies the same rules. The step's free-text instructions go into that call. For the gh sources, the
   instructions are applied by a short `claude -p` filter call only when the text is non-empty.
2. For each PR, run the remaining enabled steps in order. Each step is one `claude -p` in `repo_checkout`
   with `--permission-mode auto`. The prompt is the desk preamble, then the skills, then the instructions,
   then the step contract (below).
3. After the last step, the desk converts the report to desk JSON, which is `report_to_doc.py` moved into
   the desk. It also records state and does the Mac notification itself.

**Desk preamble**, prepended to every step, desk-owned:

- the PR number, URL, title, author and head SHA;
- how to read PR code: `git show refs/desk/pr/<n>:<path>`, never check out;
- never post to GitHub;
- only the Notify step may message anyone;
- where the report file is.

**Skills:** "Invoke the `<name>` skill and follow it", once per attached skill, before the instructions.

**Step contracts**, appended, desk-owned and shown in the 🔒 box for Review:

- **Review:** write `~/.claude/pr-reviews/<n>.md` in exactly the current layout: header, Author line,
  URL, `## TL;DR`, `## Review` with items in the `**N. Title**` / `- **File:**` / `- **Comment:**` shape,
  an optional `Also:` line, and `## Candidates checked and dropped`. The `Ticket:` value becomes free text,
  and the converter stops matching only the team's ticket prefix. Reply with one line, `<n> | <count> | <titles>`.
- **Double-check:** edit the report in place, moving only refuted items to the dropped section and
  renumbering. Don't add or reword items. Same reply line.
- **Custom:** may read the report and may append a `## <step name>` section before
  `## Candidates checked and dropped`. Must not change the items. The Review tab shows extra sections under
  the TL;DR.
- **Notify:** the desk sends the Mac notification itself. If Slack DM is on, one `claude -p` sends it with
  the step's instructions; the message content comes from the report as today.

**Publishing happens once, at the end.** During a run the report is written to
`~/.claude/pr-reviews/running/<n>.md`. After each step the converter runs as a private parse check, with
nothing written to `desk/`. If the check fails, that step's output is rolled back to the last report that
parsed, and the failure is recorded against the step. Only when the last step before Notify finishes is the
report moved to `<n>.md` and `desk/<n>.json` written, so the Review tab never shows an item that Double-check
later drops.

**When a PR is reviewed again** (a Try that's kept, or a manual fresh pass), any existing `<n>.desk.json`
is renamed to `<n>.desk.prev.json` and the desk starts fresh. Edits and dismissals are tied to item numbers
and would otherwise land on the wrong items. If any comment from the old review was already posted, the
armed confirm says so: "2 comments from the old review are already on GitHub." Posted comments stay on
GitHub untouched.

**Failures** show on the watch bar as "Review failed on #2932: <reason>", with a link to the log. They
count toward the existing 2-strike `failures` rule. A failed Double-check or custom step keeps the last
good report and doesn't count as a strike.

**Watcher alerts** are sent by the desk itself, outside the per-PR run, through whatever Notify has switched
on (a Mac notification, a Slack DM, or both):
- "couldn't review #n twice, skipping it";
- "can't read <channel>, watcher is stalled", at most once an hour.

These keep today's two watcher alerts. With Notify fully off they show only on the watch bar.

**Linear lookup** (`<n>.linear.json`) stops being hard-coded. It becomes part of the owner's migrated Review
instructions. The desk keeps showing the ticket chip when the file exists.

**Recheck** (`RECHECK_PROMPT`) is unchanged by this work.

## Try on a PR

- It runs every enabled step after Find PRs, using the current flow, on the chosen PR. Output goes to
  `~/.claude/pr-reviews/try/<n>.md`, and the real report is untouched.
- The Flow tab shows live progress: each step card turns running, then done or failed, with elapsed time.
- When the run finishes, a panel below the editor shows the produced review, rendered the way the Review tab
  renders items. It has **Keep this review**, which replaces the real report and desk JSON (armed confirm),
  and **Discard**.
- One Try runs at a time. It doesn't block the watcher, but the two never run the same PR at once.
- Notify is skipped during a Try.

## Migration for the owner

The owner's `flow/`, which is gitignored and never committed, is generated from their existing skills:

- **Find:** source `slack`, the team's PR channel. The instructions carry the author and bot exclusions, the draft
  handling, and the "collect links to the team repo's PRs" rule.
- **Review:** the existing review skill attached. The instructions carry the TL;DR guidance from the watcher skill and
  the Linear `linear.json` lookup.
- **Double-check:** the watcher skill's skeptic prompt as instructions.
- **Notify:** Mac on, Slack DM on to the owner's user ID, with the watcher skill's DM layout as
  instructions.

The watcher skill's "Talking about a review" section stays in the skill: it's chat behaviour, not the flow.

**Cutover.** A `runner` key in `desk.config.json` picks between `"flow"`, the default and the only option
the README documents, and `"pr-watch"`, the current `WATCH_PROMPT` tick that runs the existing watcher skill. The owner's config is set to
`"pr-watch"` until Try on a PR has passed the check below. Then the owner flips it, and only one runner ever
touches `state.json`. Once flipped, the `"pr-watch"` runner path and the tick half of the watcher skill are deleted in a
follow-up. Make sure no `/loop` of the watcher skill is running anywhere after the flip.

**Check:** run Try on a PR on two PRs that already have reports, and compare item titles and counts with the
existing reports. LLM output varies, so this is a sanity check, not an equality test.

## Starter flow (committed)

Generic, with no company names:

- **Find:** review requested from me.
- **Review:** short instructions covering what counts as critical (user-visible breakage or on-call pain,
  never style), at most 5 items, two sentences each, and a neutral voice. No skills attached.
- **Double-check:** a generic version of the skeptic prompt.
- **Notify:** Mac notification only.

The README gets a "Shape your review flow" section.

## Left to the builder

- The exact visual details of the Flow tab, within the mockup the user picked (A in
  `pr-desk-mockups/.../flow-settings.html`) and the desk's existing look.
- Drag-and-drop implementation: native HTML5 DnD is fine.
- Whether the Slack-source Find call and the filter call are one call or two.
- Log layout, and how step progress is polled. The desk already polls `/api/watcher`.
- Timeouts per step. The current tick limit is a reasonable starting point per step.
