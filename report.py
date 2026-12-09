"""Turn a saved review report (markdown) into the JSON document the PR Review Desk page reads."""
from __future__ import annotations

import json
import re
from pathlib import Path

HEADER = re.compile(r"^# PR #(\d+): (.+)$", re.M)
META = re.compile(r"^Author: (.+?) \((.+?)\) · Reviewed: (\S+) · Head: (\w+) · Ticket: (.+)$", re.M)
URL = re.compile(r"^(https://github\.com/\S+/pull/\d+)$", re.M)
ITEM = re.compile(
    r"^\*\*(\d+)\. (.+?)\*\*\n(.*?)\n- \*\*File:\*\* `([^`]+)`, \*\*line (\d+)\*\*\n- \*\*Comment:\*\* (.+?)$",
    re.M | re.S,
)
ALSO = re.compile(r"^Also: (.+?)(?=\n\n|\n## |\Z)", re.M | re.S)
TICKET_ID = re.compile(r"\b[A-Z][A-Z0-9]+-\d+\b")
TLDR = re.compile(r"^## TL;DR\n(.*?)(?=^## |\Z)", re.M | re.S)
DROPPED = re.compile(r"^## Candidates checked and dropped\n(.*)\Z", re.M | re.S)
ITEM_HEADING = re.compile(r"^\*\*\d+\. .+\*\*$", re.M)
REVIEW_HEADING = re.compile(r"^## Review[ \t]*\n", re.M)


class ReportError(ValueError):
    pass


def _strip_quotes(comment: str) -> str:
    comment = comment.strip()
    return comment[1:-1] if len(comment) > 1 and comment[0] == comment[-1] == '"' else comment


def _extract_extra_sections(text: str, names: list[str]) -> tuple[str, list[dict]]:
    """Lift custom-step sections, but only the run of them that closes the review, just before the dropped list."""
    review = REVIEW_HEADING.search(text)
    dropped = DROPPED.search(text)
    floor = review.end() if review else 0
    ceiling = dropped.start() if dropped else len(text)
    found = {}
    for name in names:
        pattern = re.compile(rf"^## {re.escape(name)}[ \t]*\n(.*?)(?=^## |\Z)", re.M | re.S)
        for match in pattern.finditer(text):
            if floor <= match.start() and match.end() <= ceiling and not ITEM_HEADING.search(match.group(1)):
                found[match.end()] = (match.start(), {"title": name, "md": match.group(1).strip()})
    sections, cursor = [], ceiling
    while cursor in found:
        start, section = found.pop(cursor)
        sections.insert(0, section)
        cursor = start
    return text[:cursor] + text[ceiling:], sections


def _parse_head(text: str):
    header, meta, url = HEADER.search(text), META.search(text), URL.search(text)
    if not header:
        raise ReportError("report is missing its '# PR #<n>: <title>' header")
    if not meta:
        raise ReportError("report is missing its 'Author: ... · Reviewed: ... · Head: ... · Ticket: ...' line")
    if not url:
        raise ReportError("report is missing its pull request URL line")
    return header, meta, url


def _body_after_url(text: str, url) -> tuple[str, re.Match | None]:
    dropped_match = DROPPED.search(text)
    return text[url.end() : dropped_match.start() if dropped_match else len(text)], dropped_match


def _items(body: str) -> list[dict]:
    return [
        {
            "title": m.group(2).strip(),
            "detail": m.group(3).strip(),
            "file": m.group(4),
            "line": int(m.group(5)),
            "comment": _strip_quotes(m.group(6)),
        }
        for m in ITEM.finditer(body)
    ]


def parse_check(text: str, extra_section_names: list[str]) -> int:
    """Return the critical-item count, or raise ReportError when the report cannot be trusted."""
    text, _ = _extract_extra_sections(text, extra_section_names)
    _, _, url = _parse_head(text)
    body, _ = _body_after_url(text, url)
    count = len(_items(body))
    headings = len(ITEM_HEADING.findall(body))
    if headings != count:
        raise ReportError(
            f"{headings} item headings but {count} parse; check each has a File line and a Comment line"
        )
    return count


def item_titles(text: str) -> list[str]:
    url = URL.search(text)
    if not url:
        return []
    body, _ = _body_after_url(text, url)
    return [item["title"] for item in _items(body)]


def report_to_doc(
    text: str,
    *,
    linear_file: Path | None,
    linear_workspace: str,
    extra_section_names: list[str],
    report_path: str,
) -> dict:
    text, extra_sections = _extract_extra_sections(text, extra_section_names)
    header, meta, url = _parse_head(text)

    body, dropped_match = _body_after_url(text, url)
    tldr = TLDR.search(body)
    if tldr:
        body = body[: tldr.start()] + body[tldr.end() :]
    body = re.sub(r"^## Review\n", "", body, flags=re.M)

    items = _items(body)
    also = ALSO.search(text)
    also_in_body = ALSO.search(body)
    first_item = ITEM.search(body)
    overview_end = min(
        pos for pos in (first_item and first_item.start(), also_in_body and also_in_body.start(), len(body)) if pos
    )
    overview = body[:overview_end].strip()
    overview = re.sub(r"^## (Ticket )?[Cc]ontract.*\n", "", overview).strip()
    overview = re.sub(r"^## Critical items\n+(none\.?[ \t]*(?:\n+|\Z))?", "", overview, flags=re.M | re.I).strip()

    dropped = []
    if dropped_match:
        dropped = [line[2:].strip() for line in dropped_match.group(1).splitlines() if line.startswith("- ")]
        dropped = [line for line in dropped if not line.startswith("Also: ")]

    linear = None
    if linear_file is not None and Path(linear_file).exists():
        linear = json.loads(Path(linear_file).read_text())
    ticket_id = TICKET_ID.search(meta.group(5))
    if ticket_id:
        defaults = {"id": ticket_id.group(0)}
        if linear_workspace:
            defaults["url"] = f"https://linear.app/{linear_workspace}/issue/{ticket_id.group(0)}"
        linear = {**defaults, **(linear or {})}

    return {
        "number": int(header.group(1)),
        "title": header.group(2).strip(),
        "author_name": meta.group(1),
        "author_login": meta.group(2),
        "reviewed_at": meta.group(3),
        "head": meta.group(4),
        "ticket": meta.group(5).strip(),
        "linear": linear or None,
        "url": url.group(1),
        "tldr_md": tldr.group(1).strip() if tldr else "",
        "overview_md": overview,
        "critical": items,
        "critical_count": len(items),
        "also_md": also.group(1).strip() if also else "",
        "dropped": dropped,
        "extra_sections": extra_sections,
        "report_path": report_path,
    }
