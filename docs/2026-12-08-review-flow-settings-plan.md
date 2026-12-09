# Review Flow Settings Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** Let anyone shape the desk's review flow (steps, order, instructions, attached Claude skills) from a Flow tab, with the desk running the steps itself.

**Architecture:** Three new stdlib modules sit beside `server.py`:
- `flow.py` reads and writes the `flow/*.md` step files.
- `report.py` is the report→desk-JSON converter, moved in from the owner's existing watcher skill.
- `runner.py` runs a tick: it finds PRs and runs each step as its own `claude -p`, working in `running/`. It publishes once at the end, then notifies.

`server.py` gets the Flow API routes, and the Watcher calls the runner when `runner` is `"flow"`. `index.html` gets the third tab.

**Tech Stack:**
- Python 3.9 stdlib only (no YAML, no pytest).
- `unittest`.
- Vanilla JS/CSS in `index.html`.
- `gh` CLI and the `claude` CLI.

**Spec:** `docs/2026-12-08-review-flow-settings-design.md` (read it first; this plan argues from it)

## Global Constraints

- Python 3.9 stdlib only. Use `from __future__ import annotations` where `X | None` hints appear outside function bodies, matching `server.py`.
- Run tests with `PY=/Library/Developer/CommandLineTools/Library/Frameworks/Python3.framework/Versions/3.9/bin/python3; cd ~/.claude/pr-desk && $PY -m unittest discover -s tests -t . -v`
- Tests never call real `gh` or `claude`. Inject a fake runner for both, and use temp dirs for every path.
- This is a **public repo**. Committed files must not name the owner's company, teammates, Slack IDs, or ticket prefixes:
  - That covers the starter flow, README, tests and docs.
  - Scrub `docs/2026-12-08-review-flow-settings-design.md` of company specifics before its first commit. This includes the team's Slack channel, its ticket prefix, the company name, and the owner's skill names, which become "your existing skills".
  - `flow/` is gitignored and may hold anything.
- **Commits:** only with the user's OK for this work. Never add a `Co-Authored-By` trailer. Never push without asking.
- Never write `<n>.desk.json` from the runner except the documented rename to `<n>.desk.prev.json`.
- No checkboxes anywhere in the UI. Use the existing switch and button styles.
- Writes go through the existing token-checked `do_POST`. New GET routes are read-only.
- Step names are fixed for built-ins: `Find PRs`, `Review`, `Double-check`, `Notify`.
- Defaults:
  - `source: review-requested`, `skip_own_and_bots: true`;
  - `hours: {"days": [1,2,3,4,5], "start": 9, "end": 17}`, meaning ISO weekday and `start <= hour <= end`;
  - `look_back_days: 2`;
  - `notify: {"mac": true, "slack_dm": false, "slack_user": ""}`;
  - at most 3 PRs per tick;
  - 2-strike `failures`;
  - per-step timeout `WATCH_TIMEOUT_SECONDS` (1800).

## Review Focus

1. **An instructions body containing `---`, `key: value` lines, or a string value like `"true"`** must round-trip through save and load unchanged. Pinned in Task 1.
2. **A hand-edited step file that doesn't parse while a tick is due.** The tick is refused with nothing half-run, the watch bar says which file, and the Flow tab shows the error card. Pinned in Tasks 1 and 4.
3. **A Try and the watcher reaching the same PR at once.** The second is refused, with "#n is already running", and never interleaves writes to `running/`. Pinned in Task 5.
4. **`claude` timing out or exiting non-zero midway.** The report rolls back to the last version that parsed. A Review failure counts as a strike; a later step's failure doesn't, and the last good report is still published. Pinned in Task 4.
5. **A process crash midway through reorder.** No step file is lost or duplicated: a two-phase rename through `.tmp-` names, cleaned up on next load. Pinned in Task 1.

---

## File map

| File | Responsibility |
|---|---|
| `flow.py` (create) | Step dataclass, front-matter parse/serialize, load/save/add/delete/reorder/reset, order rules, seeding from `flow.starter/`, skill discovery |
| `report.py` (create) | `report_to_doc`, `parse_check`, ticket and Linear handling, custom-step sections |
| `runner.py` (create) | Contracts text, prompt building, Find (gh sources, Slack via claude, filter call), per-PR step run with rollback, publish, Try/Keep/Discard, notify and alerts, in-flight locking |
| `server.py` (modify) | Flow and Try routes, the Watcher delegating to the runner, flow-driven working hours, `runner` config key, `source_label` and `step_failures` in the snapshot |
| `index.html` (modify) | Flow tab, editor, drag reorder, Try panel, custom sections on the Review tab, watch-bar failures and source label |
| `flow.starter/0{1..4}-*.md` (create) | Generic starter flow |
| `tests/test_flow.py`, `tests/test_report.py`, `tests/test_runner.py`, `tests/test_server_flow.py` (create) | unittest suites |
| `.gitignore`, `desk.config.example.json`, `README.md` (modify) | `flow/`, `running/`-free repo, the `runner` key, a "Shape your review flow" section |
| `docs/mockups/flow-settings.html` (create) | Copy of the picked mockup from `/private/tmp/claude-501/s/315840821382/scratchpad/pr-desk-mockups/.superpowers/brainstorm/4585-1796775430/content/flow-settings.html`, option A as the reference |

---

### Task 1: Step files (`flow.py`) and the starter flow

**Files:**
- Create: `flow.py`, `flow.starter/01-find.md`, `flow.starter/02-review.md`, `flow.starter/03-double-check.md`, `flow.starter/04-notify.md`, `tests/__init__.py`, `tests/test_flow.py`
- Modify: `.gitignore` (add `flow/`)

**Interfaces:**
- Produces:
  - `KINDS = ("find", "review", "double-check", "notify", "custom")`
  - `BUILTIN_NAMES = {"find": "Find PRs", "review": "Review", "double-check": "Double-check", "notify": "Notify"}`
  - `DEFAULTS: dict[str, dict]`, holding the per-kind default settings from Global Constraints
  - `@dataclass Step: file: str; kind: str; name: str; enabled: bool; skills: list[str]; settings: dict; instructions: str`
  - `@dataclass Flow: steps: list[Step]; errors: list[dict]  # {"file", "reason"}`
  - `parse_step(file: str, text: str) -> Step` raises `StepError(file, reason)`
  - `render_step(step: Step) -> str`
  - `load_flow(flow_dir: Path) -> Flow`, which also deletes leftover `.tmp-*` files and restores them first if their final name is missing
  - `order_problem(steps: list[Step]) -> str | None`
  - `runnable_problem(flow: Flow) -> str | None`, which returns the first error's "file: reason", else `order_problem`
  - `save_step(flow_dir: Path, file: str, data: dict) -> Step`
  - `add_custom_step(flow_dir: Path) -> Step`
  - `delete_step(flow_dir: Path, file: str) -> None`
  - `reorder(flow_dir: Path, files: list[str]) -> Flow`
  - `reset_to_starter(flow_dir: Path, starter_dir: Path) -> Path` (returns the backup dir)
  - `ensure_flow(flow_dir: Path, starter_dir: Path) -> None`
  - `list_skills(dirs: list[Path]) -> list[dict]  # {"name", "description", "path"}`
  - `slugify(name: str) -> str`

**File format:**
- The front matter sits between the first two `---` lines.
- Each line is `key: value`. A line starting with `#` is a comment.
- A value is `json.loads(value)` if that parses, else the raw stripped string.
- `render_step` writes `json.dumps` for anything non-string, and for any string that would `json.loads` to a non-string.
- `kind` is stored as `step:`. Every key that isn't `step`, `name`, `enabled` or `skills` goes into `settings`, merged over `DEFAULTS[kind]`.
- Everything after the closing `---` (one leading newline stripped) is `instructions`, verbatim.

- [ ] **Step 1: Write failing tests** in `tests/test_flow.py` (`unittest.TestCase`, each test using a `tempfile.TemporaryDirectory`):
  - `test_round_trip_keeps_tricky_instructions`: the instructions are `"line\n---\nenabled: false\n"` and the setting `label: "true"` is a string. Asserts `parse_step(f, render_step(s)) == s`.
  - `test_missing_settings_take_kind_defaults`: a find file with only `step: find` gets `settings["look_back_days"] == 2` and `settings["hours"] == {"days": [1,2,3,4,5], "start": 9, "end": 17}`.
  - `test_unknown_kind_is_an_error_card_not_a_crash`: `load_flow` on a dir with `05-x.md` containing `step: banana` returns `errors == [{"file": "05-x.md", "reason": "unknown step kind 'banana'"}]`, and the other steps still load.
  - `test_order_rules`: `order_problem` returns `None` for find, review, custom, double-check, notify. It returns `"Find PRs must be first"`, `"Review must come right after Find PRs"` and `"Notify must be last"` for the three violations, and `"Only one Review step is allowed"` for duplicates.
  - `test_find_and_review_cannot_be_turned_off`: `save_step(dir, "02-review.md", {"enabled": False})` leaves `enabled` True and returns the step unchanged.
  - `test_builtin_name_is_fixed_custom_name_is_editable`
  - `test_add_custom_step_lands_before_notify`: the new file is `04-new-step.md` and notify is renamed `05-notify.md`.
  - `test_delete_builtin_refused`: raises `StepError` with reason `"built-in steps can't be deleted"`.
  - `test_reorder_rejects_invalid_and_changes_nothing`: the file listing is identical before and after.
  - `test_reorder_crash_leaves_recoverable_tmp_files`: patch `os.replace` to raise after the first call. Then `load_flow` returns all 4 steps with no `.tmp-` files left.
  - `test_ensure_flow_seeds_only_when_missing`: an existing `flow/` with an edited review stays untouched.
  - `test_reset_backs_up_then_copies_starter`: the backup dir name matches `flow.bak-\d{8}-\d{6}`.
  - `test_list_skills_reads_description_first_line`

- [ ] **Step 2: Run them.** Expected: FAIL with `ModuleNotFoundError: No module named 'flow'`.

- [ ] **Step 3: Implement `flow.py`** with the interfaces above.
  - `reorder` writes every file to `.tmp-<final>` first, then `os.replace`s each into place. `load_flow` finishes or cleans up a half-done reorder.
  - Saves use write-to-temp then `os.replace`.

- [ ] **Step 4: Write the starter flow.** The text must be generic, with no company names.
  - `01-find.md`: `source: review-requested`, empty instructions.
  - `02-review.md`: `skills: []`. The instructions say:
    - critical means user-visible breakage or something on-call would be paged for, never style or naming;
    - at most 5 items;
    - each comment two sentences at most, in a plain, neutral voice;
    - if the PR title, branch or body names a ticket ID, note it on the `Ticket:` line.
  - `03-double-check.md`: a generic version of the skeptic prompt in the owner's existing watcher skill.
    - Refute each item with a file:line or ticket quote, or confirm it. When in doubt, confirm.
    - The desk contract covers the editing rules, so the instructions don't restate them.
  - `04-notify.md`: `notify: {"mac": true, "slack_dm": false, "slack_user": ""}`, empty instructions.

- [ ] **Step 5: Run the tests.** Expected: all PASS.

- [ ] **Step 6: Commit** (with the user's OK): `git add flow.py flow.starter tests/__init__.py tests/test_flow.py .gitignore && git commit -m "Flow: step files, order rules, starter flow"`

---

### Task 2: Converter moves into the desk (`report.py`)

**Files:**
- Create: `report.py`, `tests/test_report.py`, `tests/fixtures/report_basic.md`, `tests/fixtures/report_custom.md`
- Modify: `server.py` (import nothing yet; the converter is used by the runner)

**Interfaces:**
- Produces:
  - `class ReportError(ValueError)`
  - `report_to_doc(text: str, *, linear_file: Path | None, linear_workspace: str, extra_section_names: list[str], report_path: str) -> dict`
  - `parse_check(text: str, extra_section_names: list[str]) -> int` (returns the critical count; raises `ReportError`)
  - `item_titles(text: str) -> list[str]`
- The output dict is exactly today's keys (see the original `report_to_doc.py` in the owner's existing watcher skill) plus `"extra_sections": [{"title": str, "md": str}]`.
- Changes from the original:
  - The ticket ID pattern is `\b[A-Z][A-Z0-9]+-\d+\b`.
  - The Linear URL is built only when `linear_workspace` is non-empty: `https://linear.app/{workspace}/issue/{id}`.
  - `## <name>` sections whose name is in `extra_section_names` are cut out of the body before item parsing and returned in order.
  - `parse_check` raises when the header, Author line or URL is missing, or when the text has a `## Review` section whose non-empty body neither contains an item nor reads "None" (case-insensitive, optional trailing period) under `## Critical items`.

- [ ] **Step 1: Write failing tests.**
  - The fixtures are generic, built by hand in the item shape `**1. Title**` / detail / `- **File:** \`a.py\`, **line 3**` / `- **Comment:** "…"`.
  - `test_basic_report_matches_original_converter`: load the original module with `importlib.util.spec_from_file_location` from the owner's original `report_to_doc.py` (skip if absent). Compare every key it returns, except `linear` and `report_path`, with `report_to_doc` on the same fixture.
  - `test_custom_sections_are_lifted_out`: in `report_custom.md`, `## Tests run` sits before the dropped section. `extra_sections == [{"title": "Tests run", "md": "…"}]` and `critical_count` is unchanged.
  - `test_unknown_h2_is_left_in_overview_when_not_a_custom_step`
  - `test_generic_ticket_id_and_no_linear_url_without_workspace`: `Ticket: ABC-12` gives `linear == {"id": "ABC-12"}` with no `url`.
  - `test_parse_check_rejects_missing_header`
  - `test_parse_check_rejects_review_with_unparseable_items`
  - `test_parse_check_accepts_none`

- [ ] **Step 2: Run them.** Expected: FAIL, because `report` doesn't exist yet.

- [ ] **Step 3: Implement `report.py`** by porting the original functions and making the changes listed above.

- [ ] **Step 4: Run them.** Expected: PASS.

- [ ] **Step 5: Commit:** `"Converter moves into the desk; generic tickets, custom sections"`

---

### Task 3: Find PRs (`runner.py`, part 1)

**Files:**
- Create: `runner.py`, `tests/test_runner.py`

**Interfaces:**
- Consumes: `flow.Step`, `flow.DEFAULTS`.
- Produces:
  - `@dataclass RunnerConfig: repo: str; checkout: Path; reviews: Path; claude_bin: Path; linear_workspace: str; my_login: Callable[[], str]`
  - `@dataclass Calls: gh: Callable[[list[str]], str]; claude: Callable[[str, Path, int], str]; notify_mac: Callable[[str, str, str], None]`. Defaults wrap `subprocess.run`. `claude` runs `[claude_bin, "-p", prompt, "--permission-mode", "auto"]` in `cwd` with a timeout, and raises `StepFailed(reason)` on a non-zero exit or timeout.
  - `class StepFailed(Exception)`
  - `load_state(reviews: Path) -> dict` and `save_state(reviews: Path, state: dict) -> None`, against today's `state.json` schema plus `since` (ISO time) and `step_failures` (a list of `{"pr", "step", "reason", "at"}`, newest first, capped at 20)
  - `find_prs(cfg: RunnerConfig, calls: Calls, step: Step, state: dict, now: datetime) -> list[dict]  # [{"number","title","author","url","created_at"}]`
  - `source_label(step: Step) -> str`, giving `"review requests"`, `"<channel>"`, `"label <name>"`, or `"open PRs"`

**Behaviour** (the state rules are today's, from the existing watcher skill):
- **First run:** if `state` has no `since`, set it to `now - look_back_days`. gh sources keep only PRs with `createdAt >= since`. The Slack source reads from `last_ts`, or from `since` as a Slack ts when `last_ts` is missing.
- **gh calls:**
  - review-requested: `gh search prs --repo R --review-requested=@me --state=open --json number,title,author,isDraft,createdAt,url --limit 100`
  - label: `gh pr list --repo R --label L --state open --json number,title,author,isDraft,createdAt,url --limit 100`
  - all: the same `gh pr list` without `--label`
- **Slack:** a `claude` call with a desk-owned prompt. It reads channel `slack_channel` since `oldest`, collects `github.com/<repo>/pull/(\d+)` links, and replies only with ```json `{"prs": [{"number", "ts"}], "newest_ts": "..."}`. The step's instructions go under "Also follow:". Each PR is then looked up with `gh pr view` for the same fields. A failed call raises `StepFailed("can't read <channel>")`.
- **Filtering:**
  - Drop anything already in `reviewed`, anything with `failures >= 2`, and anything not OPEN.
  - If `skip_own_and_bots` is set, also drop PRs whose author login equals `my_login()`, starts with `dependabot`, ends with `[bot]`, or has `is_bot` set.
  - Drafts are added to `drafts` and skipped. A draft that has since been marked ready is reviewed.
- **Filter call:** if `step.instructions.strip()` is non-empty, one `claude` call gets the candidate list as JSON plus the instructions, and must reply ```json `{"keep": [numbers]}`. If it fails or the reply doesn't parse, keep every candidate and log the failure.
- **Ordering:** oldest first, at most 3. For Slack, `last_ts` advances only to the newest ts not newer than the oldest PR still waiting (today's watcher rule).

- [ ] **Step 1: Write failing tests** with a fake `gh` that returns canned JSON keyed on argv, and a fake `claude`:
  - `test_first_run_sets_since_and_skips_older_prs`
  - `test_skips_reviewed_failed_own_and_bots`
  - `test_drafts_park_then_return_when_ready`
  - `test_caps_at_three_oldest_first`
  - `test_filter_instructions_call_claude_and_keep_only_listed`
  - `test_filter_call_failure_keeps_all`
  - `test_slack_failure_raises_and_keeps_last_ts`
  - `test_slack_last_ts_stops_before_waiting_pr`
  - `test_source_label`

- [ ] **Step 2: Run them.** Expected: FAIL, because `runner` doesn't exist yet.

- [ ] **Step 3: Implement** the Produces list above.

- [ ] **Step 4: Run them.** Expected: PASS.

- [ ] **Step 5: Commit:** `"Runner: find PRs from gh or Slack with first-run look-back"`

---

### Task 4: Running steps on a PR, publishing, alerts (`runner.py`, part 2)

**Files:**
- Modify: `runner.py`, `tests/test_runner.py`

**Interfaces:**
- Consumes: `flow.Flow`, `flow.runnable_problem`, `report.parse_check`, `report.report_to_doc`, `report.item_titles`, and Task 3's `RunnerConfig`, `Calls`, `StepFailed`, `load_state`/`save_state`, `find_prs`.
- Produces:
  - `REVIEW_CONTRACT`, `DOUBLE_CHECK_CONTRACT`, `CUSTOM_CONTRACT: str` (`.format`-able with `report_path`, `number`, `name`)
  - `contracts() -> dict[str, str]`, for the 🔒 box
  - `build_prompt(step: Step, pr: dict, report_path: Path, head: str) -> str`
  - `run_pr(cfg, calls, flow: Flow, pr: dict, out_path: Path, progress: Callable[[str, str], None]) -> dict  # {"ok": bool, "count": int, "failed_step": str|None, "reason": str}`
  - `publish(cfg, flow: Flow, number: int, src: Path) -> dict`, which writes `<n>.md` and `desk/<n>.json` and returns `{"posted_comments": int}` from the renamed desk state
  - `posted_count(reviews: Path, number: int) -> int`, counting `items[*].posted_url` plus `line_comments[*]` with `status == "posted"` in `<n>.desk.json`
  - `notify_pr(cfg, calls, step: Step, number: int) -> None`
  - `alert(cfg, calls, notify_step: Step, text: str) -> None`
  - `tick(cfg, calls, flow_dir: Path, now: datetime) -> str`, which returns the watch-bar line `"flow: reviewed #a, #b; waiting: #c"`, `"flow: nothing new"`, or `"flow: not run (<problem>)"`

**Prompt layout** (`build_prompt`):
1. **The desk preamble.** It gives the PR number, URL, title, author and head SHA. It tells Claude to read code with `git show refs/desk/pr/<n>:<path>` and `git diff <merge-base>...refs/desk/pr/<n>` and never to check anything out. It also says: "Never post to GitHub. Never message anyone." Notify's prompt leaves that last sentence out.
2. `Invoke the \`<skill>\` skill and follow it.` for each attached skill, then the review target: `https://github.com/<repo>/pull/<n>`.
3. `## Your instructions` followed by the step's instructions.
4. The contract.

`REVIEW_CONTRACT` is the exact file layout from the existing watcher skill, with these changes:
- the ticket is free text;
- the file is written to `report_path`;
- the reply is the line `<n> | <count> | <titles>`;
- with the TL;DR guidance paragraph.

`DOUBLE_CHECK_CONTRACT` holds the "edit in place, move only refuted items, renumber, don't add or reword" rules. `CUSTOM_CONTRACT` holds the "append `## <name>` before `## Candidates checked and dropped`, don't change items" rules.

**`run_pr` behaviour:**
- Before the first step: `git fetch -q origin +refs/pull/<n>/head:refs/desk/pr/<n>` (via `calls.gh`-style injected `git`; add `git: Callable[[list[str]], str]` to `Calls`).
- **Each enabled step after Find and before Notify, in order:**
  - Before a step other than Review, snapshot `out_path`'s text.
  - Call `claude(build_prompt(...), cfg.checkout, WATCH_TIMEOUT_SECONDS)`.
  - Then call `parse_check(out_path.read_text(), custom names)`.
- **When a step fails:**
  - If Review fails (raises `StepFailed`, writes no file, or `parse_check` raises), return `ok=False` with that step name.
  - If a later step fails, restore the snapshot, record the failure, and carry on with the next step.
- **Progress:** `progress(step_name, "running"|"done"|"failed")` fires around each step.

**`tick` behaviour:**
1. `ensure`, then `load_flow`. If `runnable_problem` returns something, return `"flow: not run (...)"` without touching state.
2. Run `find_prs`. A `StepFailed` from Find triggers `alert(... "can't read <channel>, watcher is stalled")`, limited by the existing `slack_error_notified_at` rate limit of 1 per hour.
3. For each PR, run `run_pr` into `reviews/running/<n>.md`.
   - **On success:** `publish`; set `reviewed[n]`; prepend the `index.md` line (today's watcher format); `notify_pr` if Notify is enabled.
   - **On a Review failure:** increment `failures[n]`. On the second failure, `alert("couldn't review #n twice, skipping it")`.
   - **Every step failure** goes in `state["step_failures"]`.
4. Write `last_tick_at` at the start, as today's heartbeat does.

**`publish`:**
- Move `src` to `<n>.md` with `os.replace`.
- If `<n>.desk.json` exists, `os.replace` it to `<n>.desk.prev.json`, overwriting any older prev.
- Write `desk/<n>.json` via `report_to_doc`, with `linear_file=<n>.linear.json` if it exists.

**`notify_pr`:**
- If `mac` is set: `notify_mac(title=f"PR #{n}: {count} critical", subtitle=f"{title} ({author})", body=titles joined by "; " or "nothing critical, looks approvable")`, with double quotes stripped.
- If `slack_dm` and `slack_user` are set: one `claude` call. The prompt covers the Notify preamble, "send a Slack DM to <slack_user>", the report path, the step's instructions, and a default layout taken from pr-watch step 6 when the instructions are empty.

**`alert`:** uses the same channels as `notify_pr`, with the text as the body. With both off, it only appears in `step_failures`.

- [ ] **Step 1: Write failing tests.** Use a fake `claude` that writes fixture reports to `out_path`, keyed on the step's contract present in the prompt.
  - `test_prompt_order_preamble_skills_instructions_contract`
  - `test_notify_prompt_omits_never_message_line`
  - `test_happy_path_publishes_once_at_end`: `desk/<n>.json` doesn't exist after Review runs; the test checks inside the fake's double-check call. It does exist after `tick`.
  - `test_review_failure_counts_strike_and_publishes_nothing`
  - `test_second_review_failure_alerts`
  - `test_double_check_timeout_restores_last_good_report_and_still_publishes`: `critical_count` equals the Review's count.
  - `test_custom_step_breaking_format_is_rolled_back`
  - `test_republish_renames_desk_state_to_prev`
  - `test_posted_count_counts_items_and_line_comments`
  - `test_tick_refuses_unrunnable_flow_without_touching_state`
  - `test_slack_stalled_alert_rate_limited_to_hourly`
  - `test_notify_mac_body_strips_quotes`

- [ ] **Step 2: Run them.** Expected: FAIL.

- [ ] **Step 3: Implement.**

- [ ] **Step 4: Run them.** Expected: PASS. Also run the full suite.

- [ ] **Step 5: Commit:** `"Runner: per-step claude calls, rollback, publish once, alerts"`

---

### Task 5: Try on a PR (`runner.py`, part 3)

**Files:**
- Modify: `runner.py`, `tests/test_runner.py`

**Interfaces:**
- Produces:
  - `class InFlight` with `claim(n: int, who: str) -> bool` and `release(n: int) -> None`, thread-safe. It is a module singleton, `IN_FLIGHT`, that `tick` also claims around `run_pr`, skipping a busy PR until the next tick.
  - `class Trial`, with these methods:
    - `start(cfg, calls, flow_dir: Path, number: int) -> dict`
    - `status() -> dict`
    - `keep(cfg, flow_dir: Path) -> dict`
    - `discard() -> None`
  - `TRIAL` singleton
- `status()` returns:
  `{"number", "state": "idle"|"running"|"done"|"failed", "steps": [{"name","state","seconds"}], "doc": desk-JSON dict or None, "reason", "posted_comments"}`

**Behaviour:**
- **`start`:**
  - Refuses while a Trial is running: `DeskError`-style `ValueError("a try is already running")`.
  - Refuses if `IN_FLIGHT.claim(n, "try")` fails: `ValueError(f"#{n} is already running")`.
  - Refuses an unrunnable flow with the problem text.
  - Otherwise it builds the PR dict with `gh pr view`, then runs `run_pr` in a thread into `reviews/try/<n>.md`. It skips Notify and records nothing in `state.json`.
- **On done:** `doc = report_to_doc(...)`, kept only in memory; `posted_comments = posted_count(...)`.
- **`keep`:** `publish(cfg, flow, n, reviews/try/<n>.md)`, then reset to idle.
- **`discard`:** deletes the try file and resets to idle.

- [ ] **Step 1: Write failing tests:**
  - `test_try_writes_only_to_try_dir`
  - `test_try_skips_notify_and_state`
  - `test_try_refused_while_watcher_holds_pr`
  - `test_watcher_skips_pr_held_by_try`
  - `test_keep_publishes_and_renames_desk_state`
  - `test_discard_leaves_real_report_untouched`

- [ ] **Step 2: Run them.** Expected: FAIL.

- [ ] **Step 3: Implement.**

- [ ] **Step 4: Run them.** Expected: PASS.

- [ ] **Step 5: Commit:** `"Try on a PR: isolated run with keep and discard"`

---

### Task 6: Server wiring

**Files:**
- Modify: `server.py` (config block ~L18–47, `Watcher` L648–757, `Handler` L760–865, `__main__`), `desk.config.example.json`
- Create: `tests/test_server_flow.py`

**Interfaces:**
- Consumes: everything that Tasks 1–5 produce.
- Produces these HTTP routes. All return JSON; GETs are read-only, POSTs go through the existing token check.
  - `GET /api/flow` → `{"steps": [Step as dict], "errors": [...], "problem": str|None, "contracts": contracts(), "edited_at": iso of the newest file mtime}`
  - `GET /api/skills` → `list_skills([~/.claude/skills, REPO_CHECKOUT/.claude/skills])`
  - `POST /api/flow/steps/<file>` with body `{name?, enabled?, skills?, settings?, instructions?}` → the saved Step
  - `POST /api/flow/add` → the new Step
  - `POST /api/flow/delete` with body `{file}`
  - `POST /api/flow/order` with body `{files: [...]}` → the Flow. An invalid order returns 400 with the `order_problem` text.
  - `POST /api/flow/reset` → `{"backup": path}`
  - `POST /api/flow/open`, which runs `open <flow_dir>`
  - `GET /api/flow/try` → `TRIAL.status()`
  - `POST /api/flow/try` with body `{number}`
  - `POST /api/flow/try/keep`
  - `POST /api/flow/try/discard`
- Constants and config:
  - `FLOW_DIR = APP_DIR / "flow"`, `STARTER_DIR = APP_DIR / "flow.starter"`.
  - `RUNNER = CONFIG.get("runner", "flow")`, which must be `"flow"` or `"pr-watch"`; `__main__` exits with a message otherwise.
  - `CLAUDE_BIN` now reads `CONFIG.get("claude_bin", "~/.local/bin/claude")`, expanded with `expanduser`. This lets a test or browser check point it at a fake.
  - `__main__` calls `flow.ensure_flow(FLOW_DIR, STARTER_DIR)`.
- Watcher changes:
  - `in_working_hours` reads `hours` from the flow's find step when `RUNNER == "flow"`, falling back to the defaults if the flow isn't runnable. With `"pr-watch"` it keeps today's `WORKDAYS` and `WORK_HOURS` behaviour.
  - `_tick` calls `runner.tick(...)` when `RUNNER == "flow"`. Its return line becomes `last_result`, and `last_exit` is 0 unless the line starts with `"flow: not run"`.
  - `snapshot()` adds `"source_label"` (from `source_label`, or `WATCH_CHANNEL` under the `"pr-watch"` runner), `"hours_label"` (e.g. `"Mon–Fri, 9–17"`), and `"step_failures"` (the newest 3 from `state.json`).
- Route constraints:
  - Step file names in URLs must match `^\d\d-[a-z0-9-]+\.md$`, else 400.
  - The body cap rises to 64,000 for `/api/flow/steps/*`. The `MAX_COMMENT_CHARS` check applies only to the existing PR routes.

- [ ] **Step 1: Write failing tests** with `ThreadingHTTPServer` on port 0 in a thread, with `server.FLOW_DIR` and friends pointed at a temp dir and `runner.TRIAL` and `Calls` faked:
  - `test_get_flow_returns_steps_and_contracts`
  - `test_post_without_token_forbidden`
  - `test_bad_step_filename_rejected`: `../x.md` → 400.
  - `test_invalid_order_400_with_reason`
  - `test_long_instructions_accepted_up_to_64k`
  - `test_snapshot_has_source_and_hours_labels`
  - `test_runner_key_pr_watch_keeps_old_tick`: `_tick` builds the `WATCH_PROMPT` argv.

- [ ] **Step 2: Run them.** Expected: FAIL.

- [ ] **Step 3: Implement.** Add `"runner": "flow"` to `desk.config.example.json`.

- [ ] **Step 4: Run the full suite.** Expected: PASS.

- [ ] **Step 5: Smoke test** against the live desk:
  - Set `"runner": "pr-watch"` in the owner's `desk.config.json`, then restart the desk's launchd job with `launchctl kickstart -k`.
  - `curl -s -H "Host: 127.0.0.1:47821" http://127.0.0.1:47821/api/flow | head -c 400` shows the 4 starter steps.
  - `/api/watcher` still shows the old watcher-skill behaviour.

- [ ] **Step 6: Commit:** `"Server: flow and try routes; watcher runs the flow"`

---

### Task 7: Flow tab: list and editor

**Files:**
- Modify: `index.html`. This touches the modebar markup at L326–331, `setMode`/`applyMode` at ~L927–960, the keydown handler at ~L1198–1213, the click handler, and adds new CSS near the modebar styles.

**Interfaces:**
- Consumes: `GET /api/flow`, `GET /api/skills`, `POST /api/flow/steps/<file>`, `/add`, `/delete`, `/order`, `/reset`, `/open`.
- Produces:
  - `state.mode` can now be `"flow"`.
  - `body.mode-flow`
  - The functions `loadFlow()`, `renderFlow()`, `saveStep(file, patch)` (debounced 800 ms per file, with ⌘S flushing), `stepSummary(step)` and `renderStepEditor(step)`.

**Layout and behaviour:** match option A of `docs/mockups/flow-settings.html`, with the spec's "What the user sees" section as the source of truth.
- **The Flow tab:**
  - A third `data-mode="flow"` button with a gear SVG and the count `"N steps"`.
  - The thumb is now `width: calc(100%/3)` and moves with `translateX(0|100%|200%)`.
  - `f` opens Flow. `c` toggles between review and changes only, and from Flow it goes to review.
  - In Flow mode the queue and detail are hidden and `#flow` is shown. The mode is persisted the way it is today.
- **The step list:**
  - Cards show a grip, number, name, `stepSummary`, and a switch. The switch is a `<button role="switch" aria-checked>` styled like the mockup.
  - Error cards show the file name and reason in crit colours.
  - "+ Add a step" sits below the list.
  - When `problem` is set, a crit line under the header reads "Runs are paused: <problem>".
- **The editor:**
  - The name is an input for custom steps and a heading for built-ins.
  - It shows a file pill and a switch, disabled for find and review with the title "Always on". Custom steps get a Delete button that uses `arm()`.
  - Find shows a segmented source control plus channel or label inputs when relevant, the "Skip my own PRs and bots" switch, day toggle buttons Mon–Sun, start and end hour `<select>`s, and a "Look back" number input in days.
  - Notify shows Mac and Slack DM switches, plus a Slack user input when Slack DM is on.
  - Skills appear as chips with ✕. "+ add" opens a popover list from `/api/skills` that filters as you type.
  - The instructions are a monospace auto-growing `<textarea>`.
  - On Review, the gold 🔒 box shows "See exactly what's added", a `<details>` with `contracts.review` in a `<pre>`.
  - The footer shows a save state: "Saved" or "Saving…", or the error text.
- **Drag to reorder:** native HTML5 DnD on cards. Find, Review and Notify aren't draggable. A drop POSTs `/api/flow/order`. A 400 snaps back and shows its reason under the list for 4 s.
- **Header:** the "saved to flow/ · edited <relative time>" pill, Open folder, Reset to starter (`arm()`), and "▶ Try on #<selected PR>", which is disabled when no PR is selected or `problem` is set.
- **Refresh:** re-run `loadFlow()` when entering Flow mode and on `window` focus.

- [ ] **Step 1:** Copy the mockup to `docs/mockups/flow-settings.html`.

- [ ] **Step 2: Implement** the above.

- [ ] **Step 3: Verify in the browser** at http://127.0.0.1:47821 (with Claude in Chrome):
  - The tab and thumb sit at the same position in all 3 modes.
  - Editing the instructions and reloading keeps the text, and `flow/02-review.md` holds it.
  - The Find and Review switches are disabled.
  - Add a step: it lands above Notify. Delete it: armed confirm, then it's gone.
  - Dragging Double-check above Review snaps back with "Review must come right after Find PRs".
  - Corrupting `flow/03-double-check.md` by hand, then refocusing the window, shows the error card and the paused line.
  - `document.querySelectorAll('input[type=checkbox]').length === 0`
  - Restore `flow/` afterwards.

- [ ] **Step 4: Commit:** `"Flow tab: step list and editor"`

---

### Task 8: Flow tab Try panel, and Review and watch-bar additions

**Files:**
- Modify: `index.html` (the Flow tab; `renderDetail` ~L553–580; `renderWatcher` ~L1387–1410)

**Interfaces:**
- Consumes: `GET/POST /api/flow/try`, `/try/keep`, `/try/discard`; snapshot `source_label`, `hours_label`, `step_failures`; desk JSON `extra_sections`.
- Produces: `renderTry(status)`, which polls `/api/flow/try` every 2 s while it's running.

**Behaviour:**
- **The Try button:** POSTs `{number}`. While it runs, each step card shows its state (running pulse, ✓ done with seconds, ✕ failed).
- **When it's done:** a panel under the editor renders `doc` with the same item markup the Review tab uses (reuse that function; extract it from `renderDetail` if it's inline), plus TL;DR and dropped.
  - "Keep this review" uses `arm()`. Its confirm text includes "N comments from the old review are already on GitHub" when `posted_comments > 0`.
  - Keep reloads the reviews.
  - "Discard" clears the panel.
- **When it fails:** the panel shows the failed step and its reason.
- **Review tab:** each of `r.extra_sections` renders as a `card` with an eyebrow of its title, placed after the TL;DR block.
- **Watch bar:**
  - `CONFIG.watch_channel` is replaced by `w.source_label`.
  - "Mon–Fri, 9–6" is replaced by `w.hours_label`.
  - The newest `step_failures` entry less than 24 h old adds a crit line: "<Step> failed on #<pr>: <reason>". The `#<pr>` link selects that PR.

- [ ] **Step 1: Implement.**

- [ ] **Step 2: Verify in the browser.**
  - With a fake `claude` (temporarily set `CLAUDE_BIN` via config key `claude_bin`, added in Task 6, pointing at a script in the scratchpad that writes `tests/fixtures/report_custom.md` to the requested path and replies with the count line), run Try on a reviewed PR.
  - Step states progress, the panel renders, and Keep's confirm text and Discard work.
  - A published report with a custom section shows its card on the Review tab.
  - The watch bar shows the source and hours labels.
  - Restore the config afterwards.

- [ ] **Step 3: Commit:** `"Try panel, custom sections on Review, watch-bar labels and failures"`

---

### Task 9: Owner migration, README, cutover check

**Files:**
- Create, local and gitignored, never committed: `flow/01-find.md`, `flow/02-review.md`, `flow/03-double-check.md`, `flow/04-notify.md`, generated from the owner's skills as listed in the spec's "Migration for the owner"
- Modify: `README.md`, `docs/2026-12-08-review-flow-settings-design.md` (scrub per Global Constraints)

**What the owner's local flow contains:**
- **`01-find.md`:**
  - Settings: `source: slack`, `slack_channel` from today's skill, `skip_own_and_bots: true`, today's hours.
  - Instructions: the owner-login and bot exclusions, and the repo link rule.
- **`02-review.md`:**
  - Settings: `skills` holds the owner's existing review skill.
  - Instructions: the watcher skill's TL;DR guidance, plus the step-6 Linear lookup that writes `~/.claude/pr-reviews/<n>.linear.json` as `{"id","title","url","project"}`.
- **`03-double-check.md`:** the watcher skill's skeptic prompt, minus the editing rules the contract now supplies.
- **`04-notify.md`:**
  - Settings: `notify: {"mac": true, "slack_dm": true, "slack_user": "<owner's Slack user ID from the skill>"}`.
  - Instructions: the watcher skill's DM layout.
- `linear_workspace` in `desk.config.json` is already set; confirm it.

- [ ] **Step 1:** Write the owner's `flow/` files. Check `git status` shows no `flow/` entries.

- [ ] **Step 2: Cutover check.**
  - With `runner` still `"pr-watch"`, run Try on two PRs that already have reports in `~/.claude/pr-reviews/`.
  - Compare item titles and counts against the existing `<n>.md`. Discard both.
  - Report the comparison to the owner. **Stop here.** The owner decides whether to flip `runner` to `"flow"`.

- [ ] **Step 3: Write the README.**
  - Add a "Shape your review flow" section covering:
    - the Flow tab;
    - the `flow/` files and their format;
    - attaching skills;
    - what the 🔒 contract is;
    - Try on a PR;
    - first-run look-back;
    - the `runner` key.
  - Update the setup steps so the starter flow is mentioned.

- [ ] **Step 4: Scrub and scan.**
  - Scrub the design doc.
  - Run `git diff --cached` for every commit in this branch.
  - Scan the whole repo with `git grep -niE` for the company name, its GitHub org, the team's Slack channel, the ticket prefix and Slack ID prefixes, excluding `flow/`. Expected: no matches.

- [ ] **Step 5: Commit:** `"README: shape your review flow"`. Ask the owner before any push.

- [ ] **Step 6, after the owner flips `runner` (follow-up, not in this plan's scope):** delete the `"pr-watch"` runner path and the tick half of the watcher skill. Confirm no `/loop` of the watcher skill is running.
