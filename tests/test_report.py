import importlib.util
import json
import tempfile
import unittest
from pathlib import Path

import report
from report import ReportError

FIXTURES = Path(__file__).resolve().parent / "fixtures"
ORIGINAL = Path.home() / ".claude" / "skills" / "pr-watch" / "report_to_doc.py"


def convert(text, **over):
    kwargs = dict(linear_file=None, linear_workspace="", extra_section_names=[], report_path="r.md")
    kwargs.update(over)
    return report.report_to_doc(text, **kwargs)


class ReportToDocTests(unittest.TestCase):
    @unittest.skipUnless(ORIGINAL.exists(), "original converter not present")
    def test_basic_report_matches_original_converter(self):
        spec = importlib.util.spec_from_file_location("orig_report_to_doc", ORIGINAL)
        orig = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(orig)
        text = (FIXTURES / "report_basic.md").read_text()
        with tempfile.TemporaryDirectory() as tmp:
            (Path(tmp) / "101.md").write_text(text)
            orig.REPORTS = Path(tmp)
            expected = orig.report_to_doc("101")
        actual = convert(text)
        for key in expected:
            if key in ("linear", "report_path"):
                continue
            self.assertEqual(actual[key], expected[key], key)
        self.assertEqual(actual["critical_count"], 2)
        self.assertEqual(actual["extra_sections"], [])

    def test_custom_sections_are_lifted_out(self):
        text = (FIXTURES / "report_custom.md").read_text()
        doc = convert(text, extra_section_names=["Tests run"])
        self.assertEqual(
            doc["extra_sections"],
            [{"title": "Tests run", "md": "- `python -m unittest` passed, 12 tests.\n- Manual smoke check of the lookup page."}],
        )
        self.assertEqual(doc["critical_count"], 1)
        self.assertEqual(doc["dropped"], ["Unused import: removed deliberately."])
        self.assertNotIn("Tests run", doc["overview_md"])

    def test_unknown_h2_is_left_in_overview_when_not_a_custom_step(self):
        text = (FIXTURES / "report_custom.md").read_text()
        doc = convert(text)
        self.assertEqual(doc["extra_sections"], [])
        self.assertEqual(doc["critical_count"], 1)

    def test_generic_ticket_id_and_no_linear_url_without_workspace(self):
        doc = convert((FIXTURES / "report_basic.md").read_text())
        self.assertEqual(doc["linear"], {"id": "ABC-12"})

    def test_linear_url_built_when_workspace_given_and_file_merged(self):
        with tempfile.TemporaryDirectory() as tmp:
            linear_file = Path(tmp) / "101.linear.json"
            linear_file.write_text(json.dumps({"title": "Cache widgets"}))
            doc = convert(
                (FIXTURES / "report_basic.md").read_text(), linear_file=linear_file, linear_workspace="acme"
            )
        self.assertEqual(
            doc["linear"], {"title": "Cache widgets", "id": "ABC-12", "url": "https://linear.app/acme/issue/ABC-12"}
        )

    def test_linear_file_values_override_defaults(self):
        with tempfile.TemporaryDirectory() as tmp:
            linear_file = Path(tmp) / "101.linear.json"
            linear_file.write_text(json.dumps({"url": "https://example.test/ABC-12"}))
            doc = convert((FIXTURES / "report_basic.md").read_text(), linear_file=linear_file)
            self.assertEqual(doc["linear"], {"id": "ABC-12", "url": "https://example.test/ABC-12"})
            doc = convert((FIXTURES / "report_basic.md").read_text(), linear_file=linear_file, linear_workspace="acme")
        self.assertEqual(doc["linear"]["url"], "https://example.test/ABC-12")

    def test_no_ticket_gives_linear_file_or_none(self):
        text = (FIXTURES / "report_custom.md").read_text()
        self.assertIsNone(convert(text)["linear"])
        with tempfile.TemporaryDirectory() as tmp:
            linear_file = Path(tmp) / "x.json"
            linear_file.write_text(json.dumps({"title": "T"}))
            self.assertEqual(convert(text, linear_file=linear_file)["linear"], {"title": "T"})

    def test_item_titles(self):
        self.assertEqual(
            report.item_titles((FIXTURES / "report_basic.md").read_text()),
            ["Cache never expires", "Key collision across tenants"],
        )


class ParseCheckTests(unittest.TestCase):
    def test_returns_critical_count(self):
        self.assertEqual(report.parse_check((FIXTURES / "report_basic.md").read_text(), []), 2)

    def test_parse_check_rejects_missing_header(self):
        text = (FIXTURES / "report_basic.md").read_text().split("\n", 1)[1]
        with self.assertRaises(ReportError):
            report.parse_check(text, [])

    def test_parse_check_rejects_missing_author_and_url(self):
        text = (FIXTURES / "report_basic.md").read_text()
        with self.assertRaises(ReportError):
            report.parse_check(text.replace("Author:", "Writer:"), [])
        with self.assertRaises(ReportError):
            report.parse_check(text.replace("https://github.com/acme/widgets/pull/101", ""), [])

    def test_parse_check_rejects_item_missing_its_file_line(self):
        text = (FIXTURES / "report_basic.md").read_text().replace("- **File:** `cache.py`, **line 3**\n", "")
        with self.assertRaisesRegex(ReportError, "2 item headings but 1 parse"):
            report.parse_check(text, [])

    def test_parse_check_accepts_zero_items_with_prose_and_also(self):
        text = (FIXTURES / "report_prose.md").read_text()
        self.assertEqual(report.parse_check(text, []), 0)
        self.assertEqual(convert(text)["also_md"], "a naming nit in `cache.py`.")

    def test_parse_check_accepts_none_under_heading(self):
        for none in ("None.", "none", "NONE."):
            text = (
                "# PR #5: T\nAuthor: A B (ab) · Reviewed: 2026-12-01 · Head: abc · Ticket: none found\n"
                f"https://github.com/acme/widgets/pull/5\n\n## Review\n## Critical items\n\n{none}\n"
            )
            self.assertEqual(report.parse_check(text, []), 0, none)

    def test_only_sections_closing_the_review_are_lifted(self):
        text = (FIXTURES / "report_custom.md").read_text()
        early = text.replace("## Review\n", "## Tests run\nearly\n\n## Review\n", 1)
        doc = convert(early, extra_section_names=["Tests run"])
        self.assertEqual([s["md"] for s in doc["extra_sections"]], [
            "- `python -m unittest` passed, 12 tests.\n- Manual smoke check of the lookup page."])
        self.assertEqual(doc["critical_count"], 1)
        before_items = text.replace("## Critical items\n", "## Tests run\n", 1)
        self.assertEqual(report.parse_check(before_items, ["Tests run"]), 1)
        self.assertEqual(convert(before_items, extra_section_names=["Tests run"])["critical_count"], 1)

    def test_custom_section_named_like_a_core_section_does_not_empty_the_report(self):
        text = (FIXTURES / "report_custom.md").read_text()
        for name in ("Review", "TL;DR", "Candidates checked and dropped"):
            doc = convert(text, extra_section_names=[name])
            self.assertEqual(doc["critical_count"], 1, name)
            self.assertEqual(report.parse_check(text, [name]), 1, name)

    def test_extra_section_does_not_count_as_review_body(self):
        text = (FIXTURES / "report_custom.md").read_text()
        self.assertEqual(report.parse_check(text, ["Tests run"]), 1)


if __name__ == "__main__":
    unittest.main()
