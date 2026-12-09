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

import runner
import server

STARTER = Path(server.__file__).resolve().parent / "flow.starter"


class FakeTrial:
    def __init__(self, start_error=None):
        self.start_error = start_error
        self.started = []

    def start(self, cfg, calls, flow_dir, number):
        if self.start_error:
            raise self.start_error
        self.started.append((cfg, calls, flow_dir, number))
        return {"number": number, "state": "running", "steps": []}

    def status(self):
        return {"number": None, "state": "idle", "steps": []}

    def keep(self, cfg, flow_dir):
        raise runner.RunnerError("nothing to keep")

    def discard(self):
        return None


class ServerFlowTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        root = Path(self.tmp.name)
        self.flow_dir = root / "flow"
        shutil.copytree(STARTER, self.flow_dir)
        self.reviews = root / "reviews"
        self.reviews.mkdir()
        self.skills = root / "skills"
        self.trial = FakeTrial()
        self.httpd = ThreadingHTTPServer(("127.0.0.1", 0), server.Handler)
        port = self.httpd.server_address[1]
        hosts = {f"127.0.0.1:{port}"}
        for name, value in {
            "FLOW_DIR": self.flow_dir,
            "STARTER_DIR": STARTER,
            "REVIEWS": self.reviews,
            "WATCH_STATE": self.reviews / "state.json",
            "WATCHER_LOG": root / "watcher.log",
            "USER_SKILLS": self.skills,
            "REPO_CHECKOUT": root / "checkout",
            "RUNNER": "flow",
            "ALLOWED_HOSTS": hosts,
            "ALLOWED_ORIGINS": {f"http://{h}" for h in hosts},
            "runner_calls": lambda: runner.Calls(gh=lambda a: "", git=lambda *a, **k: "", claude=lambda *a: "", notify_mac=lambda *a: None),
        }.items():
            patcher = mock.patch.object(server, name, value)
            patcher.start()
            self.addCleanup(patcher.stop)
        trial_patch = mock.patch.object(runner, "TRIAL", self.trial)
        trial_patch.start()
        self.addCleanup(trial_patch.stop)
        thread = threading.Thread(target=self.httpd.serve_forever, kwargs={"poll_interval": 0.05}, daemon=True)
        thread.start()
        self.addCleanup(self.httpd.server_close)
        self.addCleanup(self.httpd.shutdown)
        self.port = port

    def request(self, method, path, body=None, token=True):
        conn = http.client.HTTPConnection("127.0.0.1", self.port, timeout=10)
        headers = {"Content-Type": "application/json"}
        if token:
            headers["X-Desk-Token"] = server.SESSION_TOKEN
        payload = json.dumps(body).encode() if body is not None else None
        conn.request(method, path, body=payload, headers=headers)
        response = conn.getresponse()
        raw = response.read()
        conn.close()
        try:
            return response.status, json.loads(raw)
        except ValueError:
            return response.status, raw.decode()

    def test_open_in_ghostty_starts_claude_on_the_report_in_the_checkout(self):
        (self.reviews / "42.md").write_text("# PR #42: x\n")
        checkout = Path(self.tmp.name) / "checkout"
        checkout.mkdir()
        app = Path(self.tmp.name) / "Ghostty.app"
        app.mkdir()
        runs = []
        fake_run = lambda argv, **kw: runs.append(argv) or subprocess.CompletedProcess(argv, 0, "", "")
        with mock.patch.object(server, "GHOSTTY_APP", app), mock.patch.object(server.subprocess, "run", fake_run):
            status, data = self.request("POST", "/api/pr/42/terminal", {})
            missing_status, missing = self.request("POST", "/api/pr/7/terminal", {})
            forbidden_status, _ = self.request("POST", "/api/pr/42/terminal", {}, token=False)
        self.assertEqual((status, data), (200, {"opened": 42}))
        self.assertEqual(len(runs), 1)
        argv = runs[0]
        self.assertEqual(argv[:4], ["open", "-na", str(app), "--args"])
        self.assertIn(f"--working-directory={checkout}", argv)
        self.assertEqual(argv[-3:-1], ["-e", str(server.CLAUDE_BIN)])
        self.assertIn(str(self.reviews / "42.md"), argv[-1])
        self.assertIn("refs/desk/pr/42", argv[-1])
        self.assertEqual(missing_status, 404)
        self.assertIn("#7", missing["error"])
        self.assertEqual(forbidden_status, 403)

    def test_open_in_ghostty_explains_when_ghostty_is_missing(self):
        (self.reviews / "42.md").write_text("# PR #42: x\n")
        with mock.patch.object(server, "GHOSTTY_APP", Path(self.tmp.name) / "nope.app"), mock.patch.object(server.subprocess, "run") as run:
            status, data = self.request("POST", "/api/pr/42/terminal", {})
        self.assertEqual(status, 409)
        self.assertIn("ghostty_app", data["error"])
        run.assert_not_called()

    def files(self):
        return sorted(p.name for p in self.flow_dir.glob("*.md"))

    def test_get_flow_returns_steps_and_contracts(self):
        status, data = self.request("GET", "/api/flow")
        self.assertEqual(status, 200)
        self.assertEqual([s["name"] for s in data["steps"]], ["Find PRs", "Review", "Double-check", "Notify"])
        self.assertEqual(data["steps"][0]["settings"]["source"], "review-requested")
        self.assertEqual(data["errors"], [])
        self.assertIsNone(data["problem"])
        self.assertEqual(set(data["contracts"]), set(runner.contracts()))
        self.assertIsNotNone(datetime.datetime.fromisoformat(data["edited_at"]))

    def test_get_flow_reports_unparseable_file_and_problem(self):
        (self.flow_dir / "03-double-check.md").write_text("not front matter")
        status, data = self.request("GET", "/api/flow")
        self.assertEqual(status, 200)
        self.assertEqual([e["file"] for e in data["errors"]], ["03-double-check.md"])
        self.assertIn("03-double-check.md", data["problem"])

    def test_post_without_token_forbidden(self):
        before = (self.flow_dir / "02-review.md").read_text()
        status, _ = self.request("POST", "/api/flow/steps/02-review.md", {"instructions": "x"}, token=False)
        self.assertEqual(status, 403)
        self.assertEqual((self.flow_dir / "02-review.md").read_text(), before)

    def test_bad_step_filename_rejected(self):
        for bad in ("../x.md", "02-Review.md", "2-review.md", "02-review.txt"):
            with self.subTest(bad=bad):
                status, data = self.request("POST", f"/api/flow/steps/{bad}", {"instructions": "x"})
                self.assertEqual(status, 400)
        self.assertFalse((self.flow_dir.parent / "x.md").exists())

    def test_save_step_returns_saved_step(self):
        status, data = self.request("POST", "/api/flow/steps/02-review.md", {"instructions": "Look hard.\n---\nok: yes", "skills": ["a"]})
        self.assertEqual(status, 200)
        self.assertEqual(data["instructions"], "Look hard.\n---\nok: yes")
        _, flow_data = self.request("GET", "/api/flow")
        self.assertEqual(flow_data["steps"][1]["skills"], ["a"])

    def test_save_step_error_is_400_with_reason(self):
        status, data = self.request("POST", "/api/flow/steps/02-review.md", {"enabled": "yes"})
        self.assertEqual(status, 400)
        self.assertEqual(data["error"], "enabled must be true or false")

    def test_save_missing_step_is_400(self):
        status, data = self.request("POST", "/api/flow/steps/09-nope.md", {"enabled": True})
        self.assertEqual(status, 400)
        self.assertEqual(data["error"], "no such step file")

    def test_invalid_order_400_with_reason(self):
        before = self.files()
        order = ["01-find.md", "03-double-check.md", "02-review.md", "04-notify.md"]
        status, data = self.request("POST", "/api/flow/order", {"files": order})
        self.assertEqual(status, 400)
        self.assertEqual(data["error"], "Review must come right after Find PRs")
        self.assertEqual(self.files(), before)

    def test_add_then_reorder_then_delete(self):
        status, added = self.request("POST", "/api/flow/add", {})
        self.assertEqual(status, 200)
        self.assertEqual(added["kind"], "custom")
        self.assertIn(added["file"], self.files())
        order = ["01-find.md", "02-review.md", added["file"], "03-double-check.md", "05-notify.md"]
        status, reordered = self.request("POST", "/api/flow/order", {"files": order})
        self.assertEqual(status, 200)
        self.assertEqual([s["kind"] for s in reordered["steps"]], ["find", "review", "custom", "double-check", "notify"])
        custom = reordered["steps"][2]["file"]
        status, _ = self.request("POST", "/api/flow/delete", {"file": custom})
        self.assertEqual(status, 200)
        self.assertNotIn(custom, self.files())

    def test_delete_builtin_refused(self):
        status, data = self.request("POST", "/api/flow/delete", {"file": "03-double-check.md"})
        self.assertEqual(status, 400)
        self.assertEqual(data["error"], "built-in steps can't be deleted")

    def test_reset_returns_backup_path(self):
        (self.flow_dir / "02-review.md").write_text("broken")
        status, data = self.request("POST", "/api/flow/reset", {})
        self.assertEqual(status, 200)
        self.assertEqual(Path(data["backup"]).joinpath("02-review.md").read_text(), "broken")
        self.assertEqual(self.files(), sorted(p.name for p in STARTER.glob("*.md")))

    def test_open_runs_open_on_flow_dir(self):
        with mock.patch.object(server.subprocess, "run") as run:
            status, data = self.request("POST", "/api/flow/open", {})
        self.assertEqual(status, 200)
        self.assertEqual(data, {"opened": True})
        self.assertEqual(run.call_args[0][0], ["open", str(self.flow_dir)])

    def test_long_instructions_accepted_up_to_64k(self):
        text = "é\n" * 32_000
        status, data = self.request("POST", "/api/flow/steps/02-review.md", {"instructions": text})
        self.assertEqual(status, 200)
        self.assertEqual(data["instructions"], text)
        status, data = self.request("POST", "/api/flow/steps/02-review.md", {"instructions": text + "x"})
        self.assertEqual(status, 400)
        self.assertIn("64000", data["error"])

    def test_pr_routes_keep_comment_limit(self):
        status, data = self.request("POST", "/api/pr/1/items/0", {"body": "x" * (server.MAX_COMMENT_CHARS + 1)})
        self.assertEqual(status, 400)
        self.assertEqual(data["error"], f"keep it under {server.MAX_COMMENT_CHARS} characters")

    def test_skills_lists_user_and_repo_skills(self):
        (self.skills / "tidy").mkdir(parents=True)
        (self.skills / "tidy" / "SKILL.md").write_text("---\nname: tidy\ndescription: Tidy up\n---\nbody")
        status, data = self.request("GET", "/api/skills")
        self.assertEqual(status, 200)
        self.assertEqual([(s["name"], s["description"]) for s in data], [("tidy", "Tidy up")])

    def test_try_routes(self):
        status, data = self.request("GET", "/api/flow/try")
        self.assertEqual((status, data["state"]), (200, "idle"))
        status, data = self.request("POST", "/api/flow/try", {"number": 42})
        self.assertEqual((status, data["number"]), (200, 42))
        cfg, _, flow_dir, number = self.trial.started[0]
        self.assertEqual((cfg.reviews, flow_dir, number), (self.reviews, self.flow_dir, 42))
        status, data = self.request("POST", "/api/flow/try/keep", {})
        self.assertEqual((status, data["error"]), (409, "nothing to keep"))
        status, data = self.request("POST", "/api/flow/try/discard", {})
        self.assertEqual((status, data["state"]), (200, "idle"))

    def test_try_conflict_is_409_with_message(self):
        self.trial.start_error = runner.RunnerError("#42 is already running")
        status, data = self.request("POST", "/api/flow/try", {"number": 42})
        self.assertEqual((status, data["error"]), (409, "#42 is already running"))

    def test_try_needs_a_pr_number(self):
        for body in ({}, {"number": "abc"}, {"number": True}, {"number": 0}):
            with self.subTest(body=json.dumps(body)):
                status, _ = self.request("POST", "/api/flow/try", body)
                self.assertEqual(status, 400)
        self.assertEqual(self.trial.started, [])

    def test_snapshot_has_source_and_hours_labels(self):
        failures = [{"pr": n, "step": "Review", "reason": "r", "at": "x"} for n in (5, 4, 3, 2)]
        (self.reviews / "state.json").write_text(json.dumps({"step_failures": failures}))
        status, data = self.request("GET", "/api/watcher")
        self.assertEqual(status, 200)
        self.assertEqual(data["source_label"], "review requests")
        self.assertEqual(data["hours_label"], "Mon–Fri, 9–17")
        self.assertEqual([f["pr"] for f in data["step_failures"]], [5, 4, 3])

    def test_step_logs_are_served_as_text_without_a_token(self):
        logs = self.reviews / "logs"
        logs.mkdir()
        (logs / "5.log").write_text("===== 5 · Review")
        (logs / "try-5.double-check.md").write_text("# report")
        (self.reviews / "state.json").write_text("{}")
        for name, body in (("5.log", "===== 5 · Review"), ("try-5.double-check.md", "# report")):
            status, data = self.request("GET", f"/api/logs/{name}", token=False)
            self.assertEqual((status, data), (200, body))
        for name in ("../state.json", "..%2Fstate.json", "state.json", "5.txt", "6.log", "5.Review.md", "x5.log"):
            with self.subTest(name=name):
                status, data = self.request("GET", f"/api/logs/{name}", token=False)
                self.assertEqual(status, 404)
                self.assertNotIn("{}", str(data))
        conn = http.client.HTTPConnection("127.0.0.1", self.port, timeout=10)
        conn.request("GET", "/api/logs/5.log", headers={"Host": "evil.example"})
        self.assertEqual(conn.getresponse().status, 403)
        conn.close()

    def test_snapshot_hides_failures_for_prs_published_since(self):
        failures = [{"pr": 5, "step": "Review", "reason": "r", "at": "2026-12-08T10:00:00+00:00"},
                    {"pr": 4, "step": "Review", "reason": "r", "at": "2026-12-08T10:00:00+00:00"}]
        state = {"step_failures": failures, "reviewed": {"5": "2026-12-08T11:00:00+00:00"}}
        (self.reviews / "state.json").write_text(json.dumps(state))
        self.assertEqual([f["pr"] for f in self.request("GET", "/api/watcher")[1]["step_failures"]], [4])

    def test_snapshot_under_pr_watch_uses_channel(self):
        with mock.patch.object(server, "RUNNER", "pr-watch"), mock.patch.object(server, "WATCH_CHANNEL", "#prs"):
            snap = server.Watcher().snapshot()
        self.assertEqual((snap["source_label"], snap["hours_label"]), ("#prs", "Mon–Fri, 9–17"))

    def test_hours_label_shapes(self):
        cases = [
            ({"days": [1, 2, 3, 4, 5], "start": 9, "end": 17}, "Mon–Fri, 9–17"),
            ({"days": [1, 3, 4, 5, 7], "start": 8, "end": 20}, "Mon, Wed–Fri, Sun, 8–20"),
            ({"days": [2, 4], "start": 9, "end": 17}, "Tue, Thu, 9–17"),
        ]
        for hours, label in cases:
            with self.subTest(label=label):
                self.assertEqual(server.hours_label(hours), label)

    def test_working_hours_follow_flow_find_step(self):
        self.request("POST", "/api/flow/steps/01-find.md", {"settings": {"source": "review-requested", "hours": {"days": [6], "start": 10, "end": 11}}})
        saturday = datetime.datetime(2026, 12, 12, 11, 30)
        monday = datetime.datetime(2026, 12, 7, 11, 0)
        self.assertTrue(server.Watcher.in_working_hours(saturday))
        self.assertFalse(server.Watcher.in_working_hours(monday))
        self.assertFalse(server.Watcher.in_working_hours(saturday.replace(hour=12)))

    def test_working_hours_fall_back_to_defaults_when_flow_broken(self):
        (self.flow_dir / "01-find.md").write_text("broken")
        self.assertTrue(server.Watcher.in_working_hours(datetime.datetime(2026, 12, 7, 17, 59)))
        self.assertFalse(server.Watcher.in_working_hours(datetime.datetime(2026, 12, 12, 11, 0)))

    def test_flow_tick_result_becomes_last_result(self):
        for line, exit_code in (("flow: reviewed #7", 0), ("flow: not run (Notify must be last)", 1)):
            with self.subTest(line=line), mock.patch.object(runner, "tick", return_value=line) as tick:
                watcher = server.Watcher()
                watcher._tick()
                self.assertEqual((watcher.last_result, watcher.last_exit), (line, exit_code))
                cfg, _, flow_dir, now = tick.call_args[0]
                self.assertEqual((cfg.repo, cfg.reviews, flow_dir), (server.REPO, self.reviews, self.flow_dir))
                self.assertIsNotNone(now.tzinfo)

    def test_flow_tick_crash_is_reported(self):
        with mock.patch.object(runner, "tick", side_effect=RuntimeError("boom")):
            watcher = server.Watcher()
            watcher._tick()
        self.assertEqual(watcher.last_exit, -1)
        self.assertIn("boom", watcher.last_result)
        self.assertIsNone(watcher.running_since)

    def test_runner_key_pr_watch_keeps_old_tick(self):
        done = subprocess.CompletedProcess([], 0, stdout="noise\npr-watch: reviewed #3\n", stderr="")
        with mock.patch.object(server, "RUNNER", "pr-watch"), mock.patch.object(runner, "tick") as tick, \
                mock.patch.object(server.subprocess, "run", return_value=done) as run:
            watcher = server.Watcher()
            watcher._tick()
        tick.assert_not_called()
        self.assertEqual(run.call_args[0][0], [str(server.CLAUDE_BIN), "-p", server.WATCH_PROMPT, "--permission-mode", "auto"])
        self.assertEqual((watcher.last_result, watcher.last_exit), ("pr-watch: reviewed #3", 0))


if __name__ == "__main__":
    unittest.main()
