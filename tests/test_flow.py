import os
import re
import tempfile
import threading
import unittest
from pathlib import Path
from unittest import mock

import flow
import repos
from flow import Step, StepError

STARTER = Path(__file__).resolve().parent.parent / "flow.starter"


def make_step(kind, **over):
    base = dict(
        file="01-x.md",
        kind=kind,
        name=flow.BUILTIN_NAMES.get(kind, "Mine"),
        enabled=True,
        skills=[],
        settings=dict(flow.DEFAULTS[kind]),
        instructions="",
    )
    base.update(over)
    return Step(**base)


def seeded(tmp):
    d = Path(tmp) / "flow"
    flow.ensure_flow(d, STARTER)
    return d


def listing(d):
    return sorted((p.name, p.read_text()) for p in d.iterdir())


class FlowTests(unittest.TestCase):
    def test_round_trip_keeps_tricky_instructions(self):
        step = make_step(
            "custom",
            instructions="line\n---\nenabled: false\n",
            settings={"label": "true", "n": 3, "quoted": '"hi"', "multi": "a\nb", "plain": "hello"},
            skills=["a", "b"],
        )
        self.assertEqual(flow.parse_step(step.file, flow.render_step(step)), step)

    def test_round_trip_instructions_with_leading_blank_line(self):
        step = make_step("review", instructions="\n\nfirst")
        self.assertEqual(flow.parse_step(step.file, flow.render_step(step)), step)

    def test_missing_settings_take_kind_defaults(self):
        step = flow.parse_step("01-find.md", "---\nstep: find\n---\n")
        self.assertEqual(step.settings["look_back_days"], 2)
        self.assertEqual(step.settings["hours"], {"days": [1, 2, 3, 4, 5], "start": 9, "end": 17})

    def test_unknown_kind_is_an_error_card_not_a_crash(self):
        with tempfile.TemporaryDirectory() as tmp:
            d = seeded(tmp)
            (d / "05-x.md").write_text("---\nstep: banana\n---\n")
            loaded = flow.load_flow(d)
            self.assertEqual(loaded.errors, [{"file": "05-x.md", "reason": "unknown step kind 'banana'"}])
            self.assertEqual(len(loaded.steps), 4)
            self.assertEqual(flow.runnable_problem(loaded), "05-x.md: unknown step kind 'banana'")

    def test_order_rules(self):
        s = lambda *kinds: [make_step(k) for k in kinds]
        self.assertIsNone(flow.order_problem(s("find", "review", "custom", "double-check", "notify")))
        self.assertEqual(flow.order_problem(s("review", "find", "notify")), "Find PRs must be first")
        self.assertEqual(flow.order_problem(s("find", "custom", "review", "notify")), "Review must come right after Find PRs")
        self.assertEqual(flow.order_problem(s("find", "review", "notify", "custom")), "Notify must be last")
        self.assertEqual(flow.order_problem(s("find", "review", "review", "notify")), "Only one Review step is allowed")

    def test_find_and_review_cannot_be_turned_off(self):
        with tempfile.TemporaryDirectory() as tmp:
            d = seeded(tmp)
            before = flow.parse_step("02-review.md", (d / "02-review.md").read_text())
            after = flow.save_step(d, "02-review.md", {"enabled": False})
            self.assertTrue(after.enabled)
            self.assertEqual(after, before)
            self.assertTrue(flow.load_flow(d).steps[1].enabled)

    def test_builtin_name_is_fixed_custom_name_is_editable(self):
        with tempfile.TemporaryDirectory() as tmp:
            d = seeded(tmp)
            self.assertEqual(flow.save_step(d, "02-review.md", {"name": "Other"}).name, "Review")
            custom = flow.add_custom_step(d)
            renamed = flow.save_step(d, custom.file, {"name": "Check Migrations!"})
            self.assertEqual(renamed.name, "Check Migrations!")
            self.assertEqual(renamed.file, "04-check-migrations.md")
            self.assertFalse((d / "04-new-step.md").exists())
            self.assertEqual(flow.load_flow(d).steps[3].name, "Check Migrations!")

    def test_custom_step_names_that_clash_with_report_sections_or_steps_are_refused(self):
        with tempfile.TemporaryDirectory() as tmp:
            d = seeded(tmp)
            first = flow.add_custom_step(d)
            for bad in ("Review", "tl;dr", "Candidates checked and dropped", "double-check", "NOTIFY", "find prs"):
                before = listing(d)
                with self.assertRaises(StepError, msg=bad):
                    flow.save_step(d, first.file, {"name": bad})
                self.assertEqual(listing(d), before)
            flow.save_step(d, first.file, {"name": "Security"})
            second = flow.add_custom_step(d)
            self.assertEqual(second.name, "New step")
            with self.assertRaisesRegex(StepError, "already called"):
                flow.save_step(d, second.file, {"name": "security"})
            third = flow.add_custom_step(d)
            self.assertEqual(third.name, "New step 2")
            self.assertEqual(flow.save_step(d, "04-security.md", {"name": "Security"}).name, "Security")

    def test_add_custom_step_lands_before_notify(self):
        with tempfile.TemporaryDirectory() as tmp:
            d = seeded(tmp)
            step = flow.add_custom_step(d)
            self.assertEqual(step.file, "04-new-step.md")
            self.assertEqual(step.kind, "custom")
            self.assertTrue((d / "05-notify.md").exists())
            self.assertFalse((d / "04-notify.md").exists())
            self.assertEqual([s.kind for s in flow.load_flow(d).steps], ["find", "review", "double-check", "custom", "notify"])
            flow.set_find_entries(d, [repos.Entry("acme/web")])
            self.assertIsNone(flow.runnable_problem(flow.load_flow(d)))

    def test_delete_builtin_refused(self):
        with tempfile.TemporaryDirectory() as tmp:
            d = seeded(tmp)
            with self.assertRaises(StepError) as cm:
                flow.delete_step(d, "02-review.md")
            self.assertEqual(cm.exception.reason, "built-in steps can't be deleted")
            self.assertTrue((d / "02-review.md").exists())

    def test_delete_custom_step(self):
        with tempfile.TemporaryDirectory() as tmp:
            d = seeded(tmp)
            custom = flow.add_custom_step(d)
            flow.delete_step(d, custom.file)
            self.assertEqual(len(flow.load_flow(d).steps), 4)

    def test_reorder_moves_custom_step(self):
        with tempfile.TemporaryDirectory() as tmp:
            d = seeded(tmp)
            custom = flow.add_custom_step(d)
            result = flow.reorder(d, ["01-find.md", "02-review.md", custom.file, "03-double-check.md", "05-notify.md"])
            self.assertEqual([s.kind for s in result.steps], ["find", "review", "custom", "double-check", "notify"])
            self.assertEqual([s.file[:2] for s in result.steps], ["01", "02", "03", "04", "05"])

    def test_reorder_rejects_invalid_and_changes_nothing(self):
        with tempfile.TemporaryDirectory() as tmp:
            d = seeded(tmp)
            before = listing(d)
            for bad in (
                ["02-review.md", "01-find.md", "03-double-check.md", "04-notify.md"],
                ["01-find.md", "02-review.md", "03-double-check.md"],
                ["01-find.md", "02-review.md", "03-double-check.md", "03-double-check.md"],
                ["01-find.md", "02-review.md", "03-double-check.md", "../x.md"],
            ):
                with self.assertRaises(StepError):
                    flow.reorder(d, bad)
                self.assertEqual(listing(d), before)

    def test_reorder_crash_leaves_recoverable_tmp_files(self):
        with tempfile.TemporaryDirectory() as tmp:
            d = seeded(tmp)
            custom = flow.add_custom_step(d)
            files = ["01-find.md", "02-review.md", custom.file, "03-double-check.md", "05-notify.md"]
            real = os.replace
            calls = []

            def flaky(src, dst):
                calls.append(1)
                if len(calls) > 1:
                    raise OSError("boom")
                return real(src, dst)

            with mock.patch("flow.os.replace", flaky):
                with self.assertRaises(OSError):
                    flow.reorder(d, files)
            recovered = flow.load_flow(d)
            self.assertEqual([s.kind for s in recovered.steps], ["find", "review", "custom", "double-check", "notify"])
            self.assertEqual([p.name for p in d.iterdir() if p.name.startswith(".")], [])
            self.assertEqual(len(list(d.glob("*.md"))), 5)

    def test_reorder_does_not_delete_a_step_recovery_restores(self):
        with tempfile.TemporaryDirectory() as tmp:
            d = seeded(tmp)
            (d / "03-double-check.md").rename(d / ".tmp-03-double-check.md")
            with self.assertRaises(StepError):
                flow.reorder(d, ["01-find.md", "02-review.md", "04-notify.md"])
            self.assertTrue((d / "03-double-check.md").exists())
            result = flow.reorder(d, ["01-find.md", "02-review.md", "03-double-check.md", "04-notify.md"])
            self.assertEqual(len(result.steps), 4)

    def test_load_flow_waits_for_an_in_progress_reorder(self):
        with tempfile.TemporaryDirectory() as tmp:
            d = seeded(tmp)
            custom = flow.add_custom_step(d)
            files = ["01-find.md", "02-review.md", custom.file, "03-double-check.md", "05-notify.md"]
            inside, release = threading.Event(), threading.Event()
            real = os.replace
            first = []

            def blocking(src, dst):
                if not first:
                    first.append(1)
                    inside.set()
                    release.wait(5)
                return real(src, dst)

            seen = []
            with mock.patch("flow.os.replace", blocking):
                worker = threading.Thread(target=lambda: flow.reorder(d, files))
                worker.start()
                self.assertTrue(inside.wait(5))
                reader = threading.Thread(target=lambda: seen.append(flow.load_flow(d)))
                reader.start()
                reader.join(0.3)
                self.assertTrue(reader.is_alive())
                release.set()
                worker.join(5)
                reader.join(5)
            self.assertEqual(len(seen[0].steps), 5)
            self.assertEqual(seen[0].errors, [])
            self.assertEqual(len(list(d.glob("*.md"))), 5)
            self.assertEqual([p.name for p in d.iterdir() if p.name.startswith(".")], [])

    def test_save_step_rejects_bad_input_and_writes_nothing(self):
        with tempfile.TemporaryDirectory() as tmp:
            d = seeded(tmp)
            custom = flow.add_custom_step(d)
            before = listing(d)
            bad_inputs = [
                {"skills": "abc"},
                {"skills": ["ok", 3]},
                {"skills": [""]},
                {"settings": "x"},
                {"settings": {"step": "find"}},
                {"settings": {"name": "x"}},
                {"settings": {"enabled": False}},
                {"settings": {"bad:key": 1}},
                {"name": ""},
                {"name": 5},
                {"instructions": 5},
                {"enabled": "no"},
            ]
            for data in bad_inputs:
                with self.assertRaises(StepError, msg=str(data)):
                    flow.save_step(d, custom.file, data)
                self.assertEqual(listing(d), before)

    def test_save_step_accepts_valid_edits(self):
        with tempfile.TemporaryDirectory() as tmp:
            d = seeded(tmp)
            custom = flow.add_custom_step(d)
            saved = flow.save_step(
                d, custom.file, {"skills": ["a"], "settings": {"label": "true"}, "enabled": False, "instructions": "hi"}
            )
            self.assertEqual(flow.load_flow(d).steps[3], saved)
            self.assertEqual(saved.settings["label"], "true")

    def test_rename_crash_never_shows_both_files(self):
        with tempfile.TemporaryDirectory() as tmp:
            d = seeded(tmp)
            custom = flow.add_custom_step(d)
            real = os.replace
            calls = []

            def flaky(src, dst):
                calls.append(1)
                if len(calls) > 1:
                    raise OSError("boom")
                return real(src, dst)

            with mock.patch("flow.os.replace", flaky):
                with self.assertRaises(OSError):
                    flow.save_step(d, custom.file, {"name": "Renamed"})
            loaded = flow.load_flow(d)
            self.assertEqual(len(loaded.steps), 5)
            self.assertEqual([s.name for s in loaded.steps if s.kind == "custom"], ["Renamed"])

    def test_leftover_tmp_with_final_present_is_dropped_and_missing_is_restored(self):
        with tempfile.TemporaryDirectory() as tmp:
            d = seeded(tmp)
            (d / ".tmp-01-find.md").write_text("junk")
            (d / "04-notify.md").rename(d / ".tmp-04-notify.md")
            loaded = flow.load_flow(d)
            self.assertEqual(len(loaded.steps), 4)
            self.assertEqual([p.name for p in d.iterdir() if p.name.startswith(".")], [])

    def test_ensure_flow_seeds_only_when_missing(self):
        with tempfile.TemporaryDirectory() as tmp:
            d = Path(tmp) / "flow"
            flow.ensure_flow(d, STARTER)
            self.assertEqual(len(list(d.glob("*.md"))), 4)
            flow.save_step(d, "02-review.md", {"instructions": "mine"})
            flow.ensure_flow(d, STARTER)
            self.assertEqual(flow.load_flow(d).steps[1].instructions, "mine")

    def test_reset_backs_up_then_copies_starter(self):
        with tempfile.TemporaryDirectory() as tmp:
            d = seeded(tmp)
            flow.save_step(d, "02-review.md", {"instructions": "mine"})
            backup = flow.reset_to_starter(d, STARTER)
            self.assertRegex(backup.name, r"^flow\.bak-\d{8}-\d{6}$")
            self.assertEqual(flow.load_flow(backup).steps[1].instructions, "mine")
            self.assertNotEqual(flow.load_flow(d).steps[1].instructions, "mine")

    def test_starter_flow_is_runnable_and_generic(self):
        with tempfile.TemporaryDirectory() as tmp:
            d = seeded(tmp)
            flow.set_find_entries(d, [repos.Entry("acme/web")])
            self.assertIsNone(flow.runnable_problem(flow.load_flow(d)))
        loaded = flow.load_flow(STARTER)
        self.assertEqual(loaded.errors, [])
        self.assertEqual([s.name for s in loaded.steps], ["Find PRs", "Review", "Double-check", "Notify"])
        text = " ".join(p.read_text() for p in STARTER.glob("*.md"))
        self.assertNotIn("linear", text.lower())
        for company_shape in (r"\b[A-Z]{2,5}-\d+\b", r"\b[UC](?=[A-Z]*[0-9])[0-9A-Z]{8,}\b", r"github\.com/", r"#[a-z][a-z-]+"):
            self.assertNotRegex(text, company_shape)

    def test_starter_has_no_repos_and_is_not_runnable(self):
        loaded = flow.load_flow(STARTER)
        self.assertEqual(flow.runnable_problem(loaded), "Add a repo to watch")
        self.assertEqual(flow.find_entries(STARTER), [])

    def test_one_enabled_repo_makes_the_flow_runnable(self):
        with tempfile.TemporaryDirectory() as tmp:
            d = seeded(tmp)
            flow.set_find_entries(d, [repos.Entry("acme/web", enabled=False), repos.Entry("acme/api")])
            self.assertIsNone(flow.runnable_problem(flow.load_flow(d)))

    def test_disabled_repos_only_is_not_runnable(self):
        with tempfile.TemporaryDirectory() as tmp:
            d = seeded(tmp)
            flow.set_find_entries(d, [repos.Entry("acme/web", enabled=False)])
            self.assertEqual(flow.runnable_problem(flow.load_flow(d)), "Add a repo to watch")

    def test_save_step_rejects_a_bad_repo_list(self):
        with tempfile.TemporaryDirectory() as tmp:
            d = seeded(tmp)
            before = listing(d)
            for bad in ("nope", [{"repo": "not a repo"}], [{"repo": "acme/web"}, {"repo": "ACME/web"}]):
                with self.subTest(bad=repr(bad)), self.assertRaises(StepError):
                    flow.save_step(d, "01-find.md", {"settings": {"repos": bad}})
            self.assertEqual(listing(d), before)

    def test_set_find_entries_keeps_instructions_and_other_settings(self):
        with tempfile.TemporaryDirectory() as tmp:
            d = seeded(tmp)
            flow.save_step(d, "01-find.md", {"instructions": "only backend", "settings": {"look_back_days": 5}})
            flow.set_find_entries(d, [repos.Entry("acme/web", "/src/web"), repos.Entry("acme/api", enabled=False)])
            step = flow.load_flow(d).steps[0]
            self.assertEqual(step.instructions, "only backend")
            self.assertEqual(step.settings["look_back_days"], 5)
            self.assertEqual(flow.find_entries(d), [repos.Entry("acme/web", "/src/web"), repos.Entry("acme/api", enabled=False)])
            self.assertEqual([p.name for p in d.iterdir() if p.name.startswith(".")], [])

    def test_list_skills_reads_description_first_line(self):
        with tempfile.TemporaryDirectory() as tmp:
            a, b = Path(tmp) / "a", Path(tmp) / "b"
            (a / "alpha").mkdir(parents=True)
            (a / "alpha" / "SKILL.md").write_text("---\nname: alpha\ndescription: Does alpha things\n---\n# Alpha\n")
            (b / "beta").mkdir(parents=True)
            (b / "beta" / "SKILL.md").write_text("---\nname: beta\ndescription: >\n  Folded first line\n  second line\n---\n")
            (b / "empty").mkdir()
            skills = flow.list_skills([a, b, Path(tmp) / "missing"])
            self.assertEqual(
                [(s["name"], s["description"]) for s in skills],
                [("alpha", "Does alpha things"), ("beta", "Folded first line")],
            )
            self.assertEqual(skills[0]["path"], str(a / "alpha" / "SKILL.md"))

    def test_slugify(self):
        self.assertEqual(flow.slugify("  Check  Migrations!! "), "check-migrations")
        self.assertEqual(flow.slugify("***"), "step")


if __name__ == "__main__":
    unittest.main()
