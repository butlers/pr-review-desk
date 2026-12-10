import datetime
import http.client
import json
import shutil
import subprocess
import tempfile
import threading
import unittest
from http.server import ThreadingHTTPServer
from pathlib import Path
from unittest import mock

import flow
import repos
import runner
import server

STARTER = Path(server.__file__).resolve().parent / "flow.starter"
HEAD = "a" * 40


class RecordingTrial:
    def __init__(self):
        self.started = []
        self.kept = []
        self.repo = None

    def start(self, cfg, calls, flow_dir, number):
        self.started.append((cfg, number))
        self.repo = cfg.repo
        return {"repo": cfg.repo, "number": number, "state": "running", "steps": []}

    def status(self):
        return {"repo": self.repo, "number": None, "state": "done", "steps": []}

    def keep(self, cfg, flow_dir):
        self.kept.append(cfg)
        return {"kept": cfg.repo}

    def discard(self):
        return None


class FakeGitHub:
    def __init__(self):
        self.calls = []
        self.names = {}
        self.open_prs = {}
        self.sizes = {}
        self.origins = {}

    def __call__(self, args, cwd=None, stdin=None, timeout=30):
        self.calls.append(args)
        if args[:2] == ["git", "-C"] and args[3:] == ["remote", "get-url", "origin"]:
            if args[2] not in self.origins:
                raise server.DeskError(502, "error: No such remote 'origin'")
            return self.origins[args[2]] + "\n"
        if args[:3] == ["gh", "repo", "view"]:
            name = self.names.get(args[3].lower())
            if name is None:
                raise server.DeskError(502, f"GraphQL: Could not resolve to a Repository with the name '{args[3]}'. (repository)")
            return json.dumps({"nameWithOwner": name})
        if args[:3] == ["gh", "pr", "list"]:
            repo = args[args.index("--repo") + 1].lower()
            return json.dumps([{"number": n, "state": "OPEN", "headRefOid": HEAD} for n in self.open_prs.get(repo, ())])
        if args[:3] == ["gh", "pr", "list"]:
            return "[]"
        if args[:3] == ["gh", "pr", "view"]:
            return json.dumps({"state": "OPEN", "isDraft": False, "reviewDecision": "", "headRefOid": HEAD, "baseRefName": "main"})
        if args[:3] == ["gh", "api", "graphql"]:
            return json.dumps({"data": {"repository": {f"pr{n}": size for n, size in self.sizes.items()}}})
        if args[:2] == ["gh", "api"] and "--method" in args:
            return json.dumps({"html_url": f"https://github.com/{args[2]}", "submitted_at": "2026-12-09T10:00:00Z"})
        return ""


class ServerReposTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        self.flow_dir = self.root / "flow"
        shutil.copytree(STARTER, self.flow_dir)
        self.reviews_root = self.root / "reviews"
        self.reviews_root.mkdir()
        self.clones = self.root / "clones"
        self.trial = RecordingTrial()
        self.github = FakeGitHub()
        self.threads = []
        self.clone_runs = []
        self.clone_error = ""
        self.httpd = ThreadingHTTPServer(("127.0.0.1", 0), server.Handler)
        self.port = self.httpd.server_address[1]
        hosts = {f"127.0.0.1:{self.port}"}
        for name, value in {
            "FLOW_DIR": self.flow_dir,
            "STARTER_DIR": STARTER,
            "REVIEWS_ROOT": self.reviews_root,
            "CLONES_ROOT": self.clones,
            "WATCHER_LOG": self.root / "watcher.log",
            "USER_SKILLS": self.root / "skills",
            "RUNNER": "flow",
            "REPO": "",
            "REPO_CHECKOUT": "",
            "ALLOWED_HOSTS": hosts,
            "ALLOWED_ORIGINS": {f"http://{h}" for h in hosts},
            "_run": self.github,
            "CLONES": server.Clones(start_thread=self.threads.append, run=self.fake_clone),
            "github_login": lambda: "me",
            "runner_calls": lambda: runner.Calls(gh=lambda a: "", git=lambda *a, **k: "", claude=lambda *a: "", notify_mac=lambda *a: None),
        }.items():
            patcher = mock.patch.object(server, name, value)
            patcher.start()
            self.addCleanup(patcher.stop)
        for cache in (server._status_cache, server._pr_states, server._my_verdicts):
            patcher = mock.patch.dict(cache, clear=True)
            patcher.start()
            self.addCleanup(patcher.stop)
        trial_patch = mock.patch.object(runner, "TRIAL", self.trial)
        trial_patch.start()
        self.addCleanup(trial_patch.stop)
        threading.Thread(target=self.httpd.serve_forever, kwargs={"poll_interval": 0.05}, daemon=True).start()
        self.addCleanup(self.httpd.server_close)
        self.addCleanup(self.httpd.shutdown)

    def request(self, method, path, body=None):
        conn = http.client.HTTPConnection("127.0.0.1", self.port, timeout=10)
        headers = {"Content-Type": "application/json", "X-Desk-Token": server.SESSION_TOKEN}
        conn.request(method, path, body=json.dumps(body).encode() if body is not None else None, headers=headers)
        response = conn.getresponse()
        raw = response.read()
        conn.close()
        try:
            return response.status, json.loads(raw)
        except ValueError:
            return response.status, raw.decode()

    def fake_clone(self, args, **kwargs):
        self.clone_runs.append(args)
        if self.clone_error:
            Path(args[4]).mkdir(parents=True)
            return subprocess.CompletedProcess(args, 1, "", self.clone_error)
        (Path(args[4]) / ".git").mkdir(parents=True)
        return subprocess.CompletedProcess(args, 0, "", "")

    def run_clones(self):
        while self.threads:
            self.threads.pop(0)()

    def entries(self):
        return flow.find_entries(self.flow_dir)

    def list_repos(self, *entries):
        flow.set_find_entries(self.flow_dir, list(entries))

    def save_review(self, repo, number, critical=()):
        folder = repos.folder(self.reviews_root, repo)
        (folder / "desk").mkdir(parents=True, exist_ok=True)
        review = {"number": number, "head": HEAD, "reviewed_at": "2026-12-09T09:00:00+00:00",
                  "critical": [{"title": "t", "file": "a.py", "line": 1, "comment": "c"} for _ in critical]}
        (folder / "desk" / f"{number}.json").write_text(json.dumps(review))
        return folder

    def clone(self, repo):
        path = self.clones / repos.key(repo)
        (path / ".git").mkdir(parents=True)
        return path

    def test_reviews_from_two_repos_with_the_same_number_are_both_listed_with_keys(self):
        self.list_repos(repos.Entry("acme/Web"), repos.Entry("acme/api"))
        self.save_review("acme/Web", 7)
        self.save_review("acme/api", 7)
        status, reviews = self.request("GET", "/api/reviews")
        self.assertEqual(status, 200)
        self.assertEqual(sorted((r["key"], r["repo"], r["number"], r["watched"]) for r in reviews),
                         [("acme/Web#7", "acme/Web", 7, True), ("acme/api#7", "acme/api", 7, True)])
        listed = [c[c.index("--repo") + 1] for c in self.github.calls if c[:3] == ["gh", "pr", "list"]]
        self.assertEqual(sorted(listed), ["acme/Web", "acme/api"])

    def test_actions_route_to_their_own_repo(self):
        self.list_repos(repos.Entry("acme/web"), repos.Entry("acme/api"))
        web = self.save_review("acme/web", 7, critical=[1])
        api = self.save_review("acme/api", 7, critical=[1])
        status, _ = self.request("POST", "/api/pr/acme/api/7/approve", {"body": "lgtm"})
        self.assertEqual(status, 200)
        posts = [c for c in self.github.calls if "--method" in c]
        self.assertEqual([c[2] for c in posts], ["repos/acme/api/pulls/7/reviews"])
        view = next(c for c in self.github.calls if c[:3] == ["gh", "pr", "view"])
        self.assertEqual(view[view.index("--repo") + 1], "acme/api")
        (api / "7.desk.json").unlink()
        status, _ = self.request("POST", "/api/pr/acme/api/7/items/0", {"body": "edited"})
        self.assertEqual(status, 200)
        self.assertEqual(json.loads((api / "7.desk.json").read_text())["items"]["0"]["body"], "edited")
        self.assertFalse((web / "7.desk.json").exists())

    def test_reviews_carry_the_pr_size_from_github_when_it_reports_one(self):
        self.list_repos(repos.Entry("acme/web"))
        self.save_review("acme/web", 7)
        self.save_review("acme/web", 8)
        self.github.open_prs = {"acme/web": (7, 8)}
        self.github.sizes = {7: {"additions": 1678, "deletions": 642, "changedFiles": 48}}
        status, reviews = self.request("GET", "/api/reviews")
        self.assertEqual(status, 200)
        self.assertEqual({r["number"]: r["size"] for r in reviews},
                         {7: {"additions": 1678, "deletions": 642, "files": 48}, 8: None})

    def test_a_submitted_review_is_recorded_so_the_desk_can_confirm_it(self):
        self.list_repos(repos.Entry("acme/web"))
        self.save_review("acme/web", 7)
        for event, approved in (("REQUEST_CHANGES", False), ("APPROVE", True)):
            with self.subTest(event=event):
                status, desk = self.request("POST", "/api/pr/acme/web/7/review", {"event": event, "body": "see inline"})
                self.assertEqual(status, 200)
                self.assertEqual(desk["last_review"], {"event": event, "url": "https://github.com/repos/acme/web/pulls/7/reviews",
                                                       "at": "2026-12-09T10:00:00Z"})
                self.assertEqual("approved_url" in desk, approved)

    def test_unknown_repo_route_is_404(self):
        self.list_repos(repos.Entry("acme/web"))
        self.save_review("acme/web", 7)
        status, data = self.request("POST", "/api/pr/acme/nope/7/approve", {})
        self.assertEqual((status, data["error"]), (404, "acme/nope isn't a repo the desk knows"))
        self.assertEqual(self.request("GET", "/api/pr/acme/nope/7/status")[0], 404)
        self.assertEqual([c for c in self.github.calls if "--method" in c], [])
        self.assertEqual(self.request("GET", "/api/pr/ACME/Web/7/status")[0], 200)
        status, data = self.request("POST", "/api/pr/acme/web/9/items/0", {"body": "x"})
        self.assertEqual((status, data["error"]), (404, "no review saved for acme/web #9"))

    def test_removed_repo_reviews_still_list_as_not_watched(self):
        self.list_repos(repos.Entry("acme/web"))
        self.clone("acme/web")
        self.clone("acme/old")
        self.save_review("acme/old", 3)
        _, reviews = self.request("GET", "/api/reviews")
        self.assertEqual([(r["key"], r["watched"]) for r in reviews], [("acme/old#3", False)])
        self.assertEqual([c.repo for c in server.runner_targets()], ["acme/web"])
        status, data = self.request("GET", "/api/pr/acme/old/3/diff")
        self.assertEqual((status, data["head"]), (200, HEAD))
        self.assertTrue((repos.folder(self.reviews_root, "acme/old") / "diffs" / f"3-{HEAD}.json").exists())

    def test_runner_targets_skip_disabled_and_uncloned_repos(self):
        tool = self.root / "elsewhere" / "tool"
        (tool / ".git").mkdir(parents=True)
        self.list_repos(repos.Entry("acme/web"), repos.Entry("acme/api"), repos.Entry("acme/lib", enabled=False),
                        repos.Entry("acme/tool", checkout=str(tool)))
        self.clone("acme/web")
        self.clone("acme/lib")
        (self.clones / "acme" / "api").mkdir(parents=True)
        configs = server.runner_targets()
        self.assertEqual([(c.repo, c.checkout, c.reviews) for c in configs], [
            ("acme/web", self.clones / "acme" / "web", repos.folder(self.reviews_root, "acme/web")),
            ("acme/tool", tool, repos.folder(self.reviews_root, "acme/tool")),
        ])

    def test_step_failures_merge_every_repo_newest_first(self):
        self.list_repos(repos.Entry("acme/web"), repos.Entry("acme/api"))
        for repo, ats in (("acme/web", ("10", "08")), ("acme/api", ("09", "07"))):
            folder = repos.folder(self.reviews_root, repo)
            folder.mkdir(parents=True)
            failures = [{"pr": 1, "step": "Review", "reason": "r", "at": f"2026-12-09T{at}:00:00+00:00"} for at in ats]
            (folder / "state.json").write_text(json.dumps({"step_failures": failures}))
        merged = server.recent_step_failures()
        self.assertEqual([(f["repo"], f["at"][11:13]) for f in merged], [("acme/web", "10"), ("acme/api", "09"), ("acme/web", "08")])

    def without_repos_key(self):
        find = self.flow_dir / "01-find.md"
        find.write_text("\n".join(l for l in find.read_text().split("\n") if not l.startswith("repos:")))

    def test_startup_seeds_from_config_and_migrates_once(self):
        self.without_repos_key()
        (self.reviews_root / "12.md").write_text("# PR #12")
        (self.reviews_root / "desk").mkdir()
        (self.reviews_root / "desk" / "12.json").write_text("{}")
        checkout = str(self.root / "work")
        now = datetime.datetime(2026, 12, 9, 10, 0, 0)
        with mock.patch.object(server, "REPO", "acme/web"), mock.patch.object(server, "REPO_CHECKOUT", checkout):
            server.startup(now)
            self.assertEqual(flow.find_entries(self.flow_dir), [repos.Entry("acme/web", checkout, True)])
            web = repos.folder(self.reviews_root, "acme/web")
            self.assertEqual(((web / "12.md").read_text(), (web / "desk" / "12.json").exists()), ("# PR #12", True))
            self.assertFalse((self.reviews_root / "12.md").exists())
            self.list_repos(repos.Entry("acme/api"), repos.Entry("acme/web"))
            (self.reviews_root / "13.md").write_text("# PR #13")
            server.startup(now + datetime.timedelta(minutes=5))
        self.assertEqual([e.repo for e in flow.find_entries(self.flow_dir)], ["acme/api", "acme/web"])
        self.assertTrue((self.reviews_root / "13.md").exists())
        self.assertEqual(len(list(self.root.glob("reviews.bak-*"))), 1)

    def test_startup_without_a_repo_moves_nothing(self):
        self.without_repos_key()
        (self.reviews_root / "12.md").write_text("# PR #12")
        server.startup(datetime.datetime(2026, 12, 9, 10, 0, 0))
        self.assertEqual(flow.find_entries(self.flow_dir), [])
        self.assertTrue((self.reviews_root / "12.md").exists())
        self.assertFalse((self.reviews_root / "repos").exists())
        self.assertEqual(list(self.root.glob("reviews.bak-*")), [])

    def test_try_needs_a_repo_when_several_are_listed(self):
        self.list_repos(repos.Entry("acme/web"), repos.Entry("acme/api"))
        self.clone("acme/web")
        self.clone("acme/api")
        status, data = self.request("POST", "/api/flow/try", {"number": 7})
        self.assertEqual((status, data["error"]), (400, "Pick a repo"))
        status, data = self.request("POST", "/api/flow/try", {"repo": "https://github.com/acme/API", "number": 7})
        self.assertEqual((status, data["repo"]), (200, "acme/api"))
        self.assertEqual([(c.repo, c.reviews, n) for c, n in self.trial.started],
                         [("acme/api", repos.folder(self.reviews_root, "acme/api"), 7)])
        self.assertEqual(self.request("POST", "/api/flow/try", {"repo": "acme/nope", "number": 7})[0], 404)
        status, data = self.request("POST", "/api/flow/try/keep", {})
        self.assertEqual((status, data), (200, {"kept": "acme/api"}))
        self.assertEqual(self.trial.kept[0].reviews, repos.folder(self.reviews_root, "acme/api"))

    def test_try_without_a_checkout_says_so(self):
        self.list_repos(repos.Entry("acme/web"))
        status, data = self.request("POST", "/api/flow/try", {"number": 7})
        self.assertEqual((status, data["error"]), (409, "acme/web has no checkout yet"))
        self.assertEqual(self.trial.started, [])


    def test_pr_watch_runs_on_the_config_repo_not_the_first_listed(self):
        self.list_repos(repos.Entry("acme/api"), repos.Entry("acme/web"))
        self.clone("acme/api")
        web_checkout = self.clone("acme/web")
        (self.reviews_root / "desk").mkdir()
        (self.reviews_root / "desk" / "8.json").write_text("{}")
        done = subprocess.CompletedProcess([], 0, stdout="pr-watch: reviewed #8\n", stderr="")
        with mock.patch.object(server, "RUNNER", "pr-watch"), mock.patch.object(server, "REPO", "ACME/Web"), \
                mock.patch.object(server.subprocess, "run", return_value=done) as run:
            server.Watcher()._tick()
        self.assertEqual(run.call_args[1]["cwd"], web_checkout)
        self.assertTrue((repos.folder(self.reviews_root, "acme/web") / "desk" / "8.json").exists())
        self.assertFalse((repos.folder(self.reviews_root, "acme/api") / "desk" / "8.json").exists())

    def test_pr_watch_needs_the_config_repo_listed_and_enabled(self):
        self.list_repos(repos.Entry("acme/api"))
        self.clone("acme/api")
        cases = (("acme/web", "pr-watch: add acme/web to the repo list"), ("", 'pr-watch: set "repo" in desk.config.json'))
        for repo, line in cases:
            with self.subTest(repo=repo), mock.patch.object(server, "RUNNER", "pr-watch"), \
                    mock.patch.object(server, "REPO", repo), mock.patch.object(server.subprocess, "run") as run:
                watcher = server.Watcher()
                watcher._tick()
                run.assert_not_called()
                self.assertEqual((watcher.last_result, watcher.last_exit), (line, 1))

    def test_try_refuses_a_removed_repo(self):
        self.list_repos(repos.Entry("acme/web"))
        self.clone("acme/old")
        self.save_review("acme/old", 3)
        status, data = self.request("POST", "/api/flow/try", {"repo": "acme/old", "number": 3})
        self.assertEqual((status, data["error"]), (400, "acme/old isn't an enabled repo in the list"))
        self.assertEqual(self.trial.started, [])

    def test_add_normalises_checks_github_and_starts_a_clone(self):
        self.github.names = {"acme/web": "acme/web"}
        self.github.open_prs = {"acme/web": (4, 5)}
        (self.reviews_root / "12.md").write_text("# PR #12")
        status, data = self.request("POST", "/api/repos/add", {"repo": "https://github.com/acme/WEB.git", "checkout": ""})
        self.assertEqual(status, 200, data)
        self.assertIn(["gh", "repo", "view", "acme/WEB", "--json", "nameWithOwner"], self.github.calls)
        self.assertEqual(data, {"login": "me", "repos": [{
            "repo": "acme/web", "checkout": "", "managed": True, "enabled": True, "watched": True,
            "status": {"state": "cloning", "error": ""}, "open": None}]})
        self.assertEqual(self.entries(), [repos.Entry("acme/web")])
        self.assertEqual((repos.folder(self.reviews_root, "acme/web") / "12.md").read_text(), "# PR #12")
        self.run_clones()
        temp = self.clones / "acme" / ".web.cloning-tmp"
        self.assertEqual(self.clone_runs, [["gh", "repo", "clone", "acme/web", str(temp), "--", "--filter=blob:none"]])
        self.assertFalse(temp.exists())
        _, data = self.request("GET", "/api/repos")
        self.assertEqual((data["repos"][0]["status"], data["repos"][0]["open"]), ({"state": "ready", "error": ""}, 2))
        self.assertEqual([c.repo for c in server.runner_targets()], ["acme/web"])

    def test_add_refuses_duplicates_and_shared_checkouts(self):
        work = self.root / "work"
        (work / ".git").mkdir(parents=True)
        self.list_repos(repos.Entry("acme/web", checkout=str(work)))
        self.github.names = {"acme/web": "acme/web", "acme/api": "acme/api"}
        missing = self.root / "nowhere"
        cases = (
            ({"repo": "ACME/web"}, "acme/web is already listed"),
            ({"repo": "acme/api", "checkout": str(work)}, "acme/web already uses that checkout"),
            ({"repo": "acme/api", "checkout": str(missing)}, f"{missing} isn't a git checkout"),
            ({"repo": "acme"}, repos.BAD_REPO),
        )
        for body, error in cases:
            with self.subTest(error=error):
                status, data = self.request("POST", "/api/repos/add", body)
                self.assertEqual((status, data["error"]), (400, error))
        self.assertEqual(self.entries(), [repos.Entry("acme/web", str(work))])
        self.assertEqual(self.threads, [])
        self.list_repos(repos.Entry("acme/web", checkout=str(missing)))
        _, data = self.request("GET", "/api/repos")
        self.assertEqual((data["repos"][0]["managed"], data["repos"][0]["status"]),
                         (False, {"state": "error", "error": f"{missing} isn't a git checkout"}))

    def test_add_passes_githubs_error_through(self):
        status, data = self.request("POST", "/api/repos/add", {"repo": "acme/nope"})
        self.assertEqual((status, data["error"]), (400, "GraphQL: Could not resolve to a Repository with the name 'acme/nope'. (repository)"))
        self.assertEqual((self.entries(), self.threads), ([], []))

    def test_add_checks_an_explicit_checkout_is_a_clone_of_that_repo(self):
        self.github.names = {"acme/api": "acme/api"}
        web_clone = self.root / "code" / "web"
        (web_clone / ".git").mkdir(parents=True)
        bare = self.root / "code" / "bare"
        (bare / ".git").mkdir(parents=True)
        self.github.origins[str(web_clone)] = "git@github.com:acme/web.git"
        status, data = self.request("POST", "/api/repos/add", {"repo": "acme/api", "checkout": str(web_clone)})
        self.assertEqual((status, data["error"]), (400, f"{web_clone} is a clone of acme/web, not acme/api"))
        status, data = self.request("POST", "/api/repos/add", {"repo": "acme/api", "checkout": str(bare)})
        self.assertEqual((status, data["error"]), (400, f"{bare} has no origin remote, so it can't be checked against acme/api"))
        self.assertEqual(self.entries(), [])
        self.github.origins[str(web_clone)] = "https://github.com/ACME/Api.git"
        status, data = self.request("POST", "/api/repos/add", {"repo": "acme/api", "checkout": str(web_clone)})
        self.assertEqual(status, 200)
        self.assertEqual(self.entries(), [repos.Entry("acme/api", str(web_clone))])

    def test_origin_urls_in_every_github_form_name_the_repo(self):
        for url in ("git@github.com:acme/web.git", "ssh://git@github.com/acme/web.git", "https://github.com/acme/web.git", "https://github.com/acme/web"):
            with self.subTest(url=url):
                self.assertEqual(server.origin_repo(url), "acme/web")

    def test_reviews_point_at_the_report_in_their_repo_folder(self):
        folder = self.save_review("acme/web", 12)
        doc = json.loads((folder / "desk" / "12.json").read_text())
        (folder / "desk" / "12.json").write_text(json.dumps({**doc, "report_path": "~/.claude/pr-reviews/12.md"}))
        self.list_repos(repos.Entry("acme/web"))
        _, reviews = self.request("GET", "/api/reviews")
        self.assertEqual([r["report_path"] for r in reviews], [str(folder / "12.md")])

    def test_toggle_and_remove_keep_the_folder(self):
        self.list_repos(repos.Entry("acme/web"), repos.Entry("acme/api", enabled=False))
        web_clone = self.clone("acme/web")
        self.save_review("acme/web", 3)
        _, data = self.request("GET", "/api/repos")
        self.assertEqual([r["status"]["state"] for r in data["repos"]], ["ready", "missing"])
        status, data = self.request("POST", "/api/repos/toggle", {"repo": "acme/api", "enabled": True})
        self.assertEqual((status, data["repos"][1]["enabled"], data["repos"][1]["status"]["state"]), (200, True, "cloning"))
        self.assertEqual(len(self.threads), 1)
        status, data = self.request("POST", "/api/repos/toggle", {"repo": "acme/web", "enabled": False})
        self.assertEqual((status, data["repos"][0]["enabled"]), (200, False))
        self.assertEqual(self.request("POST", "/api/repos/toggle", {"repo": "acme/web", "enabled": "yes"})[1]["error"], "enabled must be true or false")
        self.assertEqual(self.request("POST", "/api/repos/toggle", {"repo": "acme/lib", "enabled": True}), (404, {"error": "acme/lib isn't listed"}))
        status, data = self.request("POST", "/api/repos/remove", {"repo": "acme/web"})
        self.assertEqual(status, 200)
        self.assertEqual([(r["repo"], r["watched"]) for r in data["repos"]], [("acme/api", True), ("acme/web", False)])
        self.assertEqual([e.repo for e in self.entries()], ["acme/api"])
        self.assertTrue((repos.folder(self.reviews_root, "acme/web") / "desk" / "3.json").exists())
        self.assertTrue((web_clone / ".git").exists())
        _, reviews = self.request("GET", "/api/reviews")
        self.assertEqual([(r["key"], r["watched"]) for r in reviews], [("acme/web#3", False)])

    def test_clone_failure_shows_error_and_retry_restarts(self):
        self.list_repos(repos.Entry("acme/web"))
        self.clone_error = "x" * 400 + "repository not found"
        server.CLONES.ensure(server.target("acme", "web"))
        self.run_clones()
        _, data = self.request("GET", "/api/repos")
        status = data["repos"][0]["status"]
        self.assertEqual(status["state"], "error")
        self.assertEqual(status["error"], self.clone_error[-300:])
        self.assertFalse((self.clones / "acme" / ".web.cloning-tmp").exists())
        self.assertFalse((self.clones / "acme" / "web").exists())
        self.clone_error = ""
        status, data = self.request("POST", "/api/repos/retry", {"repo": "acme/web"})
        self.assertEqual((status, data["repos"][0]["status"]["state"]), (200, "cloning"))
        self.run_clones()
        self.assertEqual(self.request("GET", "/api/repos")[1]["repos"][0]["status"], {"state": "ready", "error": ""})
        self.assertEqual(len(self.clone_runs), 2)

    def test_startup_clones_enabled_desk_managed_repos_only(self):
        work = self.root / "work"
        self.list_repos(repos.Entry("acme/web"), repos.Entry("acme/api", enabled=False), repos.Entry("acme/tool", checkout=str(work)))
        server.startup(datetime.datetime(2026, 12, 9, 10, 0, 0))
        self.run_clones()
        self.assertEqual([run[3] for run in self.clone_runs], ["acme/web"])

    def test_pr_watch_says_when_the_config_repo_is_switched_off(self):
        self.list_repos(repos.Entry("acme/web", enabled=False))
        with mock.patch.object(server, "RUNNER", "pr-watch"), mock.patch.object(server, "REPO", "acme/web"), \
                mock.patch.object(server.subprocess, "run") as run:
            watcher = server.Watcher()
            watcher._tick()
        run.assert_not_called()
        self.assertEqual(watcher.last_result, "pr-watch: acme/web is switched off in the repo list")

    def test_a_crashing_sweep_never_leaves_the_watcher_running(self):
        self.list_repos(repos.Entry("acme/web"))
        self.clone("acme/web")
        done = subprocess.CompletedProcess([], 0, stdout="pr-watch: reviewed #3\n", stderr="")
        with mock.patch.object(server, "RUNNER", "pr-watch"), mock.patch.object(server, "REPO", "acme/web"), \
                mock.patch.object(server.subprocess, "run", return_value=done), \
                mock.patch.object(repos, "sweep", side_effect=ValueError("bad state")):
            watcher = server.Watcher()
            watcher.running_since = 1.0
            watcher._tick()
        self.assertIsNone(watcher.running_since)
        self.assertIn("bad state", (self.root / "watcher.log").read_text())

if __name__ == "__main__":
    unittest.main()
