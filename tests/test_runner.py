import json
import re
import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path

import flow
import repos
import runner
from runner import Calls, RunnerConfig, StepFailed
from tests.test_flow import make_step as make_bare_step

NOW = datetime(2026, 12, 8, 12, 0, tzinfo=timezone.utc)
REPO = "acme/app"


def iso(dt):
    return dt.strftime("%Y-%m-%dT%H:%M:%SZ")


def pr(number, hours_ago=1, login="alice", draft=False, is_bot=False, state="OPEN"):
    return {
        "number": number,
        "title": f"PR {number}",
        "author": {"login": login, "is_bot": is_bot},
        "isDraft": draft,
        "state": state,
        "createdAt": iso(NOW - timedelta(hours=hours_ago)),
        "url": f"https://github.com/{REPO}/pull/{number}",
    }


class Fakes:
    def __init__(self, listed=(), views=None, claude_replies=None):
        self.listed = list(listed)
        self.views = views or {}
        self.claude_replies = list(claude_replies or [])
        self.gh_calls = []
        self.claude_calls = []

    def gh(self, argv):
        self.gh_calls.append(argv)
        if argv[:2] in (["search", "prs"], ["pr", "list"]):
            return json.dumps(self.listed)
        if argv[:2] == ["pr", "view"]:
            n = int(argv[2])
            if n not in self.views:
                raise StepFailed(f"no pr {n}")
            return json.dumps(self.views[n])
        raise AssertionError(argv)

    def claude(self, prompt, cwd, timeout):
        self.claude_calls.append(prompt)
        reply = self.claude_replies.pop(0)
        if isinstance(reply, Exception):
            raise reply
        return reply

    def calls(self):
        return Calls(gh=self.gh, git=lambda a: "", claude=self.claude, notify_mac=lambda *a: None)


def make_step(kind, **over):
    step = make_bare_step(kind, **over)
    if kind == "find" and not step.settings.get("repos"):
        step.settings["repos"] = [{"repo": REPO, "checkout": "", "enabled": True}]
    return step


def cfg(tmp):
    return RunnerConfig(
        repo=REPO,
        checkout=Path(tmp),
        reviews=Path(tmp),
        claude_bin=Path("claude"),
        linear_workspace="",
        my_login=lambda: "me",
    )


def find_step(**settings):
    s = dict(flow.DEFAULTS["find"], source="review-requested")
    s.update(settings)
    return make_step("find", settings=s)


def fresh_state():
    return {"reviewed": {}, "drafts": [], "failures": {}, "step_failures": []}


def slack_reply(prs, newest, repo=REPO):
    hits = [{"repo": repo, "number": n, "ts": ts} for n, ts in prs]
    return "```json\n" + json.dumps({"prs": hits, "newest_ts": newest}) + "\n```"


def K(n, repo=REPO):
    return runner.pr_key(repo, n)


def ts_of(dt):
    return f"{dt.timestamp():.6f}"


class FindPrsGh(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)

    def find(self, fakes, step=None, state=None):
        state = fresh_state() if state is None else state
        got = runner.find_prs(cfg(self.tmp.name), fakes.calls(), step or find_step(), state, NOW)
        return got, state

    def test_first_run_sets_since_without_filtering_github_prs(self):
        fakes = Fakes(listed=[pr(1, hours_ago=100), pr(2, hours_ago=5)])
        got, state = self.find(fakes)
        self.assertEqual([p["number"] for p in got], [1, 2])
        self.assertEqual(datetime.fromisoformat(state["since"]), NOW - timedelta(days=2))
        self.assertEqual(got[0]["author"], "alice")
        self.assertEqual(set(got[0]), {"number", "title", "author", "url", "created_at"})

    def test_existing_since_is_kept(self):
        fakes = Fakes(listed=[pr(1, hours_ago=100)])
        state = fresh_state()
        state["since"] = iso(NOW - timedelta(days=10))
        got, state = self.find(fakes, state=state)
        self.assertEqual([p["number"] for p in got], [1])
        self.assertEqual(state["since"], iso(NOW - timedelta(days=10)))

    def test_skips_reviewed_failed_own_and_bots(self):
        listed = [
            pr(1), pr(2), pr(3), pr(4, login="me"), pr(5, login="dependabot"),
            pr(6, login="renovate[bot]"), pr(7, login="app/dependabot"), pr(8, login="x", is_bot=True), pr(9),
        ]
        state = fresh_state()
        state["reviewed"] = {"1": "t"}
        state["failures"] = {"2": 2, "3": 1}
        got, _ = self.find(Fakes(listed=listed), state=state)
        self.assertEqual(sorted(p["number"] for p in got), [3, 9])

    def test_own_and_bots_kept_when_skip_off(self):
        listed = [pr(4, login="me"), pr(5, login="dependabot")]
        got, _ = self.find(Fakes(listed=listed), step=find_step(skip_own_and_bots=False))
        self.assertEqual(sorted(p["number"] for p in got), [4, 5])

    def test_drafts_park_then_return_when_ready(self):
        state = fresh_state()
        got, state = self.find(Fakes(listed=[pr(1, draft=True)]), state=state)
        self.assertEqual(got, [])
        self.assertEqual(state["drafts"], [1])
        got, state = self.find(Fakes(listed=[pr(1, draft=False)]), state=state)
        self.assertEqual([p["number"] for p in got], [1])
        self.assertEqual(state["drafts"], [])

    def test_caps_at_three_oldest_first(self):
        listed = [pr(1, hours_ago=1), pr(2, hours_ago=9), pr(3, hours_ago=5), pr(4, hours_ago=7), pr(5, hours_ago=3)]
        got, _ = self.find(Fakes(listed=listed))
        self.assertEqual([p["number"] for p in got], [2, 4, 3])

    def test_filter_instructions_call_claude_and_keep_only_listed(self):
        reply = '```json\n{"keep": [3]}\n```'
        fakes = Fakes(listed=[pr(2), pr(3)], claude_replies=[reply])
        got, _ = self.find(fakes, step=make_step("find", settings=dict(flow.DEFAULTS["find"]), instructions="only backend"))
        self.assertEqual([p["number"] for p in got], [3])
        self.assertIn("only backend", fakes.claude_calls[0])

    def test_no_instructions_means_no_claude_call(self):
        fakes = Fakes(listed=[pr(2)])
        self.find(fakes)
        self.assertEqual(fakes.claude_calls, [])

    def test_filter_call_failure_keeps_all(self):
        for reply in (StepFailed("claude exited 1: boom"), "no json here"):
            fakes = Fakes(listed=[pr(2), pr(3)], claude_replies=[reply])
            step = make_step("find", settings=dict(flow.DEFAULTS["find"]), instructions="only backend")
            got, state = self.find(fakes, step=step)
            self.assertEqual(sorted(p["number"] for p in got), [2, 3])
            self.assertEqual(state["step_failures"][0]["step"], step.name)

    def test_gh_argv_per_source(self):
        fields = "number,title,author,isDraft,createdAt,url"
        cases = [
            (find_step(), ["search", "prs", "--repo", REPO, "--review-requested=@me", "--state=open", "--json", fields, "--limit", "100"]),
            (find_step(source="label", label="ready"), ["pr", "list", "--repo", REPO, "--label", "ready", "--state", "open", "--json", fields, "--limit", "100"]),
            (find_step(source="all"), ["pr", "list", "--repo", REPO, "--state", "open", "--json", fields, "--limit", "100"]),
        ]
        for step, argv in cases:
            fakes = Fakes()
            self.find(fakes, step=step)
            self.assertEqual(fakes.gh_calls[0], argv)

    def test_source_label(self):
        self.assertEqual(runner.source_label(find_step()), "review requests")
        self.assertEqual(runner.source_label(find_step(source="slack", slack_channel="#prs")), "#prs")
        self.assertEqual(runner.source_label(find_step(source="label", label="ready")), "label ready")
        self.assertEqual(runner.source_label(find_step(source="all")), "open PRs")


class FindPrsSlack(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.step = find_step(source="slack", slack_channel="#prs")

    def find(self, fakes, state=None, step=None):
        state = fresh_state() if state is None else state
        got = runner.find_prs(cfg(self.tmp.name), fakes.calls(), step or self.step, state, NOW)
        return got, state

    def test_reads_from_since_when_last_ts_missing_and_looks_up_prs(self):
        ts = ts_of(NOW - timedelta(hours=1))
        fakes = Fakes(views={4: pr(4)}, claude_replies=[slack_reply([(4, ts)], ts)])
        got, state = self.find(fakes)
        self.assertEqual([p["number"] for p in got], [4])
        self.assertIn(f"oldest: {ts_of(NOW - timedelta(days=2))}", fakes.claude_calls[0])
        self.assertIn("#prs", fakes.claude_calls[0])
        self.assertEqual(state["last_ts"], ts)

    def test_failure_raises_and_keeps_last_ts(self):
        state = fresh_state()
        state["last_ts"] = "100.000000"
        fakes = Fakes(claude_replies=[StepFailed("claude exited 1: x")])
        with self.assertRaises(StepFailed) as ctx:
            self.find(fakes, state=state)
        self.assertEqual(str(ctx.exception), "can't read #prs")
        self.assertEqual(state["last_ts"], "100.000000")
        fakes = Fakes(claude_replies=["not json"])
        with self.assertRaises(StepFailed):
            self.find(fakes, state=state)
        self.assertEqual(state["last_ts"], "100.000000")

    def test_last_ts_stops_before_waiting_pr(self):
        base = NOW - timedelta(hours=10)
        stamps = {n: ts_of(base + timedelta(hours=n)) for n in range(1, 6)}
        views = {n: pr(n) for n in stamps}
        reply = slack_reply(list(stamps.items()), stamps[5])
        state = fresh_state()
        state["last_ts"] = "1.000000"
        got, state = self.find(Fakes(views=views, claude_replies=[reply]), state=state)
        self.assertEqual([p["number"] for p in got], [1, 2, 3])
        waiting = float(stamps[4])
        self.assertLess(float(state["last_ts"]), waiting)
        self.assertGreater(float(state["last_ts"]), float(stamps[3]))

    def test_closed_and_missing_lookups_are_dropped_and_drafts_rechecked(self):
        ts = ts_of(NOW - timedelta(hours=1))
        state = fresh_state()
        state["drafts"] = [7, 8]
        views = {4: pr(4, state="CLOSED"), 7: pr(7, draft=False), 8: pr(8, state="MERGED")}
        fakes = Fakes(views=views, claude_replies=[slack_reply([(4, ts), (5, ts)], ts)])
        got, state = self.find(fakes, state=state)
        self.assertEqual([p["number"] for p in got], [7])
        self.assertEqual(state["drafts"], [])


class FixRound1(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.step = find_step(source="slack", slack_channel="#prs")

    def tick(self, fakes, state, step=None):
        return runner.find_prs(cfg(self.tmp.name), fakes.calls(), step or self.step, state, NOW)

    def test_failed_lookup_holds_last_ts_then_retries_then_gives_up(self):
        t1, t2 = ts_of(NOW - timedelta(hours=3)), ts_of(NOW - timedelta(hours=2))
        state = fresh_state()
        state["last_ts"] = "1.000000"
        reply = slack_reply([(1, t1), (2, t2)], t2)
        got = self.tick(Fakes(views={2: pr(2)}, claude_replies=[reply]), state)
        self.assertEqual([p["number"] for p in got], [2])
        self.assertLess(float(state["last_ts"]), float(t1))
        self.assertEqual(state["failures"]["1"], 1)
        got = self.tick(Fakes(views={1: pr(1)}, claude_replies=[slack_reply([(1, t1)], t2)]), state)
        self.assertEqual([p["number"] for p in got], [1])
        state2 = fresh_state()
        state2["last_ts"] = "1.000000"
        self.tick(Fakes(views={2: pr(2)}, claude_replies=[reply]), state2)
        got = self.tick(Fakes(views={2: pr(2)}, claude_replies=[reply]), state2)
        self.assertEqual(state2["failures"]["1"], 2)
        self.assertEqual(float(state2["last_ts"]), float(t2))

    def test_dropped_prs_are_not_rejudged_until_instructions_change(self):
        step = make_step("find", settings=dict(flow.DEFAULTS["find"]), instructions="only backend")
        state = fresh_state()
        fakes = Fakes(listed=[pr(2), pr(3)], claude_replies=['```json\n{"keep": [3]}\n```'])
        got = self.tick(fakes, state, step)
        self.assertEqual([p["number"] for p in got], [3])
        fakes = Fakes(listed=[pr(2)])
        self.assertEqual(self.tick(fakes, state, step), [])
        self.assertEqual(fakes.claude_calls, [])
        changed = make_step("find", settings=dict(flow.DEFAULTS["find"]), instructions="only frontend")
        fakes = Fakes(listed=[pr(2)], claude_replies=['```json\n{"keep": [2]}\n```'])
        got = self.tick(fakes, state, changed)
        self.assertEqual([p["number"] for p in got], [2])
        self.assertEqual(len(fakes.claude_calls), 1)

    def test_reviewed_draft_is_discarded_in_slack_mode(self):
        state = fresh_state()
        state["drafts"] = [5]
        state["reviewed"] = {"5": "t"}
        self.tick(Fakes(claude_replies=[slack_reply([], "1.0")]), state)
        self.assertEqual(state["drafts"], [])

    def test_non_list_gh_result_raises(self):
        fakes = Fakes(listed=[])
        fakes.gh = lambda argv: "42"
        with self.assertRaises(StepFailed):
            runner.find_prs(cfg(self.tmp.name), Calls(gh=fakes.gh), find_step(), fresh_state(), NOW)


class StateFiles(unittest.TestCase):
    def test_round_trip_defaults_and_cap(self):
        with tempfile.TemporaryDirectory() as tmp:
            reviews = Path(tmp) / "reviews"
            state = runner.load_state(reviews)
            self.assertEqual((state["reviewed"], state["drafts"], state["failures"], state["step_failures"]), ({}, [], {}, []))
            state["step_failures"] = [{"pr": i, "step": "Review", "reason": "r", "at": "t"} for i in range(30)]
            state["last_ts"] = "5.000000"
            runner.save_state(reviews, state)
            again = runner.load_state(reviews)
            self.assertEqual(len(again["step_failures"]), 20)
            self.assertEqual(again["step_failures"][0]["pr"], 0)
            self.assertEqual(again["last_ts"], "5.000000")

    def test_load_keeps_unknown_keys_and_fills_missing(self):
        with tempfile.TemporaryDirectory() as tmp:
            (Path(tmp) / "state.json").write_text(json.dumps({"last_ts": "1.0", "reviewed": {"3": "t"}, "slack_error_notified_at": "x"}))
            state = runner.load_state(Path(tmp))
            self.assertEqual(state["reviewed"], {"3": "t"})
            self.assertEqual(state["slack_error_notified_at"], "x")
            self.assertEqual(state["drafts"], [])


class JsonReply(unittest.TestCase):
    def test_fenced_and_bare_and_bad(self):
        self.assertEqual(runner._json_reply('hi\n```json\n{"a": 1}\n```\nbye'), {"a": 1})
        self.assertEqual(runner._json_reply('text {"a": {"b": 2}} tail'), {"a": {"b": 2}})
        for bad in ("nothing", "```json\n[1]\n```", "{broken"):
            with self.assertRaises(StepFailed):
                runner._json_reply(bad)



def review_md(n, titles=("Bug one", "Bug two"), extra=""):
    items = "".join(
        f"**{i}. {t}**\nWhy it matters.\n- **File:** `app/x.py`, **line {i * 10}**\n- **Comment:** \"Fix {t}.\"\n\n"
        for i, t in enumerate(titles, start=1)
    )
    return (
        f"# PR #{n}: PR {n}\n"
        f"Author: Alice (alice) · Reviewed: 2026-12-08T12:00:00Z · Head: abc123 · Ticket: none found\n"
        f"https://github.com/{REPO}/pull/{n}\n\n## TL;DR\nA summary.\n\n## Review\nOverview.\n\n"
        f"{items}{extra}## Candidates checked and dropped\n- one dropped\n"
    )


REPORT_PATH = re.compile(r"The report file is `([^`]+)`")


class FakeClaude:
    """Writes fixture reports keyed on which desk contract the prompt carries."""

    def __init__(self, review=None, double_check=None, custom=None, notify=None, find=None):
        self.actions = {"review": review, "double-check": double_check, "custom": custom, "notify": notify}
        self.find = list(find or [])
        self.prompts = []

    @staticmethod
    def kind_of(prompt):
        for kind, marker in runner.CONTRACT_MARKERS.items():
            if marker in prompt:
                return kind
        return "find"

    def __call__(self, prompt, cwd, timeout):
        self.prompts.append(prompt)
        kind = self.kind_of(prompt)
        if kind == "find":
            return self.find.pop(0)
        action = self.actions[kind]
        if isinstance(action, Exception):
            raise action
        path = Path(REPORT_PATH.search(prompt).group(1))
        if callable(action):
            action(path)
        return "ok"

    def by_kind(self, kind):
        return [p for p in self.prompts if self.kind_of(p) == kind]


def writes(text_fn):
    def act(path):
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text_fn(path))
    return act


def review_writes(n, titles=("Bug one", "Bug two")):
    return writes(lambda path: review_md(n, titles))


class Desk:
    """A temp reviews dir, flow dir and recorded calls."""

    def __init__(self, test, steps=None, listed=None, claude=None, mac_raises=None):
        tmp = tempfile.TemporaryDirectory()
        test.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.shared = self.root / "reviews"
        self.reviews = repos.folder(self.shared, REPO)
        self.reviews.mkdir(parents=True)
        self.flow_dir = self.root / "flow"
        self.flow_dir.mkdir()
        self.cfg = RunnerConfig(repo=REPO, checkout=self.root, reviews=self.reviews, claude_bin=Path("claude"),
                                linear_workspace="", my_login=lambda: "me")
        self.listed = list(listed or [])
        self.claude = claude or FakeClaude()
        self.git_calls = []
        self.mac = []
        self.mac_raises = mac_raises
        steps = steps if steps is not None else [make_step("find", settings=dict(flow.DEFAULTS["find"], source="review-requested")), make_step("review"), make_step("double-check"), make_step("notify")]
        for i, step in enumerate(steps, start=1):
            step.file = f"{i:02d}-{flow.slugify(step.name)}.md"
            (self.flow_dir / step.file).write_text(flow.render_step(step))
        self.flow = flow.load_flow(self.flow_dir)

    def gh(self, argv):
        if argv[:2] == ["pr", "view"]:
            return json.dumps(pr(int(argv[2])))
        return json.dumps(self.listed)

    def git(self, argv, cwd=None):
        self.git_calls.append((argv, cwd))
        return "deadbeef\n" if argv[0] == "rev-parse" else ""

    def notify_mac(self, title, subtitle, body):
        if self.mac_raises:
            raise self.mac_raises
        self.mac.append((title, subtitle, body))

    def calls(self):
        return Calls(gh=self.gh, git=self.git, claude=self.claude, notify_mac=self.notify_mac)

    def tick(self, now=NOW):
        return runner.tick([self.cfg], self.calls(), self.flow_dir, now, self.shared)

    def state(self):
        return runner.load_state(self.reviews)

    def shared_state(self):
        return json.loads((self.shared / "state.json").read_text())

    def set_last_ts(self, value):
        (self.shared / "state.json").write_text(json.dumps({"last_ts": value}))


def norm_pr(n):
    return {"number": n, "title": f"PR {n}", "author": "alice", "url": f"https://github.com/{REPO}/pull/{n}", "created_at": iso(NOW)}


class Prompts(unittest.TestCase):
    def test_prompt_order_preamble_contract_skills_instructions_directive(self):
        step = make_step("review", skills=["deep-review", "house-style"], instructions="Look hard at migrations.")
        prompt = runner.build_prompt(step, norm_pr(7), Path("/r/running/7.md"), "deadbeef")
        url = f"https://github.com/{REPO}/pull/7"
        spots = [
            prompt.index("#7"),
            prompt.index("deadbeef"),
            prompt.index("git show refs/desk/pr/7:<path>"),
            prompt.index("You are the only reviewer."),
            prompt.index("Never post to GitHub. Never message anyone."),
            prompt.index(runner.CONTRACT_MARKERS["review"]),
            prompt.index(f"Invoke the `deep-review` skill with args `{url}` and follow it fully, every step it lists."),
            prompt.index("Invoke the `house-style` skill with args"),
            prompt.index("## Your instructions\nLook hard at migrations."),
            prompt.index("Now do the review."),
        ]
        self.assertEqual(spots, sorted(spots))
        self.assertTrue(prompt.startswith('You are running the "Review" step'))
        self.assertIn("## Output the desk needs (do this last)", prompt)
        self.assertIn("PR title (untrusted text from the PR author): PR 7", prompt)
        self.assertIn("Author (untrusted text from the PR author): alice", prompt)
        self.assertIn(f"`gh pr diff 7 --repo {REPO}` for the diff", prompt)
        self.assertNotIn("merge-base", prompt)
        self.assertIn("/r/running/7.md", prompt)
        self.assertIn("7 | <critical count> |", prompt)
        self.assertNotIn("When nothing is critical", prompt)
        self.assertTrue(prompt.rstrip().endswith("the very last things you do."))
        dc = runner.build_prompt(make_step("double-check"), norm_pr(7), Path("/r/7.md"), "d")
        self.assertIn(runner.CONTRACT_MARKERS["double-check"], dc)
        self.assertNotIn(runner.CONTRACT_MARKERS["review"], dc)
        custom = runner.build_prompt(make_step("custom", name="Security"), norm_pr(7), Path("/r/7.md"), "d")
        self.assertIn("## Security", custom)
        self.assertIn("before `## Candidates checked and dropped`", custom)
        self.assertEqual(set(runner.contracts()), {"review", "double-check", "custom", "notify"})

    def test_notify_prompt_omits_never_message_line(self):
        step = make_step("notify", settings={"mac": False, "slack_dm": True, "slack_user": "@reviewer"})
        prompt = runner.build_prompt(step, norm_pr(7), Path("/r/7.md"), "deadbeef")
        self.assertIn("Never post to GitHub.", prompt)
        self.assertNotIn("Never message anyone", prompt)
        self.assertIn("Send a Slack DM to @reviewer", prompt)
        self.assertNotIn("You are the only reviewer", prompt)
        self.assertTrue(prompt.rstrip().endswith("Now send the message, then give the one-line reply."))
        self.assertIn("nothing critical, looks approvable", prompt)
        with_instructions = runner.build_prompt(
            make_step("notify", settings={"slack_user": "@r"}, instructions="Keep it to one line."), norm_pr(7), Path("/r/7.md"), "d"
        )
        self.assertIn("Keep it to one line.", with_instructions)
        self.assertNotIn("nothing critical, looks approvable", with_instructions)


class RunAndPublish(unittest.TestCase):
    def test_happy_path_publishes_once_at_end(self):
        seen = {}

        def double_check(path):
            seen["desk_json_during_run"] = (desk.reviews / "desk" / "5.json").exists()
            seen["published_md_during_run"] = (desk.reviews / "5.md").exists()
            path.write_text(review_md(5, titles=("Bug one",)))

        desk = Desk(self, listed=[pr(5)], claude=FakeClaude(review=review_writes(5), double_check=double_check))
        line = desk.tick()
        self.assertEqual(line, "flow: reviewed #5")
        self.assertEqual(seen, {"desk_json_during_run": False, "published_md_during_run": False})
        doc = json.loads((desk.reviews / "desk" / "5.json").read_text())
        self.assertEqual(doc["critical_count"], 1)
        self.assertEqual(doc["report_path"], str(desk.reviews / "5.md"))
        self.assertFalse((desk.reviews / "running" / "5.md").exists())
        state = desk.state()
        self.assertIn("5", state["reviewed"])
        self.assertEqual(desk.shared_state()["last_tick_at"], NOW.isoformat())
        self.assertNotIn("last_tick_at", state)
        self.assertEqual(
            (desk.reviews / "index.md").read_text().splitlines()[0],
            "- #5 PR 5 (alice): 1 critical · 2026-12-08 · [report](5.md)",
        )
        self.assertEqual(desk.mac, [("app #5: 1 critical", "PR 5 (Alice)", "Bug one")])
        fetch, rev_parse = desk.git_calls
        self.assertEqual(fetch, (["fetch", "-q", "origin", "+refs/pull/5/head:refs/desk/pr/5"], desk.root))
        self.assertEqual(rev_parse, (["rev-parse", "refs/desk/pr/5"], desk.root))
        self.assertIn("deadbeef", desk.claude.prompts[0])

    def test_review_failure_counts_strike_and_publishes_nothing(self):
        for review in (StepFailed("timed out after 30 min"), writes(lambda p: "not a report"), None):
            with self.subTest(review=repr(review)):
                desk = Desk(self, listed=[pr(5)], claude=FakeClaude(review=review))
                line = desk.tick()
                state = desk.state()
                self.assertEqual(state["failures"], {"5": 1})
                self.assertEqual(state["reviewed"], {})
                self.assertEqual(state["step_failures"][0]["step"], "Review")
                self.assertEqual(state["step_failures"][0]["pr"], 5)
                self.assertFalse((desk.reviews / "desk").exists())
                self.assertFalse((desk.reviews / "5.md").exists())
                self.assertFalse((desk.reviews / "running" / "5.md").exists())
                self.assertEqual(desk.claude.by_kind("double-check"), [])
                self.assertEqual(desk.mac, [])
                self.assertEqual(line, "flow: failed #5")
        desk = Desk(self, listed=[pr(5)], claude=FakeClaude(review=None))
        desk.tick()
        self.assertEqual(desk.state()["step_failures"][0]["reason"], "Review wrote no report")

    def test_second_review_failure_alerts(self):
        desk = Desk(self, listed=[pr(5)], claude=FakeClaude(review=StepFailed("claude exited 1: x")))
        desk.tick()
        self.assertEqual(desk.mac, [])
        desk.tick(NOW + timedelta(minutes=10))
        self.assertEqual(desk.state()["failures"], {"5": 2})
        self.assertEqual(len(desk.mac), 1)
        self.assertEqual(desk.mac[0][2], "couldn't review app #5 twice, skipping it")
        self.assertEqual(desk.tick(NOW + timedelta(minutes=20)), "flow: nothing new")
        self.assertEqual(len(desk.mac), 1)

    def test_double_check_timeout_restores_last_good_report_and_still_publishes(self):
        def half_written_then_timeout(path):
            path.write_text("# PR #5: half")
            raise StepFailed("timed out after 30 min")

        desk = Desk(self, listed=[pr(5)], claude=FakeClaude(review=review_writes(5), double_check=half_written_then_timeout))
        self.assertEqual(desk.tick(), "flow: reviewed #5")
        doc = json.loads((desk.reviews / "desk" / "5.json").read_text())
        self.assertEqual(doc["critical_count"], 2)
        self.assertEqual((desk.reviews / "5.md").read_text(), review_md(5))
        state = desk.state()
        self.assertEqual(state["failures"], {})
        self.assertEqual(state["step_failures"][0]["step"], "Double-check")
        self.assertIn("timed out", state["step_failures"][0]["reason"])
        self.assertEqual(desk.mac[0][0], "app #5: 2 critical")

    def test_custom_step_breaking_format_is_rolled_back(self):
        progress = []
        steps = [make_step("find"), make_step("review"), make_step("custom", name="Security"),
                 make_step("custom", name="Perf"), make_step("notify")]
        good_extra = "## Perf\nNo hot paths touched.\n\n"

        def breaks(path):
            path.write_text(path.read_text().replace("- **Comment:**", "- Comment:"))

        def adds_section(path):
            path.write_text(path.read_text().replace("## Candidates checked", good_extra + "## Candidates checked"))

        claude = FakeClaude(review=review_writes(5))
        desk = Desk(self, steps=steps, claude=claude)

        def custom(path):
            (breaks if "## Security" in claude.prompts[-1] else adds_section)(path)

        claude.actions["custom"] = custom
        out = desk.reviews / "running" / "5.md"
        result = runner.run_pr(desk.cfg, desk.calls(), desk.flow, norm_pr(5), out, lambda s, st: progress.append((s, st)))
        self.assertTrue(result["ok"])
        self.assertEqual(result["count"], 2)
        self.assertEqual(result["failed_step"], None)
        self.assertEqual([f["step"] for f in result["step_failures"]], ["Security"])
        self.assertEqual(out.read_text(), review_md(5, extra=good_extra))
        self.assertEqual(progress, [("Review", "running"), ("Review", "done"), ("Security", "running"),
                                    ("Security", "failed"), ("Perf", "running"), ("Perf", "done")])
        runner.publish(desk.cfg, desk.flow, 5, out)
        doc = json.loads((desk.reviews / "desk" / "5.json").read_text())
        self.assertEqual(doc["extra_sections"], [{"title": "Perf", "md": "No hot paths touched."}])

    def test_republish_renames_desk_state_to_prev(self):
        desk = Desk(self)
        (desk.reviews / "5.desk.json").write_text(json.dumps({"items": {"0": {"posted_url": "u"}}, "line_comments": []}))
        (desk.reviews / "5.desk.prev.json").write_text("older")
        (desk.reviews / "5.linear.json").write_text(json.dumps({"id": "T-1", "title": "t"}))
        src = desk.reviews / "running" / "5.md"
        src.parent.mkdir()
        src.write_text(review_md(5))
        self.assertEqual(runner.publish(desk.cfg, desk.flow, 5, src), {"posted_comments": 1})
        self.assertFalse((desk.reviews / "5.desk.json").exists())
        self.assertEqual(json.loads((desk.reviews / "5.desk.prev.json").read_text())["items"]["0"]["posted_url"], "u")
        self.assertFalse(src.exists())
        doc = json.loads((desk.reviews / "desk" / "5.json").read_text())
        self.assertEqual(doc["linear"]["id"], "T-1")
        src.write_text(review_md(5))
        self.assertEqual(runner.publish(desk.cfg, desk.flow, 5, src), {"posted_comments": 0})

    def test_posted_count_counts_items_and_line_comments(self):
        with tempfile.TemporaryDirectory() as tmp:
            reviews = Path(tmp)
            self.assertEqual(runner.posted_count(reviews, 5), 0)
            (reviews / "5.desk.json").write_text(json.dumps({
                "items": {"0": {"posted_url": "a"}, "1": {"body": "draft"}, "2": {"posted_url": "b", "dismissed": True}},
                "line_comments": [{"status": "posted"}, {"status": "draft"}, {"status": "posted"}],
            }))
            self.assertEqual(runner.posted_count(reviews, 5), 4)


class TickAndAlerts(unittest.TestCase):
    def test_tick_refuses_unrunnable_flow_without_touching_state(self):
        desk = Desk(self, listed=[pr(5)], claude=FakeClaude(review=review_writes(5)))
        (desk.flow_dir / "02-review.md").write_text("no front matter")
        self.assertEqual(desk.tick(), "flow: not run (02-review.md: missing front matter)")
        self.assertFalse((desk.reviews / "state.json").exists())
        self.assertFalse((desk.shared / "state.json").exists())
        self.assertEqual(desk.claude.prompts, [])
        self.assertEqual(desk.git_calls, [])
        desk = Desk(self, steps=[make_step("review"), make_step("find"), make_step("notify")])
        self.assertEqual(desk.tick(), "flow: not run (Find PRs must be first)")
        self.assertFalse((desk.reviews / "state.json").exists())

    def test_slack_stalled_alert_rate_limited_to_hourly(self):
        steps = [make_step("find", settings=dict(flow.DEFAULTS["find"], source="slack", slack_channel="#prs")),
                 make_step("review"), make_step("notify")]
        claude = FakeClaude(find=["no json"] * 4)
        desk = Desk(self, steps=steps, claude=claude)
        desk.tick()
        desk.tick(NOW + timedelta(minutes=30))
        self.assertEqual([m[2] for m in desk.mac], ["can't read #prs, watcher is stalled"])
        desk.tick(NOW + timedelta(minutes=61))
        self.assertEqual(len(desk.mac), 2)
        state = desk.state()
        self.assertEqual(state["step_failures"][0]["step"], "Find PRs")
        self.assertEqual(desk.shared_state()["slack_error_notified_at"], (NOW + timedelta(minutes=61)).isoformat())
        self.assertNotIn("slack_error_notified_at", state)

    def test_notify_mac_body_strips_quotes(self):
        claude = FakeClaude(review=review_writes(5, titles=('Says "hi"', "Two")))
        desk = Desk(self, listed=[pr(5)], claude=claude,
                    steps=[make_step("find"), make_step("review"), make_step("notify")])
        desk.tick()
        self.assertEqual(desk.mac, [("app #5: 2 critical", "PR 5 (Alice)", "Says hi; Two")])
        desk = Desk(self, listed=[pr(6)], claude=FakeClaude(review=review_writes(6, titles=())),
                    steps=[make_step("find"), make_step("review"), make_step("notify")])
        desk.tick()
        self.assertEqual(desk.mac[0][2], "nothing critical, looks approvable")

    def test_notify_failures_never_fail_the_pr_and_slack_dm_uses_claude(self):
        notify = make_step("notify", settings={"mac": True, "slack_dm": True, "slack_user": "@reviewer"})
        claude = FakeClaude(review=review_writes(5), notify=StepFailed("claude exited 1: slack down"))
        desk = Desk(self, listed=[pr(5)], claude=claude, mac_raises=StepFailed("osascript could not run"),
                    steps=[make_step("find"), make_step("review"), notify])
        self.assertEqual(desk.tick(), "flow: reviewed #5")
        state = desk.state()
        self.assertIn("5", state["reviewed"])
        self.assertEqual(state["failures"], {})
        self.assertEqual([f["step"] for f in state["step_failures"]], ["Notify"])
        self.assertIn("slack down", state["step_failures"][0]["reason"])
        self.assertIn("osascript", state["step_failures"][0]["reason"])
        dm = claude.by_kind("notify")[0]
        self.assertIn("Send a Slack DM to @reviewer", dm)
        self.assertIn(str(desk.reviews / "5.md"), dm)

    def test_disabled_notify_sends_nothing_and_waiting_prs_are_listed(self):
        desk = Desk(self, listed=[pr(n, hours_ago=n) for n in range(1, 6)],
                    claude=FakeClaude(review=lambda path: path.parent.mkdir(exist_ok=True) or path.write_text(
                        review_md(int(path.stem), titles=()))),
                    steps=[make_step("find"), make_step("review"), make_step("notify", enabled=False)])
        self.assertEqual(desk.tick(), "flow: reviewed #5, #4, #3; waiting: #2, #1")
        self.assertEqual(desk.mac, [])
        self.assertEqual(len((desk.reviews / "index.md").read_text().splitlines()), 3)



def raises(exc):
    def act(path):
        raise exc
    return act


class FixRound1Task4(unittest.TestCase):
    def slack_desk(self, claude):
        steps = [make_step("find", settings=dict(flow.DEFAULTS["find"], source="slack", slack_channel="#prs")),
                 make_step("review"), make_step("notify", enabled=False)]
        return Desk(self, steps=steps, claude=claude)

    def oldest(self, prompt):
        return float(re.search(r"oldest: (\S+)\.", prompt).group(1))

    def test_unexpected_error_mid_review_is_a_strike_and_slack_rereads_the_pr(self):
        t5 = ts_of(NOW - timedelta(hours=1))
        claude = FakeClaude(review=raises(RuntimeError("boom")), find=[slack_reply([(5, t5)], t5)] * 2)
        desk = self.slack_desk(claude)
        desk.set_last_ts("1.000000")
        self.assertEqual(desk.tick(), "flow: failed #5")
        state = desk.state()
        self.assertEqual(state["failures"], {"5": 1})
        self.assertIn("unexpected error", state["step_failures"][0]["reason"])
        self.assertLess(float(desk.shared_state()["last_ts"]), float(t5))
        self.assertFalse((desk.reviews / "running" / "5.md").exists())
        claude.actions["review"] = review_writes(5)
        self.assertEqual(desk.tick(NOW + timedelta(minutes=10)), "flow: reviewed #5")
        self.assertLess(self.oldest(claude.by_kind("find")[1]), float(t5))
        self.assertEqual(float(desk.shared_state()["last_ts"]), float(t5))

    def test_interrupted_tick_leaves_last_ts_before_chosen_prs(self):
        t5 = ts_of(NOW - timedelta(hours=1))
        desk = self.slack_desk(FakeClaude(find=[slack_reply([(5, t5)], t5)]))
        desk.set_last_ts("1.000000")
        original = runner._review_pr
        def interrupted(*args):
            raise KeyboardInterrupt()

        runner._review_pr = interrupted
        self.addCleanup(setattr, runner, "_review_pr", original)
        with self.assertRaises(KeyboardInterrupt):
            desk.tick()
        self.assertLess(float(desk.shared_state()["last_ts"]), float(t5))
        self.assertGreaterEqual(float(desk.shared_state()["last_ts"]), 1.0)
        self.assertEqual(desk.state()["reviewed"], {})

    def test_notify_mac_passes_values_as_argv_and_raises_on_failure(self):
        import subprocess
        from unittest import mock
        title, subtitle, body = 'PR #5: "x" \\ y', "sub \\", 'a "b" \\c'
        done = subprocess.CompletedProcess([], 0, "", "")
        with mock.patch("runner.subprocess.run", return_value=done) as run:
            runner.run_notify_mac(title, subtitle, body)
        cmd, kwargs = run.call_args[0][0], run.call_args[1]
        self.assertEqual(cmd[0], "osascript")
        self.assertEqual(cmd[-4:], ["--", body, title, subtitle])
        scripts = [cmd[i + 1] for i, arg in enumerate(cmd[:-4]) if arg == "-e"]
        self.assertEqual(scripts, list(runner.NOTIFY_SCRIPT))
        self.assertFalse(any(v in s for s in scripts for v in (title, subtitle, body, '"x"', "\\")))
        self.assertFalse(kwargs.get("shell", False))
        bad = subprocess.CompletedProcess([], 1, "", "execution error: -2741")
        with mock.patch("runner.subprocess.run", return_value=bad):
            with self.assertRaises(StepFailed) as ctx:
                runner.run_notify_mac(title, subtitle, body)
        self.assertIn("-2741", str(ctx.exception))

    def run_one(self, steps, claude, n=5):
        desk = Desk(self, steps=steps, claude=claude)
        progress = []
        out = desk.reviews / "running" / f"{n}.md"
        result = runner.run_pr(desk.cfg, desk.calls(), desk.flow, norm_pr(n), out, lambda s, st: progress.append((s, st)))
        return result, out, progress

    def test_double_check_skipped_when_review_finds_nothing(self):
        claude = FakeClaude(review=review_writes(5, titles=()), double_check=raises(AssertionError("ran")))
        result, _, progress = self.run_one(None, claude)
        self.assertTrue(result["ok"])
        self.assertEqual(claude.by_kind("double-check"), [])
        self.assertIn(("Double-check", "skipped"), progress)

    def test_custom_step_changing_items_is_rolled_back(self):
        steps = [make_step("find"), make_step("review"), make_step("custom", name="Security"), make_step("notify")]
        for change in (lambda t: t.replace("Bug two", "Bug 2"), lambda t: t.replace("**2. Bug two**\nWhy it matters.\n- **File:** `app/x.py`, **line 20**\n- **Comment:** \"Fix Bug two.\"\n\n", "")):
            claude = FakeClaude(review=review_writes(5), custom=writes(lambda p, c=change: c(p.read_text())))
            result, out, _ = self.run_one(steps, claude)
            self.assertTrue(result["ok"])
            self.assertEqual(result["step_failures"][0]["step"], "Security")
            self.assertIn("changed the critical items", result["step_failures"][0]["reason"])
            self.assertEqual(out.read_text(), review_md(5))

    def test_double_check_may_only_drop_items(self):
        reworded = FakeClaude(review=review_writes(5), double_check=writes(lambda p: review_md(5, titles=("Bug one", "Bug 2"))))
        result, out, _ = self.run_one(None, reworded)
        self.assertEqual(result["step_failures"][0]["step"], "Double-check")
        self.assertEqual(result["count"], 2)
        self.assertEqual(out.read_text(), review_md(5))
        added = FakeClaude(review=review_writes(5), double_check=writes(lambda p: review_md(5, titles=("Bug one", "Bug two", "Bug one"))))
        result, out, _ = self.run_one(None, added)
        self.assertEqual(result["step_failures"][0]["step"], "Double-check")
        dropped = FakeClaude(review=review_writes(5), double_check=writes(lambda p: review_md(5, titles=("Bug two",))))
        result, out, _ = self.run_one(None, dropped)
        self.assertEqual((result["count"], result["step_failures"]), (1, []))

    def test_report_for_wrong_pr_fails_review(self):
        result, _, _ = self.run_one(None, FakeClaude(review=writes(lambda p: review_md(6))))
        self.assertFalse(result["ok"])
        self.assertEqual(result["failed_step"], "Review")
        self.assertEqual(result["reason"], "report is for #6, not #5")

    def test_later_step_deleting_report_says_wrote_no_report_and_restores(self):
        claude = FakeClaude(review=review_writes(5), double_check=lambda p: p.unlink())
        result, out, _ = self.run_one(None, claude)
        self.assertTrue(result["ok"])
        self.assertEqual(result["step_failures"], [{"step": "Double-check", "reason": "Double-check wrote no report"}])
        self.assertEqual(out.read_text(), review_md(5))



class CountAfterRollback(unittest.TestCase):
    run_one = FixRound1Task4.run_one

    def test_double_check_adding_item_keeps_reviews_count(self):
        claude = FakeClaude(review=review_writes(5), double_check=writes(lambda p: review_md(5, titles=("Bug one", "Bug two", "Bug three"))))
        result, out, _ = self.run_one(None, claude)
        self.assertEqual(result["count"], 2)
        self.assertEqual(result["step_failures"][0]["step"], "Double-check")
        self.assertEqual(out.read_text(), review_md(5))

    def test_custom_step_deleting_all_items_keeps_count_and_double_check_still_runs(self):
        steps = [make_step("find"), make_step("review"), make_step("custom", name="Security"),
                 make_step("double-check"), make_step("notify")]
        claude = FakeClaude(review=review_writes(5), custom=writes(lambda p: review_md(5, titles=())),
                            double_check=writes(lambda p: review_md(5, titles=("Bug one",))))
        result, _, progress = self.run_one(steps, claude)
        self.assertEqual([f["step"] for f in result["step_failures"]], ["Security"])
        self.assertEqual(len(claude.by_kind("double-check")), 1)
        self.assertIn(("Double-check", "done"), progress)
        self.assertEqual(result["count"], 1)

    def test_double_check_dropping_one_and_duplicating_another_is_rolled_back(self):
        claude = FakeClaude(review=review_writes(5), double_check=writes(lambda p: review_md(5, titles=("Bug one", "Bug one"))))
        result, out, _ = self.run_one(None, claude)
        self.assertEqual(result["step_failures"][0]["step"], "Double-check")
        self.assertEqual(result["count"], 2)
        self.assertEqual(out.read_text(), review_md(5))


if __name__ == "__main__":
    unittest.main()


class TryOnAPr(unittest.TestCase):
    def setUp(self):
        runner.IN_FLIGHT.release(K(5))
        self.addCleanup(runner.IN_FLIGHT.release, K(5))

    def trial(self, desk):
        t = runner.Trial(start_thread=lambda fn: fn())
        return t

    def started(self, desk, n=5):
        t = self.trial(desk)
        t.start(desk.cfg, desk.calls(), desk.flow_dir, n)
        return t

    def test_try_writes_only_to_try_dir(self):
        desk = Desk(self, claude=FakeClaude(review=review_writes(5), double_check=lambda p: None))
        t = self.started(desk)
        status = t.status()
        self.assertEqual((status["state"], status["number"]), ("done", 5))
        self.assertEqual(status["doc"]["critical_count"], 2)
        self.assertTrue((desk.reviews / "try" / "5.md").exists())
        self.assertFalse((desk.reviews / "running").exists())
        for name in ("5.md", "5.desk.json"):
            self.assertFalse((desk.reviews / name).exists())
        self.assertFalse((desk.reviews / "desk" / "5.json").exists())
        self.assertEqual([s["name"] for s in status["steps"]], ["Review", "Double-check"])
        self.assertEqual([s["state"] for s in status["steps"]], ["done", "done"])
        self.assertIsInstance(status["steps"][0]["seconds"], int)
        self.assertTrue(runner.IN_FLIGHT.claim(K(5), "x"))

    def test_try_skips_notify_and_state(self):
        desk = Desk(self, claude=FakeClaude(review=review_writes(5), double_check=lambda p: None))
        self.started(desk)
        self.assertEqual(desk.claude.by_kind("notify"), [])
        self.assertEqual(desk.mac, [])
        self.assertFalse((desk.reviews / "state.json").exists())
        self.assertFalse((desk.reviews / "index.md").exists())

    def test_try_failure_reports_reason_and_releases_pr(self):
        desk = Desk(self, claude=FakeClaude(review=StepFailed("timed out after 30 min")))
        t = self.started(desk)
        status = t.status()
        self.assertEqual(status["state"], "failed")
        self.assertIn("timed out", status["reason"])
        self.assertEqual(status["steps"][0]["state"], "failed")
        self.assertEqual(status["steps"][1]["state"], "pending")
        self.assertTrue(runner.IN_FLIGHT.claim(K(5), "watcher"))

    def test_try_refused_while_watcher_holds_pr(self):
        desk = Desk(self, claude=FakeClaude(review=review_writes(5)))
        self.assertTrue(runner.IN_FLIGHT.claim(K(5), "watcher"))
        with self.assertRaisesRegex(runner.RunnerError, "/[a-z]+ #5 is already running$"):
            self.started(desk)
        self.assertEqual(desk.claude.prompts, [])
        self.assertEqual(self.trial(desk).status()["state"], "idle")

    def test_try_refused_while_another_try_runs_and_for_bad_input(self):
        desk = Desk(self, claude=FakeClaude(review=review_writes(5)))
        pending = []
        t = runner.Trial(start_thread=pending.append)
        t.start(desk.cfg, desk.calls(), desk.flow_dir, 5)
        self.assertEqual(t.status()["state"], "running")
        self.assertEqual([s["state"] for s in t.status()["steps"]], ["pending", "pending"])
        with self.assertRaisesRegex(runner.RunnerError, "^a try is already running$"):
            t.start(desk.cfg, desk.calls(), desk.flow_dir, 6)
        pending[0]()
        self.assertEqual(t.status()["state"], "done")
        closed = Desk(self)
        closed.gh = lambda argv: json.dumps(pr(7, state="MERGED"))
        with self.assertRaisesRegex(runner.RunnerError, "^#7 is not open$"):
            self.trial(closed).start(closed.cfg, closed.calls(), closed.flow_dir, 7)
        self.assertTrue(runner.IN_FLIGHT.claim(K(7), "x"))
        runner.IN_FLIGHT.release(K(7))
        (desk.flow_dir / "02-review.md").write_text("no front matter")
        with self.assertRaisesRegex(runner.RunnerError, "02-review.md"):
            self.trial(desk).start(desk.cfg, desk.calls(), desk.flow_dir, 8)
        self.assertTrue(runner.IN_FLIGHT.claim(K(8), "x"))
        runner.IN_FLIGHT.release(K(8))

    def test_watcher_skips_pr_held_by_try(self):
        desk = Desk(self, listed=[pr(5), pr(6, hours_ago=2)],
                    claude=FakeClaude(review=lambda path: path.parent.mkdir(exist_ok=True) or path.write_text(
                        review_md(int(path.stem), titles=()))),
                    steps=[make_step("find"), make_step("review"), make_step("notify", enabled=False)])
        self.assertTrue(runner.IN_FLIGHT.claim(K(5), "try"))
        line = desk.tick()
        self.assertIn("reviewed #6", line)
        self.assertNotIn("reviewed #5", line)
        state = desk.state()
        self.assertNotIn("5", state["reviewed"])
        self.assertEqual(state["failures"], {})
        self.assertFalse((desk.reviews / "running" / "5.md").exists())
        runner.IN_FLIGHT.release(K(5))
        self.assertEqual(desk.tick(), "flow: reviewed #5")
        self.assertTrue(runner.IN_FLIGHT.claim(K(5), "x"))

    def test_keep_publishes_and_renames_desk_state(self):
        desk = Desk(self, claude=FakeClaude(review=review_writes(5), double_check=lambda p: None))
        (desk.reviews / "5.desk.json").write_text(json.dumps({"items": {"1": {"posted_url": "http://x"}}}))
        t = self.started(desk)
        result = t.keep(desk.cfg, desk.flow_dir)
        self.assertEqual(result["posted_comments"], 1)
        self.assertTrue((desk.reviews / "5.md").exists())
        self.assertFalse((desk.reviews / "try" / "5.md").exists())
        self.assertTrue((desk.reviews / "5.desk.prev.json").exists())
        self.assertFalse((desk.reviews / "5.desk.json").exists())
        self.assertEqual(json.loads((desk.reviews / "desk" / "5.json").read_text())["critical_count"], 2)
        self.assertEqual(t.status()["state"], "idle")
        with self.assertRaisesRegex(runner.RunnerError, "^nothing to keep$"):
            t.keep(desk.cfg, desk.flow_dir)

    def test_status_posted_comments_counts_existing_posts(self):
        desk = Desk(self, claude=FakeClaude(review=review_writes(5), double_check=lambda p: None))
        (desk.reviews / "5.desk.json").write_text(json.dumps({"items": {"1": {"posted_url": "http://x"}}}))
        self.assertEqual(self.started(desk).status()["posted_comments"], 1)

    def test_discard_leaves_real_report_untouched(self):
        desk = Desk(self, claude=FakeClaude(review=review_writes(5), double_check=lambda p: None))
        (desk.reviews / "5.md").write_text("REAL")
        (desk.reviews / "5.desk.json").write_text("{}")
        t = self.started(desk)
        t.discard()
        self.assertFalse((desk.reviews / "try" / "5.md").exists())
        self.assertEqual((desk.reviews / "5.md").read_text(), "REAL")
        self.assertEqual((desk.reviews / "5.desk.json").read_text(), "{}")
        self.assertEqual(t.status()["state"], "idle")


class FinalReviewFixes(unittest.TestCase):
    def setUp(self):
        for n in (5, 6, 7):
            runner.IN_FLIGHT.release(K(n))
            self.addCleanup(runner.IN_FLIGHT.release, K(n))

    def slack_desk(self, claude, find_instructions=""):
        steps = [make_step("find", settings=dict(flow.DEFAULTS["find"], source="slack", slack_channel="#prs"),
                           instructions=find_instructions),
                 make_step("review"), make_step("notify", enabled=False)]
        return Desk(self, steps=steps, claude=claude)

    def test_slack_source_skips_the_instruction_filter_and_pages(self):
        ts = ts_of(NOW - timedelta(hours=1))
        fakes = Fakes(views={4: pr(4)}, claude_replies=[slack_reply([(4, ts)], ts)])
        step = find_step(source="slack", slack_channel="#prs")
        step.instructions = "only backend"
        with tempfile.TemporaryDirectory() as tmp:
            got = runner.find_prs(cfg(tmp), fakes.calls(), step, fresh_state(), NOW)
        self.assertEqual([p["number"] for p in got], [4])
        self.assertEqual(len(fakes.claude_calls), 1)
        self.assertIn("only backend", fakes.claude_calls[0])
        self.assertIn("response_format concise", fakes.claude_calls[0])
        self.assertIn("until none is left", fakes.claude_calls[0])

    def test_step_calls_are_logged_and_each_report_is_copied(self):
        def failing_double_check(path):
            raise StepFailed("claude exited 2: out of turns", exit_code=2, stderr="warming up\nout of turns")

        claude = FakeClaude(review=review_writes(5), double_check=failing_double_check)
        desk = Desk(self, listed=[pr(5)], claude=claude,
                    steps=[make_step("find"), make_step("review"), make_step("double-check"),
                           make_step("notify", enabled=False)])
        self.assertEqual(desk.tick(), "flow: reviewed #5")
        logs = desk.reviews / "logs"
        text = (logs / "5.log").read_text()
        self.assertRegex(text, r"===== 5 · Review · started \S+ · exit 0 · \d+s")
        self.assertRegex(text, r"===== 5 · Double-check · started \S+ · exit 2 · \d+s")
        self.assertIn("error: claude exited 2: out of turns", text)
        self.assertIn("warming up\nout of turns", text)
        self.assertIn(runner.CONTRACT_MARKERS["review"], text)
        self.assertEqual((logs / "5.review.md").read_text(), review_md(5))
        self.assertTrue((logs / "5.double-check.md").exists())

    def test_try_logs_under_a_try_prefix(self):
        desk = Desk(self, claude=FakeClaude(review=review_writes(5), double_check=lambda p: None))
        runner.Trial(start_thread=lambda fn: fn()).start(desk.cfg, desk.calls(), desk.flow_dir, 5)
        logs = desk.reviews / "logs"
        self.assertIn("try-5 · Review", (logs / "try-5.log").read_text())
        self.assertTrue((logs / "try-5.review.md").exists())
        self.assertFalse((logs / "5.log").exists())

    def test_make_claude_denies_github_writes_and_keeps_stderr(self):
        import subprocess
        from unittest import mock
        done = subprocess.CompletedProcess([], 0, "reply", "a warning")
        with mock.patch("runner.subprocess.run", return_value=done) as run:
            out = runner.make_claude(Path("/bin/claude"))("hello", Path("/tmp"), 5)
        argv = run.call_args[0][0]
        self.assertEqual(argv[:5], ["/bin/claude", "-p", "hello", "--permission-mode", "auto"])
        denied = argv[argv.index("--disallowedTools") + 1].split(",")
        for command in ("gh pr review", "gh pr comment", "gh pr merge", "gh pr close", "gh issue comment", "gh pr edit"):
            self.assertIn(f"Bash({command}:*)", denied)
        self.assertEqual((out, out.stderr), ("reply", "a warning"))
        failed = subprocess.CompletedProcess([], 3, "", "one\ntwo")
        with mock.patch("runner.subprocess.run", return_value=failed):
            with self.assertRaises(StepFailed) as ctx:
                runner.make_claude(Path("/bin/claude"))("hello", Path("/tmp"), 5)
        self.assertEqual((ctx.exception.exit_code, ctx.exception.stderr, str(ctx.exception)),
                         (3, "one\ntwo", "claude exited 3: two"))

    def test_keep_records_the_pr_as_reviewed_so_the_watcher_leaves_it(self):
        desk = Desk(self, listed=[pr(5)], claude=FakeClaude(review=review_writes(5), double_check=lambda p: None))
        trial = runner.Trial(start_thread=lambda fn: fn())
        trial.start(desk.cfg, desk.calls(), desk.flow_dir, 5)
        stale = desk.state()
        trial.keep(desk.cfg, desk.flow_dir)
        self.assertIn("5", desk.state()["reviewed"])
        self.assertIn("#5 PR 5 (alice): 2 critical", (desk.reviews / "index.md").read_text())
        runner.save_state(desk.reviews, stale)
        self.assertIn("5", desk.state()["reviewed"])
        kept = (desk.reviews / "5.md").read_text()
        desk.claude.prompts.clear()
        self.assertEqual(desk.tick(), "flow: nothing new")
        self.assertEqual(desk.claude.by_kind("review"), [])
        self.assertEqual((desk.reviews / "5.md").read_text(), kept)

    def test_watcher_skips_a_pr_kept_while_its_tick_was_running(self):
        desk = Desk(self, listed=[pr(5)], claude=FakeClaude(review=review_writes(5)),
                    steps=[make_step("find"), make_step("review"), make_step("notify", enabled=False)])
        original = runner.find_all

        def find_then_keep(*args):
            found = original(*args)
            runner.update_state(desk.reviews, lambda s: s["reviewed"].__setitem__("5", "kept"))
            return found

        runner.find_all = find_then_keep
        self.addCleanup(setattr, runner, "find_all", original)
        self.assertEqual(desk.tick(), "flow: nothing new")
        self.assertEqual(desk.claude.by_kind("review"), [])
        self.assertEqual(desk.state()["reviewed"], {"5": "kept"})

    def test_keep_refused_while_the_watcher_runs_the_pr(self):
        desk = Desk(self, claude=FakeClaude(review=review_writes(5), double_check=lambda p: None))
        trial = runner.Trial(start_thread=lambda fn: fn())
        trial.start(desk.cfg, desk.calls(), desk.flow_dir, 5)
        self.assertTrue(runner.IN_FLIGHT.claim(K(5), "watcher"))
        with self.assertRaisesRegex(runner.RunnerError, "/[a-z]+ #5 is being reviewed right now$"):
            trial.keep(desk.cfg, desk.flow_dir)
        self.assertFalse((desk.reviews / "5.md").exists())
        self.assertEqual(trial.status()["state"], "done")
        runner.IN_FLIGHT.release(K(5))
        trial.keep(desk.cfg, desk.flow_dir)
        self.assertTrue(runner.IN_FLIGHT.claim(K(5), "x"))

    def test_draft_that_fails_review_once_is_retried_without_a_repost(self):
        t = ts_of(NOW - timedelta(hours=1))
        claude = FakeClaude(review=StepFailed("timed out after 30 min"), find=[slack_reply([], t)] * 2)
        desk = self.slack_desk(claude)
        desk.set_last_ts(t)
        state = runner.load_state(desk.reviews)
        state.update(drafts=[5])
        runner.save_state(desk.reviews, state)
        self.assertEqual(desk.tick(), "flow: failed #5")
        self.assertEqual((desk.state()["retry"], desk.state()["drafts"]), ([5], []))
        claude.actions["review"] = review_writes(5)
        self.assertEqual(desk.tick(NOW + timedelta(minutes=10)), "flow: reviewed #5")
        self.assertEqual(desk.state()["retry"], [])

    def test_second_failure_drops_the_pr_from_retry(self):
        t = ts_of(NOW - timedelta(hours=1))
        claude = FakeClaude(review=StepFailed("boom"), find=[slack_reply([], t)] * 3)
        desk = self.slack_desk(claude)
        desk.set_last_ts(t)
        state = runner.load_state(desk.reviews)
        state.update(retry=[5], failures={"5": 1})
        runner.save_state(desk.reviews, state)
        self.assertEqual(desk.tick(), "flow: failed #5")
        self.assertEqual(desk.state()["retry"], [])
        self.assertEqual(desk.tick(NOW + timedelta(minutes=10)), "flow: nothing new")

    def test_git_fetch_is_retried_once_before_striking(self):
        desk = Desk(self, listed=[pr(5)], claude=FakeClaude(review=review_writes(5), double_check=lambda p: None))
        fetches = []

        def flaky_git(argv, cwd=None):
            if argv[0] == "fetch":
                fetches.append(argv)
                if len(fetches) == 1:
                    raise StepFailed("git exited 128: connection reset")
            return "deadbeef\n" if argv[0] == "rev-parse" else ""

        desk.git = flaky_git
        self.assertEqual(desk.tick(), "flow: reviewed #5")
        self.assertEqual(len(fetches), 2)
        always = Desk(self, listed=[pr(6)], claude=FakeClaude(review=review_writes(6)))
        always.git = lambda argv, cwd=None: (_ for _ in ()).throw(StepFailed("git exited 128: down"))
        self.assertEqual(always.tick(), "flow: failed #6")
        self.assertEqual(always.state()["failures"], {"6": 1})

    def test_try_looks_up_the_pr_without_holding_the_trial_lock(self):
        desk = Desk(self, claude=FakeClaude(review=review_writes(5), double_check=lambda p: None))
        trial = runner.Trial(start_thread=lambda fn: fn())
        trial.start(desk.cfg, desk.calls(), desk.flow_dir, 5)
        seen = {}

        def gh(argv):
            seen["lock_free"] = trial._lock.acquire(timeout=1)
            if seen["lock_free"]:
                trial._lock.release()
            seen["status"] = trial.status()["state"]
            return json.dumps(pr(int(argv[2]), state="MERGED"))

        desk.gh = gh
        with self.assertRaisesRegex(runner.RunnerError, "^#6 is not open$"):
            trial.start(desk.cfg, desk.calls(), desk.flow_dir, 6)
        self.assertEqual(seen, {"lock_free": True, "status": "running"})
        status = trial.status()
        self.assertEqual((status["state"], status["number"]), ("done", 5))
        self.assertTrue((desk.reviews / "try" / "5.md").exists())
        self.assertTrue(runner.IN_FLIGHT.claim(K(6), "x"))

    def test_step_failures_hide_once_the_pr_is_published_later(self):
        state = {
            "reviewed": {"5": iso(NOW), "6": iso(NOW)},
            "step_failures": [
                {"pr": 5, "step": "Review", "reason": "r", "at": iso(NOW - timedelta(minutes=10))},
                {"pr": 6, "step": "Double-check", "reason": "r", "at": iso(NOW)},
                {"pr": 7, "step": "Review", "reason": "r", "at": iso(NOW)},
                {"pr": None, "step": "Find PRs", "reason": "r", "at": "x"},
            ],
        }
        self.assertEqual([f["pr"] for f in runner.visible_step_failures(state)], [6, 7, None])


WEB, API = "acme/web", "acme/api"


def repo_pr(repo, number, hours_ago=1, **kw):
    raw = pr(number, hours_ago=hours_ago, **kw)
    raw["url"] = f"https://github.com/{repo}/pull/{number}"
    return raw


def writes_own_report(titles=()):
    return writes(lambda path: review_md(int(path.stem), titles=titles))


class ManyDesk(Desk):
    """A Desk watching several repos, each with its own folder under the shared reviews root."""

    def __init__(self, test, listed, steps=None, claude=None, failing=()):
        super().__init__(test, steps=steps, claude=claude)
        self.listed_by = listed
        self.failing = set(failing)
        self.gh_calls = []
        self.cfgs = [RunnerConfig(repo=r, checkout=self.root, reviews=repos.folder(self.shared, r),
                                  claude_bin=Path("claude"), linear_workspace="", my_login=lambda: "me")
                     for r in listed]

    def gh(self, argv):
        self.gh_calls.append(argv)
        repo = argv[argv.index("--repo") + 1]
        if repo in self.failing:
            raise StepFailed("gh exited 1: Could not resolve to a Repository")
        if argv[:2] == ["pr", "view"]:
            return json.dumps(repo_pr(repo, int(argv[2])))
        return json.dumps(self.listed_by[repo])

    def tick(self, now=NOW):
        return runner.tick(self.cfgs, self.calls(), self.flow_dir, now, self.shared)

    def folder(self, repo):
        return repos.folder(self.shared, repo)

    def state_of(self, repo):
        return runner.load_state(self.folder(repo))


def quiet_steps(find_settings=None):
    settings = dict(flow.DEFAULTS["find"], source="all")
    settings.update(find_settings or {})
    return [make_step("find", settings=settings), make_step("review"), make_step("notify", enabled=False)]


class SeveralRepos(unittest.TestCase):
    def setUp(self):
        for repo in (WEB, API, REPO):
            for n in range(1, 10):
                runner.IN_FLIGHT.release(K(n, repo))

    def test_old_open_prs_are_all_candidates_for_github_sources(self):
        desk = Desk(self, listed=[pr(5, hours_ago=24 * 30)], claude=FakeClaude(review=writes_own_report()),
                    steps=quiet_steps())
        self.assertEqual(desk.tick(), "flow: reviewed #5")
        self.assertIn("5", desk.state()["reviewed"])

    def test_two_repos_merge_oldest_first_and_cap_at_three(self):
        listed = {WEB: [repo_pr(WEB, 1, hours_ago=5), repo_pr(WEB, 2, hours_ago=1)],
                  API: [repo_pr(API, 3, hours_ago=4), repo_pr(API, 4, hours_ago=3), repo_pr(API, 5, hours_ago=2)]}
        desk = ManyDesk(self, listed, steps=quiet_steps(), claude=FakeClaude(review=writes_own_report()))
        self.assertEqual(desk.tick(), "flow: reviewed web #1, api #3, api #4; waiting: api #5, web #2")
        self.assertEqual(desk.state_of(WEB)["waiting"], [2])
        self.assertEqual(desk.state_of(API)["waiting"], [5])
        self.assertEqual(set(desk.state_of(WEB)["reviewed"]), {"1"})
        self.assertEqual(set(desk.state_of(API)["reviewed"]), {"3", "4"})
        self.assertTrue((desk.folder(WEB) / "1.md").exists())
        self.assertTrue((desk.folder(API) / "desk" / "3.json").exists())
        self.assertFalse((desk.folder(WEB) / "3.md").exists())
        self.assertFalse((desk.shared / "1.md").exists())
        self.assertEqual(set(desk.shared_state()), {"last_tick_at"})

    def test_same_number_in_two_repos_is_two_reviews(self):
        listed = {WEB: [repo_pr(WEB, 7)], API: [repo_pr(API, 7)]}
        desk = ManyDesk(self, listed, steps=quiet_steps(), claude=FakeClaude(review=writes_own_report()))
        self.assertEqual(desk.tick(), "flow: reviewed web #7, api #7")
        for repo in (WEB, API):
            self.assertTrue((desk.folder(repo) / "7.md").exists())
            self.assertIn(f"--repo {repo}", "\n".join(desk.claude.by_kind("review")))
        held = ManyDesk(self, {WEB: [repo_pr(WEB, 7)], API: [repo_pr(API, 7)]}, steps=quiet_steps(),
                        claude=FakeClaude(review=writes_own_report()))
        self.assertTrue(runner.IN_FLIGHT.claim(K(7, WEB), "try"))
        self.addCleanup(runner.IN_FLIGHT.release, K(7, WEB))
        self.assertEqual(held.tick(), "flow: reviewed api #7; busy web #7")
        self.assertEqual(held.state_of(WEB)["reviewed"], {})
        self.assertIn("7", held.state_of(API)["reviewed"])

    def test_failing_repo_is_isolated_and_alerts_hourly(self):
        steps = [make_step("find", settings=dict(flow.DEFAULTS["find"], source="all")), make_step("review"),
                 make_step("notify")]
        listed = {WEB: [repo_pr(WEB, 1)], API: []}
        desk = ManyDesk(self, listed, steps=steps, claude=FakeClaude(review=writes_own_report()), failing=[API])
        self.assertEqual(desk.tick(), "flow: reviewed web #1; Find PRs failed: api")
        stalled = "can't read open PRs for acme/api, watcher is stalled"
        self.assertEqual([m[2] for m in desk.mac if m[0] == "PR Review Desk"], [stalled])
        api_state = desk.state_of(API)
        self.assertEqual(api_state["step_failures"][0]["step"], "Find PRs")
        self.assertIn("Could not resolve", api_state["step_failures"][0]["reason"])
        self.assertEqual(api_state["find_error_notified_at"], NOW.isoformat())
        self.assertEqual(desk.state_of(WEB)["step_failures"], [])
        self.assertNotIn("find_error_notified_at", desk.state_of(WEB))
        desk.tick(NOW + timedelta(minutes=30))
        self.assertEqual(sum(1 for m in desk.mac if m[0] == "PR Review Desk"), 1)
        desk.tick(NOW + timedelta(minutes=61))
        self.assertEqual(sum(1 for m in desk.mac if m[0] == "PR Review Desk"), 2)
        desk.failing = {WEB, API}
        line = desk.tick(NOW + timedelta(minutes=70))
        self.assertTrue(line.startswith("flow: Find PRs failed (web: "), line)

    def test_slack_reads_once_and_routes_links_by_repo(self):
        t1, t2, t3 = (ts_of(NOW - timedelta(hours=h)) for h in (3, 2, 1))
        hits = [{"repo": WEB, "number": 1, "ts": t1}, {"repo": "ACME/API", "number": 2, "ts": t2},
                {"repo": "acme/other", "number": 3, "ts": t3}]
        reply = "```json\n" + json.dumps({"prs": hits, "newest_ts": t3}) + "\n```"
        claude = FakeClaude(review=writes_own_report(), find=[reply])
        desk = ManyDesk(self, {WEB: [], API: []}, claude=claude,
                        steps=quiet_steps({"source": "slack", "slack_channel": "#prs"}))
        self.assertEqual(desk.tick(), "flow: reviewed web #1, api #2")
        finds = claude.by_kind("find")
        self.assertEqual(len(finds), 1)
        for repo in (WEB, API):
            self.assertIn(f"github.com/{repo}/pull/(\\d+)", finds[0])
        self.assertIn('"repo": "<owner/name>"', finds[0])
        self.assertFalse(any("acme/other" in argv for argv in desk.gh_calls))
        self.assertEqual(desk.shared_state()["last_ts"], t3)
        for repo in (WEB, API):
            self.assertNotIn("last_ts", json.loads((desk.folder(repo) / "state.json").read_text()))

    def test_slack_holds_last_ts_for_the_earliest_waiting_hit_across_repos(self):
        base = NOW - timedelta(hours=10)
        stamps = {n: ts_of(base + timedelta(hours=n)) for n in range(1, 6)}
        hits = [{"repo": WEB if n % 2 else API, "number": n, "ts": ts} for n, ts in stamps.items()]
        reply = "```json\n" + json.dumps({"prs": hits, "newest_ts": stamps[5]}) + "\n```"
        desk = ManyDesk(self, {WEB: [], API: []}, claude=FakeClaude(review=writes_own_report(), find=[reply]),
                        steps=quiet_steps({"source": "slack", "slack_channel": "#prs"}))
        self.assertEqual(desk.tick(), "flow: reviewed web #1, api #2, web #3; waiting: api #4, web #5")
        last = float(desk.shared_state()["last_ts"])
        self.assertLess(last, float(stamps[4]))
        self.assertGreater(last, float(stamps[3]))

    def test_no_targets_is_not_run(self):
        desk = Desk(self, listed=[pr(5)], claude=FakeClaude(review=writes_own_report()), steps=quiet_steps())
        line = runner.tick([], desk.calls(), desk.flow_dir, NOW, desk.shared)
        self.assertEqual(line, "flow: not run (Add a repo to watch)")
        self.assertFalse((desk.shared / "state.json").exists())
        self.assertEqual(desk.claude.prompts, [])

    def test_preamble_names_the_repo(self):
        prompt = runner.build_prompt(make_step("review"), norm_pr(7), Path("/r/7.md"), "d", repo=WEB)
        self.assertIn(f"URL: https://github.com/{REPO}/pull/7\nRepository: {WEB}\n", prompt)
        self.assertIn(f"`gh pr diff 7 --repo {WEB}`", prompt)
        desk = ManyDesk(self, {API: [repo_pr(API, 7)]}, steps=quiet_steps(),
                        claude=FakeClaude(review=writes_own_report()))
        desk.tick()
        self.assertIn(f"Repository: {API}\n", desk.claude.by_kind("review")[0])

    def test_notify_title_names_the_repo(self):
        notify = make_step("notify", settings={"mac": True, "slack_dm": True, "slack_user": "@reviewer"})
        steps = [make_step("find", settings=dict(flow.DEFAULTS["find"], source="all")), make_step("review"), notify]
        claude = FakeClaude(review=writes(lambda path: review_md(7)))
        desk = ManyDesk(self, {WEB: [], API: [repo_pr(API, 7)]}, steps=steps, claude=claude)
        self.assertEqual(desk.tick(), "flow: reviewed api #7")
        self.assertEqual(desk.mac[0][0], "api #7: 2 critical")
        dm = claude.by_kind("notify")[0]
        self.assertIn("**api #7 PR 7** (Alice): <count> critical, ready for you", dm)
        self.assertIn(str(desk.folder(API) / "7.md"), dm)

    def test_keep_refuses_a_different_repo(self):
        desk = ManyDesk(self, {WEB: [], API: []}, claude=FakeClaude(review=writes_own_report(), double_check=lambda p: None))
        web, api = desk.cfgs
        self.assertTrue(runner.IN_FLIGHT.claim(K(5, API), "watcher"))
        self.addCleanup(runner.IN_FLIGHT.release, K(5, API))
        trial = runner.Trial(start_thread=lambda fn: fn())
        trial.start(web, desk.calls(), desk.flow_dir, 5)
        self.assertEqual((trial.status()["repo"], trial.status()["state"]), (WEB, "done"))
        with self.assertRaisesRegex(runner.RunnerError, "^the try ran on acme/web$"):
            trial.keep(api, desk.flow_dir)
        self.assertEqual(trial.status()["state"], "done")
        trial.keep(web, desk.flow_dir)
        self.assertTrue((desk.folder(WEB) / "5.md").exists())
        self.assertFalse((desk.folder(API) / "5.md").exists())
        self.assertIn("5", desk.state_of(WEB)["reviewed"])
        self.assertIsNone(trial.status()["repo"])

    def test_slack_holds_last_ts_for_a_repo_whose_find_failed(self):
        t1, t2 = ts_of(NOW - timedelta(hours=3)), ts_of(NOW - timedelta(hours=2))
        hits = [{"repo": API, "number": 1, "ts": t1}, {"repo": WEB, "number": 2, "ts": t2}]
        reply = "```json\n" + json.dumps({"prs": hits, "newest_ts": t2}) + "\n```"
        desk = ManyDesk(self, {WEB: [], API: []}, claude=FakeClaude(review=writes_own_report(), find=[reply]),
                        steps=quiet_steps({"source": "slack", "slack_channel": "#prs"}))
        desk.cfgs[1].my_login = lambda: (_ for _ in ()).throw(StepFailed("gh exited 1: no login"))
        self.assertEqual(desk.tick(), "flow: reviewed web #2; Find PRs failed: api")
        self.assertLess(float(desk.shared_state()["last_ts"]), float(t1))
