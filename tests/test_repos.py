from __future__ import annotations

import json
import os
import shutil
import tempfile
import unittest
from datetime import datetime
from pathlib import Path
from unittest import mock

import repos
from repos import Entry, RepoError


def write(path: Path, text: str = "x") -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text)


class NamesTest(unittest.TestCase):
    def test_normalise_accepts_names_and_links(self):
        self.assertEqual(repos.normalise(" acme/Web "), "acme/Web")
        self.assertEqual(repos.normalise("https://github.com/acme/web.git"), "acme/web")
        self.assertEqual(repos.normalise("github.com/acme/web/pull/3"), "acme/web")
        self.assertEqual(repos.normalise("https://github.com/acme/web/"), "acme/web")
        for bad in ("acme", "a/b/c d", "", "ac me/web", "acme/we$b"):
            with self.assertRaises(RepoError, msg=bad):
                repos.normalise(bad)

    def test_normalise_refuses_names_that_could_pass_as_flags(self):
        for bad in ("-R/x", "acme/-x", ".acme/web", "https://github.com/-R/x"):
            with self.subTest(bad=bad), self.assertRaises(RepoError):
                repos.normalise(bad)
        self.assertEqual(repos.normalise("acme/.github"), "acme/.github")

    def test_parse_entries_rejects_bad_values_and_case_insensitive_duplicates(self):
        good = repos.parse_entries([{"repo": "acme/web"}, {"repo": "acme/api", "checkout": "~/x", "enabled": False}])
        self.assertEqual(good, [Entry("acme/web", "", True), Entry("acme/api", "~/x", False)])
        self.assertEqual(repos.parse_entries(repos.entries_to_value(good)), good)
        for bad in (
            "acme/web",
            ["acme/web"],
            [{"repo": "nope"}],
            [{"repo": "acme/web", "enabled": "yes"}],
            [{"repo": "acme/web", "checkout": 5}],
            [{"repo": "acme/web"}, {"repo": "ACME/Web"}],
        ):
            with self.assertRaises(RepoError, msg=repr(bad)):
                repos.parse_entries(bad)

    def test_folder_and_checkout_paths_are_lower_case(self):
        self.assertEqual(repos.folder(Path("/r"), "Acme/Web"), Path("/r/repos/acme/web"))
        self.assertEqual(repos.checkout_path(Path("/c"), Entry("Acme/Web")), Path("/c/acme/web"))
        self.assertEqual(
            repos.checkout_path(Path("/c"), Entry("acme/web", "~/code/web")), Path.home() / "code" / "web"
        )

    def test_shared_checkout_is_refused(self):
        clones = Path("/c")
        repos.check_checkouts([Entry("acme/web"), Entry("acme/api")], clones)
        with self.assertRaises(RepoError) as ctx:
            repos.check_checkouts([Entry("acme/web", "/x"), Entry("acme/api", "/x")], clones)
        self.assertEqual(str(ctx.exception), "acme/web already uses that checkout")


class MigrateTest(unittest.TestCase):
    NOW = datetime(2026, 12, 9, 10, 30, 0)

    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.root = Path(self._tmp.name) / "pr-reviews"
        self.root.mkdir()

    def seed(self):
        for rel in ("12.md", "12.desk.json", "desk/12.json", "logs/12.log", "diffs/12-abc.json", "try/12.md", "index.md"):
            write(self.root / rel, rel)
        write(
            self.root / "state.json",
            json.dumps({"last_ts": "5", "reviewed": {"12": 1}, "slack_error_notified_at": 9}),
        )

    def backups(self):
        return sorted(self.root.parent.glob("pr-reviews.bak-*"))

    def test_migrate_moves_everything_and_splits_state(self):
        self.seed()
        write(self.root / "notes.txt", "keep")
        self.assertEqual(repos.migrate(self.root, "acme/web", self.NOW), "moved")
        dest = self.root / "repos" / "acme" / "web"
        for rel in ("12.md", "12.desk.json", "desk/12.json", "logs/12.log", "diffs/12-abc.json", "try/12.md", "index.md"):
            self.assertTrue((dest / rel).exists(), rel)
            self.assertFalse((self.root / rel).exists(), rel)
        self.assertTrue((self.root / "notes.txt").exists())
        repo_state = json.loads((dest / "state.json").read_text())
        self.assertEqual(repo_state, {"reviewed": {"12": 1}})
        self.assertEqual(json.loads((self.root / "state.json").read_text()),
                         {"last_ts": "5", "reviewed": {"12": 1}, "slack_error_notified_at": 9})
        backups = self.backups()
        self.assertEqual([b.name for b in backups], ["pr-reviews.bak-20261209-103000"])
        self.assertTrue((backups[0] / "12.md").exists())
        self.assertFalse((backups[0] / "repos").exists())
        self.assertFalse((self.root / "repos" / ".migrating").exists())
        self.assertEqual(repos.migrate(self.root, "acme/web", self.NOW), "done")
        self.assertEqual(repos.known_folders(self.root), [("acme/web", dest)])

    def test_interrupted_migration_resumes_without_a_second_backup(self):
        self.seed()
        backup = self.root.parent / "pr-reviews.bak-20261201-000000"
        backup.mkdir()
        (self.root / "repos").mkdir()
        (self.root / "repos" / ".migrating").write_text(json.dumps({"backup": str(backup), "complete": True}))
        dest = self.root / "repos" / "acme" / "web"
        write(dest / "12.md", "already moved")
        (self.root / "12.md").unlink()
        self.assertEqual(repos.migrate(self.root, "acme/web", self.NOW), "moved")
        self.assertEqual(self.backups(), [backup])
        self.assertTrue((dest / "12.desk.json").exists())
        self.assertTrue((dest / "desk" / "12.json").exists())
        self.assertEqual((dest / "12.md").read_text(), "already moved")
        self.assertTrue((self.root / "repos" / ".migrated").exists())
        self.assertFalse((self.root / "repos" / ".migrating").exists())

    def test_failed_backup_copy_is_retaken_in_full_before_anything_moves(self):
        self.seed()
        real_copytree = shutil.copytree

        def broken_copytree(src, dst, **kw):
            Path(dst).mkdir()
            write(Path(dst) / "partial.txt")
            raise OSError("disk full")

        with mock.patch("repos.shutil.copytree", broken_copytree):
            with self.assertRaises(OSError):
                repos.migrate(self.root, "acme/web", self.NOW)
        self.assertTrue((self.root / "12.md").exists())
        self.assertFalse((self.root / "repos" / ".migrated").exists())
        self.assertEqual(repos.migrate(self.root, "acme/web", self.NOW), "moved")
        backups = self.backups()
        self.assertEqual(len(backups), 1)
        self.assertTrue((backups[0] / "12.md").exists())
        self.assertTrue((backups[0] / "desk" / "12.json").exists())
        self.assertFalse((backups[0] / "partial.txt").exists())
        self.assertTrue((self.root / "repos" / "acme" / "web" / "12.md").exists())

    def test_migrate_with_nothing_to_move_writes_marker_and_no_backup(self):
        write(self.root / "state.json", json.dumps({"last_ts": "5"}))
        self.assertEqual(repos.migrate(self.root, "acme/web", self.NOW), "nothing")
        self.assertTrue((self.root / "repos" / ".migrated").exists())
        self.assertEqual(self.backups(), [])
        self.assertEqual(repos.migrate(self.root, "acme/web", self.NOW), "done")

    def test_sweep_keeps_newer_repo_files_over_older_top_level_copies(self):
        dest = self.root / "repos" / "acme" / "web"
        write(dest / "12.md", "repo copy")
        write(dest / "desk" / "12.json", "repo desk")
        write(dest / "state.json", json.dumps({"reviewed": {"1": 1}}))
        write(self.root / "12.md", "top copy")
        write(self.root / "13.md", "top 13")
        write(self.root / "desk" / "12.json", "top desk")
        write(self.root / "desk" / "13.json", "top desk 13")
        write(self.root / "state.json", json.dumps({"last_ts": "5", "reviewed": {"2": 2}}))
        for older in (self.root / "12.md", self.root / "desk" / "12.json"):
            os.utime(older, (1_000_000, 1_000_000))
        moved = repos.sweep(self.root, dest)
        self.assertEqual(moved, 2)
        self.assertEqual((dest / "12.md").read_text(), "repo copy")
        self.assertEqual((self.root / "12.md").read_text(), "top copy")
        self.assertEqual((dest / "13.md").read_text(), "top 13")
        self.assertEqual((dest / "desk" / "12.json").read_text(), "repo desk")
        self.assertEqual((self.root / "desk" / "12.json").read_text(), "top desk")
        self.assertEqual((dest / "desk" / "13.json").read_text(), "top desk 13")
        self.assertEqual(json.loads((dest / "state.json").read_text()), {"reviewed": {"1": 1, "2": 2}})
        self.assertEqual(json.loads((self.root / "state.json").read_text()), {"last_ts": "5", "reviewed": {"2": 2}})

    def test_sweep_replaces_repo_files_with_newer_top_level_copies(self):
        dest = self.root / "repos" / "acme" / "web"
        for rel in ("12.md", "desk/12.json", "logs/12.log"):
            write(dest / rel, "old")
            os.utime(dest / rel, (1_000_000, 1_000_000))
            write(self.root / rel, "new")
        self.assertEqual(repos.sweep(self.root, dest), 3)
        for rel in ("12.md", "desk/12.json", "logs/12.log"):
            self.assertEqual((dest / rel).read_text(), "new", rel)
            self.assertFalse((self.root / rel).exists(), rel)

    def test_sweep_merges_a_newer_index_into_the_repo_copy(self):
        dest = self.root / "repos" / "acme" / "web"
        write(dest / "index.md", "- #12 old\n- #11 older\n")
        write(self.root / "index.md", "- #13 new\n- #12 old\n")
        self.assertEqual(repos.sweep(self.root, dest), 1)
        self.assertEqual((dest / "index.md").read_text().splitlines(), ["- #13 new", "- #12 old", "- #11 older"])
        self.assertFalse((self.root / "index.md").exists())

    def test_sweep_never_rewrites_the_top_level_state(self):
        dest = self.root / "repos" / "acme" / "web"
        top = {"last_ts": "5", "drafts": [3], "failures": {"4": 1}, "reviewed": {"2": 2}}
        write(self.root / "state.json", json.dumps(top))
        repos.sweep(self.root, dest)
        repos.sweep(self.root, dest)
        self.assertEqual(json.loads((self.root / "state.json").read_text()), top)
        self.assertEqual(json.loads((dest / "state.json").read_text()), {"drafts": [3], "failures": {"4": 1}, "reviewed": {"2": 2}})

    def test_sweep_merges_state_keeping_every_reviewed_key_and_max_strikes(self):
        dest = self.root / "repos" / "acme" / "web"
        write(dest / "state.json", json.dumps({"reviewed": {"1": "dest", "3": 3}, "failures": {"1": 1, "2": 5}}))
        write(self.root / "state.json", json.dumps({"reviewed": {"1": "top", "2": 2}, "failures": {"1": 4, "9": 1}}))
        repos.sweep(self.root, dest)
        merged = json.loads((dest / "state.json").read_text())
        self.assertEqual(merged["reviewed"], {"1": "dest", "2": 2, "3": 3})
        self.assertEqual(merged["failures"], {"1": 4, "2": 5, "9": 1})

    def test_corrupt_top_level_state_is_left_alone(self):
        dest = self.root / "repos" / "acme" / "web"
        write(self.root / "state.json", "{not json")
        write(self.root / "12.md")
        repos.sweep(self.root, dest)
        self.assertEqual((self.root / "state.json").read_text(), "{not json")
        self.assertFalse((dest / "state.json").exists())

    def test_backup_name_collision_gets_a_suffix(self):
        self.seed()
        (self.root.parent / "pr-reviews.bak-20261209-103000").mkdir()
        repos.migrate(self.root, "acme/web", self.NOW)
        self.assertTrue((self.root.parent / "pr-reviews.bak-20261209-103000-2" / "12.md").exists())

    def test_checkouts_compare_after_resolving_and_case_folding(self):
        with self.assertRaises(RepoError):
            repos.check_checkouts([Entry("acme/web", "/tmp/Same"), Entry("acme/api", "/tmp/same/")], Path("/c"))


if __name__ == "__main__":
    unittest.main()
