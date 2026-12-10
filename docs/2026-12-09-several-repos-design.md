# Several repos, one queue — design

Date: 2026-12-09. Status: approach and mockup approved by the owner.
Mockup: `docs/mockups/several-repos/` (Main = Flow tab, Queue = review queue; copied from the approved canvas with repo names made generic).

## Why

Today the desk watches one repo, named by hand in `desk.config.json`, and the owner's
flow finds PRs by reading Slack. Someone picking up the tool from GitHub has to edit a
config file before anything works, can only watch one repo, and the Slack source only
makes sense inside one company. The owner wants anyone to be able to point the desk at
any GitHub repos from the app itself, and get every open PR there except their own.
The owner will watch one repo for now; several must work.

## Goals

- A **Repos to watch** list in the Flow tab's Find PRs step: add a repo by `owner/name`
  or GitHub URL, optionally with a local checkout path; switch it on or off; remove it.
- Every enabled repo is checked each tick with the step's chosen source (every open PR,
  review requested, label, or Slack links), skipping the user's own PRs and bots.
- One combined review queue. Every row and the review header show the repo; chips above
  the queue filter by repo ("All repos · 5", "web · 4", …).
- Everything that acts on a PR (reviews, Changes view, line comments, approve, re-check,
  Try, Keep, Open in Ghostty, notifications) goes to that PR's own repo and checkout.
- A repo with no checkout path gets a desk-managed clone, so a new user only types
  `owner/name`.
- The owner's existing reviews, edits, dismissals and drafts carry over untouched, filed
  under their work repo.

## Non-goals

- GitHub Enterprise hosts, GitLab, Bitbucket.
- Per-repo flows (different Review instructions per repo). One flow covers every repo.
- Watching a whole org or "all repos I have access to".
- Multi-repo for the legacy `pr-watch` runner (see Decisions).

## Anti-goals (a failure even if it works)

- Two repos that both have a #2932 show, act on or overwrite each other's review.
- Posting a comment or approval to the wrong repo.
- Losing or orphaning any of the owner's existing reviews and desk edits in the move.
- A repo the user turned off or removed still gets reviewed, or a removed repo's old
  reviews vanish from the queue without the user asking.

## Approaches considered

- **A. One combined queue across every repo (chosen).** Repo list in settings, all PRs
  in one queue tagged by repo. Biggest change, but the only one where the user sees
  everything in one place.
- B. Same repo list, a repo switcher, one repo on screen at a time. Less risky, but the
  user flips between repos to see what's waiting.
- C. One desk process per repo. Almost no code, but no in-app setup and not "several
  repos in one tool".

## Design

### Where repos live

The repo list is a setting of the Find PRs step, in `flow/01-find.md` front matter:

```
repos: [{"repo": "owner/name", "checkout": "", "enabled": true}]
```

- `repo` is stored as the user typed it after normalising (`owner/name`, URL and `.git`
  stripped). Matching is case-insensitive; the key on disk is lower case.
- `checkout` empty means desk-managed.
- The starter flow ships `repos: []`. A flow with no enabled repo is not runnable, and
  the Flow tab says "Add a repo to watch" the same way it reports other order problems.
- `desk.config.json`'s `repo` and `repo_checkout` become optional. On first start after
  this change, if the find step has no `repos` key and the config names a repo, that
  repo (with its checkout) becomes the list's first entry. After that the config keys
  are ignored, and the README says so.

### One folder per repo

Every repo gets its own folder with the same inside layout the desk uses today:

```
~/.claude/pr-reviews/repos/<owner>/<name>/
  <n>.md  <n>.desk.json  <n>.desk.prev.json  <n>.recheck.json  <n>.linear.json
  desk/<n>.json  running/  try/  logs/  index.md  state.json
```

- Code that took `REVIEWS` now takes the repo's folder. A PR is identified everywhere by
  `(repo, number)`; the client uses the string key `owner/name#n`.
- The watcher's `state.json` (since, last_ts, reviewed, strikes, drafts, retry,
  filtered_out, step_failures) is per repo, so first-run look-back and strikes work per
  repo. Slack's `last_ts` stays in one shared top-level `state.json`, because one
  channel read serves every repo.
- `refs/desk/pr/<n>` refs need no change: each lives in its own repo's checkout.
- Two entries may not share a checkout path (refused with a message).
- A repo removed from the list keeps its folder. Its reviews still show in the queue,
  marked "not watched", and stay readable; actions needing its checkout say the
  checkout is missing if it is. Re-adding the repo picks the folder up again.

### Moving the owner's existing reviews

On first start, if top-level review files exist (`desk/*.json`, `<n>.md`, …) and no
`repos/` folder does, move them into `repos/<owner>/<name>/` of the configured repo, in
one pass that writes a marker file last, so an interrupted move resumes. Take a backup
copy of the reviews folder first (`pr-reviews.bak-YYYYMMDD-HHMMSS`). The top-level
`state.json` moves too, minus Slack's `last_ts`.

### Desk-managed clones

- Location: `~/.claude/pr-desk/repos/<owner>/<name>` (gitignored).
- Cloned in the background when the repo is added (or on start if missing) with
  `gh repo clone owner/name <dir> -- --filter=blob:none`, so it is fast and small.
- Status shown in the Repos list: Cloning…, Ready · N open, or the error with a Retry.
  The watcher skips a repo that isn't ready and says so on the watch bar.
- Removing a repo does not delete its clone (a later Remove-clone action can).

### Finding PRs

- Each tick, for each enabled, ready repo, run the source's `gh` query with
  `--repo owner/name`, then apply the existing filters (own and bots, drafts, already
  reviewed, strike limit, the instruction filter).
- Merge candidates across repos oldest first, and review at most three per tick in
  total, as today.
- Slack source: one channel read collects links to any listed, enabled repo
  (`github.com/<owner>/<name>/pull/<n>` for each), and each link goes to its repo.
- "You're `<login>` on GitHub" comes from `gh api user` once per server start.

### Server and UI

- Every per-PR route gains the repo: `/api/pr/<owner>/<name>/<n>/<action>`.
- Review JSON carries `repo`; queue rows and the review header show the short repo name
  in a mono tag, the header the full `owner/name`. GitHub links are built from the
  review's own repo, not a global.
- Repo filter chips above the queue, with counts; the choice is remembered like the
  existing filters. With one repo the chips are hidden.
- Repos list UI as in the mockup: table of repo, checkout, status, on/off switch, Remove;
  an Add row with `owner/name`, optional checkout path, Add repo. Adding checks the repo
  exists with `gh repo view` before saving and shows GitHub's error if not.
- Try panel: a repo picker beside the PR-number box when more than one repo is listed.
- Notifications and the Slack DM name the repo ("web #2941").
- Open in Ghostty starts in the PR's repo checkout.
- Skills list for the editor: user skills plus each ready checkout's `.claude/skills`.

### Failure, freshness and edge cases (builder check, settled)

- **Which PRs a repo brings in (owner's call).** Every open PR that isn't the user's own
  (or a bot's) and isn't a draft, however old. There is no look-back window for the
  GitHub sources: a newly added repo's existing open PRs are all reviewed, three per
  tick, oldest first. A draft is skipped until it's marked ready for review, then
  reviewed. `look_back_days` stays only for the Slack source.
- **A failing repo is isolated.** A repo whose `gh` query fails (no access, renamed,
  deleted) gets its own error status in the Repos list and its own stalled-Find alert
  (at most hourly, as today); the other repos keep being checked. Strikes and step
  failures are already per PR, and now live in that repo's `state.json`.
- **Step instructions that need the repo get it from the desk.** The runner preamble
  names the PR's `owner/name`, and the built-in Notify layout builds links from it.
  Migration never rewrites a user's own instructions; the owner's local flow is updated
  by hand in the same change so its Find and Notify text no longer hard-codes the repo.
- **Migration cases.** Config names no repo but top-level review files exist: don't
  move, show "Add a repo to watch"; the move runs once a repo is added, into the first
  repo added. `repos` already set: no seeding; the move goes into the first entry.
  Marker present: the move is done, whatever else exists. The backup is taken before
  the first file moves; a resumed move does not take another.
- **Everything number-keyed moves into the repo folder**, including the `diffs/` cache
  and `index.md`.
- **Freshness.** Each review already fetches `refs/pull/<n>/head` into the repo's
  checkout and reads the diff with `gh pr diff`; that works on a partial clone. The
  Changes view's base fetch is per repo too.
- **Legacy `pr-watch`** uses the first enabled repo in list order. The list keeps the
  order repos were added; no reordering.
- **A remembered repo chip** whose repo is gone falls back to "All repos".

### Decisions (owner's calls in conversation)

- Option A, one combined queue (owner picked).
- Review every open, non-draft PR not authored by the user, with no age limit (owner).
- Several repos supported; owner uses one for now (owner).
- The mockup's look (owner approved).

### Calls made for the owner (reversible)

- Slack stays a source option, no longer the default, and works across all listed repos.
- The legacy `pr-watch` runner keeps working on the first listed repo only, and is
  marked deprecated in the README; it is removed in a later change.
- Repo list lives in the Find step, not `desk.config.json`.
- Per-repo folders with today's inner layout, rather than renaming every file.
- Three reviews per tick across all repos, oldest first.

## Left to the builder

Exact function signatures, how the repo is threaded through `runner.RunnerConfig`
(likely one config per repo), the clone job's threading, chip styling, and test layout.
