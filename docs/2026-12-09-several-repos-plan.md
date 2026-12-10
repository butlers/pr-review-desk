# Several repos, one queue — Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** Let the desk watch any number of GitHub repos, listed in the Find PRs step, with one combined review queue.

**Architecture:** A new `repos.py` owns repo names, per-repo folders, checkout paths, validation and the one-time move of existing reviews. The runner already works off a `RunnerConfig` (repo, checkout, reviews folder); the watcher now builds one config per enabled, ready repo and `runner.tick` loops them. The server resolves every per-PR route to a repo `Target` and reads reviews from every repo folder; the page keys every review by `owner/name#n`.

**Tech Stack:** Python 3.9 stdlib (`server.py`, `runner.py`, `flow.py`, new `repos.py`), vanilla JS in `index.html`, `unittest`.

**Spec:** `docs/2026-12-09-several-repos-design.md`

Test command (from `~/.claude/pr-desk`):
`/Library/Developer/CommandLineTools/Library/Frameworks/Python3.framework/Versions/3.9/bin/python3 -m unittest discover -s tests -t .`

## Global Constraints

- Python 3.9, standard library only. `from __future__ import annotations` at the top of every module.
- Public repo: no company names, teammates, Slack IDs or ticket ids in committed files. Example repos are `acme/web`, `acme/api`.
- Repo folder: `<reviews_dir>/repos/<owner>/<name>/` (lower case), same inner layout as today's `<reviews_dir>`.
- Desk-managed clone: `~/.claude/pr-desk/repos/<owner>/<name>` (lower case), via `gh repo clone owner/name <dir> -- --filter=blob:none`. `repos/` is gitignored.
- Repo list: `flow/01-find.md` front matter `repos: [{"repo": "owner/name", "checkout": "", "enabled": true}]`, kept in the order added.
- Matching repo names is case-insensitive; the on-disk key is lower case; display keeps the stored case.
- Client review key: `owner/name#n` (stored case of the repo). API: `/api/pr/<owner>/<name>/<n>/<action>`.
- At most 3 reviews per tick across all repos, oldest first.
- GitHub sources have no look-back window; `look_back_days` applies only to Slack.
- Flow with no enabled repo is not runnable; the problem text is exactly `Add a repo to watch`.
- Two entries may not share a checkout path. Message: `<repo> already uses that checkout`.
- Never post to GitHub from the runner; `NEVER_ALLOWED_TOOLS` unchanged.
- No commits by implementers (the owner commits). Do not touch `flow/`, `desk.config.json` or `~/.claude/pr-reviews` in tests; use temp dirs.

## Review Focus

1. Two repos with the same PR number: queue, actions, Try, Keep, re-check and in-flight claims stay separate (test in Tasks 3 and 4).
2. Migration interrupted halfway, then restarted: no second backup, nothing lost, marker written last (test in Task 1).
3. One repo's `gh` query fails: the other repo is still reviewed this tick, and the failing repo gets its own alert at most hourly (test in Task 3).
4. A removed repo: its reviews still list, marked not watched; the watcher never reviews it (tests in Tasks 3 and 4).
5. A remembered repo chip, or a `#hash`, naming a repo that is gone falls back to All repos and the first review (Task 6, browser check).

---

### Task 1: `repos.py` — names, folders, checkouts, migration

**Files:**
- Create: `repos.py`, `tests/test_repos.py`
- Modify: `.gitignore` (add `repos/`)

**Interfaces:**
- Produces:
  - `class RepoError(ValueError)`
  - `@dataclass Entry: repo: str; checkout: str = ""; enabled: bool = True`
  - `normalise(text: str) -> str` — accepts `owner/name`, `https://github.com/owner/name`, with optional `.git`, trailing `/`, or extra path (`/pull/3`); returns `owner/name` in the case given. Owner `[A-Za-z0-9-]+`, name `[A-Za-z0-9._-]+`. Raises `RepoError("Type a repo as owner/name or paste its GitHub link")`.
  - `key(repo: str) -> str` — lower case.
  - `parse_entries(value) -> list[Entry]` — from the front-matter value; raises `RepoError` for a non-list, a non-dict entry, an invalid name, a non-bool `enabled`, a non-string `checkout`, or a duplicate repo (case-insensitive).
  - `entries_to_value(entries: list[Entry]) -> list[dict]`
  - `folder(reviews_root: Path, repo: str) -> Path` — `reviews_root/"repos"/owner/name`, lower case.
  - `checkout_path(clones_root: Path, entry: Entry) -> Path` — expanded `entry.checkout` when set, else `clones_root/owner/name` lower case.
  - `check_checkouts(entries: list[Entry], clones_root: Path) -> None` — raises `RepoError(f"{repo} already uses that checkout")` naming the earlier entry when two resolve to the same path.
  - `known_folders(reviews_root: Path) -> list[tuple[str, Path]]` — every `repos/<owner>/<name>` folder on disk, as (`owner/name` lower case, path).
  - `sweep(reviews_root: Path, dest: Path) -> int` — moves top-level per-PR files and folders into `dest`; returns how many it moved. Moves: files matching `^\d+\.` (any suffix), `index.md`, and the dirs `desk running try logs diffs` (merge into existing dest dirs file by file, existing dest files are not overwritten: the source copy is moved in under the same name only when dest lacks it, else left in place and counted as not moved). `state.json`: written to `dest/state.json` minus `last_ts` and `slack_error_notified_at` (only when dest has no `state.json`), and the top-level file is rewritten to keep only `last_ts`, `slack_error_notified_at`, `last_tick_at`.
  - `migrate(reviews_root: Path, repo: str, now: datetime) -> str` — returns `"done"` (marker `repos/.migrated` exists), `"nothing"` (no top-level per-PR files; writes the marker), or `"moved"`. Before the first move it copies the whole reviews root to `<reviews_root>.bak-YYYYMMDD-HHMMSS` (sibling) and records that path in `repos/.migrating`; if `.migrating` already exists it takes no new backup. Marker `.migrated` written last, `.migrating` removed after.
  - `has_top_level_reviews(reviews_root: Path) -> bool`

- [ ] **Step 1: Write the failing tests** in `tests/test_repos.py`:
  - `test_normalise_accepts_names_and_links`: `normalise(" acme/Web ") == "acme/Web"`, `normalise("https://github.com/acme/web.git") == "acme/web"`, `normalise("github.com/acme/web/pull/3") == "acme/web"`; `normalise("acme")`, `normalise("a/b/c d")` raise `RepoError`.
  - `test_parse_entries_rejects_bad_values_and_case_insensitive_duplicates`.
  - `test_folder_and_checkout_paths_are_lower_case`; `checkout_path` expands `~`.
  - `test_shared_checkout_is_refused` (two desk-managed entries never clash; two explicit identical paths do, message names the first repo).
  - `test_migrate_moves_everything_and_splits_state`: top level has `12.md 12.desk.json desk/12.json logs/12.log diffs/12-abc.json try/12.md index.md state.json{last_ts, reviewed, slack_error_notified_at}` → all under `repos/acme/web/`; repo `state.json` has `reviewed` but no `last_ts`; top-level `state.json` keeps `last_ts`; a `pr-reviews.bak-*` sibling exists with the original files; returns `"moved"`; second call returns `"done"`.
  - `test_interrupted_migration_resumes_without_a_second_backup`: create `.migrating` naming an existing backup, leave half the files at the top level, call `migrate` → no new `.bak-` sibling, everything moved, marker present.
  - `test_migrate_with_nothing_to_move_writes_marker_and_no_backup`.
  - `test_sweep_never_overwrites_existing_repo_files`.
- [ ] **Step 2:** Run `... -m unittest tests.test_repos` — expect import failure.
- [ ] **Step 3:** Implement `repos.py` per the interfaces. Add `repos/` to `.gitignore`.
- [ ] **Step 4:** Run the full suite — all pass.

### Task 2: The flow knows about repos

**Files:**
- Modify: `flow.py`, `flow.starter/01-find.md`, `tests/test_flow.py`

**Interfaces:**
- Consumes: `repos.parse_entries`, `repos.RepoError`.
- Produces:
  - `flow.DEFAULTS["find"]` gains `"repos": []` and its `source` becomes `"all"`.
  - `flow.runnable_problem(flow)` returns `"Add a repo to watch"` when the find step parses and no entry is enabled (after existing order problems).
  - `flow.save_step` validates a `repos` setting with `repos.parse_entries` and raises `StepError(file, str(error))` on `RepoError`.
  - `flow.find_entries(flow_dir: Path) -> list[repos.Entry]` — the parsed list from the find step, `[]` when missing or broken.
  - `flow.set_find_entries(flow_dir: Path, entries: list[repos.Entry]) -> None` — rewrites only the `repos` key of the find step (atomic, under the flow lock).
- [ ] **Step 1: Tests:** `test_starter_has_no_repos_and_is_not_runnable` (problem == `"Add a repo to watch"`); `test_one_enabled_repo_makes_the_flow_runnable`; `test_disabled_repos_only_is_not_runnable`; `test_save_step_rejects_a_bad_repo_list`; `test_set_find_entries_keeps_instructions_and_other_settings`. Update `test_starter_flow_is_runnable_and_generic` (in whichever test file holds it) to add a repo first.
- [ ] **Step 2:** Run, see failures. **Step 3:** Implement; starter `01-find.md` gets `source: all` and `repos: []`. **Step 4:** Full suite passes.

### Task 3: The runner reviews several repos per tick

**Files:**
- Modify: `runner.py`, `tests/test_runner.py`

**Interfaces:**
- Consumes: per-repo `RunnerConfig` (unchanged fields; `reviews` is that repo's folder).
- Produces:
  - `IN_FLIGHT.claim(pr_key, who)` / `release(pr_key)` where `pr_key = (repos.key(cfg.repo), number)`.
  - `tick(targets: list[RunnerConfig], calls: Calls, flow_dir: Path, now: datetime, shared: Path) -> str` — `shared` is the reviews root; its `state.json` holds Slack's `last_ts`, `slack_error_notified_at` and `last_tick_at`. Each repo's `state.json` (in `cfg.reviews`) holds `since`, `reviewed`, `failures`, `drafts`, `retry`, `filtered_out`, `step_failures`, `waiting`, `find_error_notified_at`.
  - Returns `"flow: not run (Add a repo to watch)"` when `targets` is empty, else the existing line, PRs named `web #12` (short name = part after `/`) when more than one target, `#12` with one.
  - `Trial.status()` gains `"repo"` (the cfg.repo it ran on); `Trial.start(cfg, ...)` claims `(key, n)`; `Trial.keep` writes into `cfg.reviews` of the cfg it was started with (store the cfg) — `keep(cfg, flow_dir)` must refuse with `RunnerError("the try ran on <repo>")` if called with a different repo.
  - Preamble gains a line `Repository: owner/name` after the URL line, from `cfg.repo` (pass cfg or repo into `build_prompt(step, pr, report_path, head, repo="")`).
  - Notify mac title: `"<short> #<n>: <k> critical"`; the Slack DM layout's first line starts `**<short> #<n> ...`. `alert` texts name the repo: `couldn't review web #12 twice, skipping it`, `can't read <source> for acme/web, watcher is stalled`.
- Behaviour:
  - GitHub sources: no `since` filter (owner's call); drafts are tracked in every source (skipped while draft, reviewed once ready); bots and the user's own PRs skipped as today.
  - Slack: one channel read per tick for all targets; the prompt lists `github.com/<owner>/<name>/pull/(\d+)` for each target and asks for `{"prs": [{"repo": "owner/name", "number": 1, "ts": "..."}], "newest_ts": ...}`; hits whose repo isn't a target are ignored; `last_ts` lives in `shared` and is held back to the earliest unreviewed waiting/failed/busy hit across all repos (same rule as today).
  - A repo whose find query raises `StepFailed`: record the failure in that repo's state, alert at most hourly per repo (`find_error_notified_at`), continue with the other repos. A Slack read failure stalls all repos (one alert, `slack_error_notified_at` in shared).
  - Candidates from every repo are merged by created time (Slack: message ts), the oldest 3 reviewed; each repo's `waiting` lists its own leftovers.
- [ ] **Step 1: Tests** (adapt existing tests to call `tick([cfg], ..., shared=tmp)`; existing behaviours must still hold). New:
  - `test_old_open_prs_are_all_candidates_for_github_sources` (a PR 30 days old is reviewed).
  - `test_two_repos_merge_oldest_first_and_cap_at_three` (acme/web PRs 5h,1h old, acme/api PRs 4h,3h,2h → reviews web#a(5h), api(4h), api(3h); each repo's `waiting` right; reports land in each repo's folder).
  - `test_same_number_in_two_repos_is_two_reviews` (both #7 published into their own folders; IN_FLIGHT holding `("acme/web", 7)` doesn't block `("acme/api", 7)`).
  - `test_failing_repo_is_isolated_and_alerts_hourly`.
  - `test_slack_reads_once_and_routes_links_by_repo` (one claude find call, links for an unlisted repo ignored, `last_ts` written to shared state only).
  - `test_no_targets_is_not_run`.
  - `test_preamble_names_the_repo` and `test_notify_title_names_the_repo`.
  - `test_keep_refuses_a_different_repo`.
- [ ] **Step 2–4:** Run, implement, full suite passes.

### Task 4: The server serves every repo

**Files:**
- Modify: `server.py`, `tests/test_server_flow.py` (and a new `tests/test_server_repos.py` if cleaner)

**Interfaces:**
- Consumes: Tasks 1–3.
- Produces:
  - Module values: `REVIEWS_ROOT` (was `REVIEWS`), `CLONES_ROOT = APP_DIR / "repos"`. `REPO`/`REPO_CHECKOUT` remain only as the seed from config.
  - `@dataclass Target: repo: str; folder: Path; checkout: Path; watched: bool; enabled: bool` with `key` property and `short` property.
  - `targets() -> list[Target]` — every listed entry (in list order) plus every unlisted folder on disk (`watched=False`, checkout = desk-managed path).
  - `target(owner: str, name: str) -> Target` — case-insensitive; `DeskError(404, "acme/web isn't a repo the desk knows")` otherwise.
  - Every per-PR function takes `t: Target` first: `_review(t, n)`, `snippet(t, n, i)`, `pr_diff(t, n)`, `pr_status`, `save_edit`, `set_dismissed`, `post_comment`, `approve`, `save_draft`, `post_line_comment`, `submit_review`, `set_viewed`, `open_in_ghostty`, `RECHECKS.start(t, n)`. `gh` calls use `t.repo`; git calls use `t.checkout`; files use `t.folder`. When the checkout dir is missing, actions that need it raise `DeskError(409, "<repo> has no checkout yet")`.
  - `pr_states(t)` and `my_verdicts(t, numbers)` cache per repo key. Diff cache in `t.folder / "diffs"`. Status cache key `(t.key, n)`.
  - `all_reviews()` reads `desk/*.json` of every target; each review gets `repo` (stored case), `key` (`"owner/name#n"`), `watched`.
  - Routes: `ROUTE = ^/api/pr/([A-Za-z0-9-]+)/([A-Za-z0-9._-]+)/(\d+)/(snippet|status|...)$` (groups shift by two). `LOG_ROUTE = ^/api/logs/([A-Za-z0-9-]+)/([A-Za-z0-9._-]+)/(.*)$`.
  - `runner_targets() -> list[runner.RunnerConfig]` — enabled, listed targets whose checkout is a git dir (`(checkout/".git").exists()`).
  - Watcher: flow runner calls `runner.tick(runner_targets(), calls, FLOW_DIR, now, REVIEWS_ROOT)`; `last_tick_from_state` reads `REVIEWS_ROOT/state.json`; `recent_step_failures()` merges every target's, each entry gains `repo`. pr-watch runner runs in the first enabled repo's checkout, then `repos.sweep(REVIEWS_ROOT, folder)`.
  - `/api/flow/try` body `{repo?, number}`: repo optional only when exactly one enabled repo; `400 "Pick a repo"` otherwise. Keep uses the try's own repo cfg.
  - `/api/skills`: user skills plus `.claude/skills` of every target whose checkout exists.
  - `startup() -> None` (called from `__main__`): `ensure_flow`; seed — if the find step has no `repos` key and config `repo` is set, `set_find_entries([Entry(repo, config repo_checkout or "")])`; migrate — if `has_top_level_reviews` and a first entry exists, `repos.migrate(REVIEWS_ROOT, first.repo, now)`. Starting with no repo no longer exits.
  - Client config drops `repo`.
- [ ] **Step 1: Tests:**
  - `test_reviews_from_two_repos_with_the_same_number_are_both_listed_with_keys`.
  - `test_actions_route_to_their_own_repo` (approve on `acme/api/7` calls `gh api repos/acme/api/pulls/7/reviews`; edit writes `repos/acme/api/7.desk.json` only).
  - `test_unknown_repo_route_is_404`.
  - `test_removed_repo_reviews_still_list_as_not_watched`.
  - `test_runner_targets_skip_disabled_and_uncloned_repos`.
  - `test_startup_seeds_from_config_and_migrates_once`.
  - `test_try_needs_a_repo_when_several_are_listed`.
  - Update every existing server test to the new routes and `REVIEWS_ROOT`.
- [ ] **Step 2–4:** Run, implement, full suite passes.

### Task 5: Repo admin API and clones

**Files:**
- Modify: `server.py`; Test: `tests/test_server_repos.py`

**Interfaces:**
- Produces:
  - `class Clones` with `status(t: Target) -> dict` (`{"state": "ready"|"cloning"|"error"|"missing", "error": str}`) and `ensure(t: Target) -> None` (start a background clone if desk-managed and missing; never for an explicit checkout). `CLONES = Clones()`; `startup()` calls `ensure` for every enabled listed target.
  - `GET /api/repos` → `{"login": github_login(), "repos": [{"repo", "checkout", "managed": bool, "enabled", "watched", "status": {...}, "open": int|null}]}`; `open` = count of OPEN in `pr_states(t)` only when ready.
  - `POST /api/repos/add {repo, checkout}` → `normalise`; refuse duplicates (`"acme/web is already listed"`); `gh repo view <repo> --json nameWithOwner` (GitHub's error passed through as 400); store GitHub's `nameWithOwner`; `check_checkouts`; an explicit checkout must be an existing git dir (`"<path> isn't a git checkout"`); append; `ensure`; then run `repos.migrate` if top-level reviews exist (first repo added). Returns the `GET` payload.
  - `POST /api/repos/toggle {repo, enabled}`, `POST /api/repos/remove {repo}`, `POST /api/repos/retry {repo}` → same payload. Remove keeps folder and clone.
- [ ] **Step 1: Tests:** `test_add_normalises_checks_github_and_starts_a_clone` (fake `_run`, fake clone starter), `test_add_refuses_duplicates_and_shared_checkouts`, `test_add_passes_githubs_error_through`, `test_toggle_and_remove_keep_the_folder`, `test_clone_failure_shows_error_and_retry_restarts`.
- [ ] **Step 2–4:** Run, implement, full suite passes.

### Task 6: The page

**Files:**
- Modify: `index.html`

**Interfaces:**
- Consumes: review JSON `repo`, `key`, `watched`; `/api/pr/<owner>/<name>/<n>/...`; `/api/repos*`; `/api/logs/<owner>/<name>/<file>`; Try `{repo, number}`, try status `repo`; watcher `step_failures[].repo`.
- Produces (as in the mockup `docs/mockups/several-repos/`):
  - Every review is identified by `r.key`: `state.selected`, `state.status`, `state.diffs`, `state.reviewBody`, `state.reviewEvent`, `state.reviewOpen`, `state.expanded` keys, `diffKey`, composer `n`. Helper `prUrl(r, action)` builds the API path; `ghUrl(r)` builds `https://github.com/${r.repo}/pull/${r.number}`. Location hash `#owner/name/n` (old `#n` still selects the first review with that number).
  - Queue rows and the review header show a mono repo tag (short name in rows, `owner/name` in the header); `not watched` tag when `watched` is false.
  - Repo chips above the queue, `All repos · N` then one per repo with counts, hidden when the queue holds one repo; remembered in `localStorage["desk-repo"]`, falling back to All repos when gone.
  - Find PRs step: "Repos to watch" table (repo, checkout or "desk-managed clone", status: Cloning…, Ready · N open, error + Retry, on/off switch, Remove) and an Add row (`owner/name or GitHub link`, optional checkout path, Add repo button; inline error). "You're <login> on GitHub" beside the skip-own switch. Source buttons order: Every open PR (default), Review requested, Label, Slack.
  - Try: repo `<select>` beside the PR number when more than one enabled repo; defaults to the selected review's repo.
  - Flow problem `Add a repo to watch` scrolls to / focuses the Add row.
- [ ] **Step 1:** Implement. **Step 2:** Restart the desk against a temp copy (see Task 7) and check in the browser: two repos with a shared PR number, chip filtering, adding a bad repo shows GitHub's error, Try picker, Ghostty button, no console errors.

### Task 7: Rollout and docs (controller)

- [ ] README: Setup no longer needs `repo`; "Repos to watch"; folder layout `repos/<owner>/<name>/`; `repo`/`repo_checkout` config keys seed the list once and are then ignored; `pr-watch` deprecated, first repo only. `desk.config.example.json`: drop `repo`/`repo_checkout`.
- [ ] Owner's local flow (not committed): find step `source: all`; instructions no longer name the repo or Slack channel; notify text (if any) no longer hard-codes the repo.
- [ ] Restart the desk; confirm migration log, backup folder, queue shows every old review under the work repo, and a manual tick runs.
