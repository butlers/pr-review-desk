# PR Review Desk: Changes mode

## Why

The desk shows the reviewer's TL;DR and findings, but not the diff itself. Reading the change
means a trip to GitHub's "Files changed" tab. Changes mode brings that view into the desk.

## What was picked

- **Layout B.** In Changes mode the PR queue folds into a slim rail on the left, a file tree
  takes its place, and the diff fills the rest of the screen, the way GitHub lays it out.
- **Toggle 3.** A desk-wide `Review | Changes` switch in the top bar, beside the tally. It sets
  the mode for every PR: pick Changes, and each PR you open lands on its diff until you switch back.

## Goals

- Diffs read like GitHub's: per-file collapsible blocks, hunk headers, old/new line gutters,
  red/green rows, +/− counts per file and for the PR.
- The file tree shows which files carry an open finding (red dot), and the flagged line gets a
  red gutter marker.
- Moving between PRs stays quick in Changes mode.

## Non-goals

- Findings as inline comment threads (option C). Findings stay in Review mode.
- Side-by-side diff, syntax highlighting, commenting on arbitrary lines. All can come later.

## Anti-goals

- Changes mode must not make the desk slow to open or switch PRs.
- Losing track of which mode you're in.

## Approaches considered

| | Layout | Trade-off |
|---|---|---|
| A | Toggle inside the detail panel, queue stays | Least work, but the diff gets ~60% of the width |
| **B (picked)** | Queue folds to a rail, file tree + full-width diff | Most room for the diff, closest to GitHub; switching PR is one step further away |
| C | Findings inline in the diff | Best for weighing findings; needs fallbacks for lines outside the diff |
| D | Findings and diff side by side, scroll-synced | Most work; cramped on narrow screens |

Toggle placement: tabs under the title, a pill on the title row, or **a desk-wide switch in the
top bar (picked)**.

## Design

**Mode.** `state.mode` is `"review"` or `"changes"`, saved in `localStorage` so it survives
reloads. The top-bar switch is the only control. Keyboard: `c` toggles mode. The active mode
also gets a visible tint on the switch, so you can always tell which mode you're in.

**Changes layout.** Three columns: the rail (~36px; shows the queue count, and clicking it or
pressing `q` slides the queue over as a drawer), the file tree (filterable, folders collapsible,
viewed count at the bottom), and the diff. A slim pinned header above the diff keeps the PR
number, title, state pill, `+N −M`, and Open on GitHub. `j` / `k` move between files; `[` / `]`
move to the previous / next PR in the current filter without opening the drawer.

**Diff data.** New `GET /api/pr/<n>/diff` returns the parsed diff as JSON
(`files: [{path, old_path, status, additions, deletions, hunks: [{header, lines: [{kind, old, new, text}]}]}]`).
The server builds it from the local checkout (`REPO_CHECKOUT`), at the PR's current head:
`git diff <merge-base origin/main, head>..<head>`, fetching the head first, the way `_show` does.
The result is cached on disk by head SHA, since a given SHA's diff never changes.

**Finding markers.** For each open finding the server reuses `_location()` (which already
follows re-checks). If the finding's head matches the diff's head, the line gets a gutter marker.
Otherwise only the file gets a dot in the tree.

**Big files.** Files over ~400 changed lines, lockfiles, migrations and generated assets
(`webpack-stats.json`, bundles) start collapsed with a "Load diff" button. Binary files show a
one-line note.

**Viewed.** A Viewed checkbox per file, stored in the desk's per-PR state file next to
dismissals, keyed by head SHA so new commits reset it.

## Calls I made (check these)

1. The diff is at the PR's **current head**, not the reviewed head. If they differ, the
   header says "N commits since review".
2. Diff comes from the local checkout, not `gh pr diff`: it's faster, and it works offline.
3. Unified diff only, no syntax highlighting in v1.
4. `[` / `]` for next/previous PR, so you don't have to open the drawer.

## Left to the builder

CSS details within the existing tokens in `index.html`, the tree-building algorithm, and drawer
animation.
