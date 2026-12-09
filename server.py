"""PR Review Desk: a local-only server over the pr-watch reports, with GitHub actions through `gh`."""

from __future__ import annotations

import dataclasses
import datetime
import json
import re
import secrets
import subprocess
import sys
import threading
import time
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import flow
import runner

HOST, PORT = "127.0.0.1", 47821
APP_DIR = Path(__file__).resolve().parent
CONFIG_FILE = APP_DIR / "desk.config.json"
CONFIG = json.loads(CONFIG_FILE.read_text()) if CONFIG_FILE.exists() else {}
REPO = CONFIG.get("repo", "")
REPO_CHECKOUT = Path(CONFIG.get("repo_checkout", "~/pr-desk-checkout")).expanduser()
WATCH_CHANNEL = CONFIG.get("watch_channel", "#pull-requests")
LINEAR_WORKSPACE = CONFIG.get("linear_workspace", "")
REVIEWS = Path(CONFIG.get("reviews_dir", "~/.claude/pr-reviews")).expanduser()
DESK_DOCS = REVIEWS / "desk"
WATCH_STATE = REVIEWS / "state.json"
WATCHER_LOG = APP_DIR / "watcher.log"
CLAUDE_BIN = Path(CONFIG.get("claude_bin", "~/.local/bin/claude")).expanduser()
GHOSTTY_APP = Path(CONFIG.get("ghostty_app", "/Applications/Ghostty.app")).expanduser()
RUNNER = CONFIG.get("runner", "flow")
RUNNERS = ("flow", "pr-watch")
FLOW_DIR = APP_DIR / "flow"
STARTER_DIR = APP_DIR / "flow.starter"
USER_SKILLS = Path.home() / ".claude/skills"
MAX_BODY_BYTES = 64_000
MAX_STEP_INSTRUCTIONS_CHARS = 64_000
MAX_STEP_BODY_BYTES = MAX_STEP_INSTRUCTIONS_CHARS * 12 + MAX_BODY_BYTES
SNIPPET_CONTEXT_LINES = 4
MAX_COMMENT_CHARS = 4000
STATUS_CACHE_SECONDS = 60
PR_STATES_CACHE_SECONDS = 120
PR_STATES_LIMIT = 300

WATCH_INTERVAL_SECONDS = 600
WATCH_TIMEOUT_SECONDS = 1800
APP_OPEN_WINDOW_SECONDS = 180
WORKDAYS = range(0, 5)
WORK_HOURS = range(9, 18)
WATCH_PROMPT = "Run one tick of the pr-watch skill, exactly as the skill describes, then stop."
RECHECK_TIMEOUT_SECONDS = 900
RECHECK_VERDICTS = ("still_stands", "partly_addressed", "addressed")
DIFF_CACHE = REVIEWS / "diffs"
FETCH_TIMEOUT_SECONDS = 120

TOKEN_FILE = APP_DIR / ".desk-token"


def _load_or_create_token() -> str:
    """Stable across restarts, so an open window keeps working when launchd restarts the server."""
    if TOKEN_FILE.exists():
        token = TOKEN_FILE.read_text().strip()
        if token:
            return token
    token = secrets.token_urlsafe(24)
    TOKEN_FILE.write_text(token)
    TOKEN_FILE.chmod(0o600)
    return token


SESSION_TOKEN = _load_or_create_token()
ALLOWED_HOSTS = {f"{HOST}:{PORT}", f"localhost:{PORT}"}
ALLOWED_ORIGINS = {f"http://{h}" for h in ALLOWED_HOSTS}
STATIC = {
    "/manifest.webmanifest": ("manifest.webmanifest", "application/manifest+json"),
    "/icon-192.png": ("icon-192.png", "image/png"),
    "/icon-512.png": ("icon-512.png", "image/png"),
}
ROUTE = re.compile(r"^/api/pr/(\d+)/(snippet|status|approve|recheck|terminal|diff|viewed|drafts|comment|review|items/(\d+)(/post|/dismiss)?)$")
STEP_ROUTE = re.compile(r"^/api/flow/steps/(.*)$")
LOG_ROUTE = re.compile(r"^/api/logs/(.*)$")
LOG_FILE = re.compile(r"^(try-)?\d+(\.[a-z0-9-]+)?\.(log|md)$")
STEP_FILE = re.compile(r"^\d\d-[a-z0-9-]+\.md$")
DAY_NAMES = ("Mon", "Tue", "Wed", "Thu", "Fri", "Sat", "Sun")
HUNK_HEADER = re.compile(r"^@@ -(\d+)(?:,\d+)? \+(\d+)(?:,\d+)? @@")
DIFF_GIT_LINE = re.compile(r"^diff --git a/(.*) b/(.*)$")

_status_cache: dict[int, tuple[float, dict]] = {}
_github_login: list[str] = []
_pr_states: dict = {"fetched_at": 0.0, "states": {}}
_pr_states_lock = threading.Lock()
_my_verdicts: dict = {"fetched_at": 0.0, "numbers": (), "verdicts": {}}
_my_verdicts_lock = threading.Lock()
VERDICT_STATES = ("APPROVED", "CHANGES_REQUESTED", "DISMISSED")


class DeskError(Exception):
    def __init__(self, status: HTTPStatus, message: str):
        super().__init__(message)
        self.status = status


def _now_iso() -> str:
    return datetime.datetime.now().astimezone().isoformat(timespec="seconds")


def _run(args: list[str], cwd: Path | None = None, stdin: str | None = None, timeout: int = 30) -> str:
    try:
        result = subprocess.run(args, cwd=cwd, input=stdin, capture_output=True, text=True, timeout=timeout)
    except subprocess.TimeoutExpired:
        raise DeskError(HTTPStatus.GATEWAY_TIMEOUT, f"{args[0]} {args[1]} timed out after {timeout}s")
    if result.returncode != 0:
        raise DeskError(HTTPStatus.BAD_GATEWAY, (result.stderr or result.stdout).strip()[:600] or "command failed")
    return result.stdout


def _review(number: int) -> dict:
    path = DESK_DOCS / f"{number}.json"
    if not path.exists():
        raise DeskError(HTTPStatus.NOT_FOUND, f"no review saved for #{number}")
    return json.loads(path.read_text())


def _desk_state_path(number: int) -> Path:
    return REVIEWS / f"{number}.desk.json"


def _desk_state(number: int) -> dict:
    path = _desk_state_path(number)
    return json.loads(path.read_text()) if path.exists() else {"items": {}}


def _save_desk_state(number: int, state: dict) -> None:
    path = _desk_state_path(number)
    tmp = path.with_suffix(".tmp")
    tmp.write_text(json.dumps(state, indent=2))
    tmp.replace(path)


def _item(review: dict, index: int) -> dict:
    items = review.get("critical") or []
    if not 0 <= index < len(items):
        raise DeskError(HTTPStatus.NOT_FOUND, f"#{review['number']} has no item {index + 1}")
    return items[index]


def pr_states() -> dict[int, dict]:
    """State (OPEN / MERGED / CLOSED) and head commit of the repo's recent PRs, kept from the last good fetch when gh fails."""
    with _pr_states_lock:
        if time.time() - _pr_states["fetched_at"] >= PR_STATES_CACHE_SECONDS:
            try:
                raw = _run(
                    ["gh", "pr", "list", "--repo", REPO, "--state", "all", "--limit", str(PR_STATES_LIMIT), "--json", "number,state,headRefOid"]
                )
                _pr_states["states"] = {pr["number"]: {"state": pr["state"], "head": pr["headRefOid"]} for pr in json.loads(raw)}
            except (DeskError, subprocess.TimeoutExpired, ValueError) as e:
                sys.stderr.write(f"pr state refresh failed: {e}\n")
            _pr_states["fetched_at"] = time.time()
        return dict(_pr_states["states"])


def my_verdicts(numbers: list[int]) -> dict[int, dict]:
    """Your latest verdict review on each PR, in one GraphQL call; kept from the last good fetch when gh fails."""
    key = tuple(sorted(numbers))
    with _my_verdicts_lock:
        stale = time.time() - _my_verdicts["fetched_at"] >= PR_STATES_CACHE_SECONDS or key != _my_verdicts["numbers"]
        if stale and numbers:
            owner, name = REPO.split("/")
            fields = " ".join(
                f"pr{n}: pullRequest(number: {n}) {{ reviews(author: $me, last: 30) {{ nodes {{ state url submittedAt }} }} }}"
                for n in key
            )
            query = f"query($owner: String!, $name: String!, $me: String!) {{ repository(owner: $owner, name: $name) {{ {fields} }} }}"
            try:
                raw = _run(
                    ["gh", "api", "graphql", "-f", f"query={query}", "-f", f"owner={owner}", "-f", f"name={name}", "-f", f"me={github_login()}"]
                )
                repo = json.loads(raw)["data"]["repository"]
                verdicts = {}
                for n in key:
                    nodes = [r for r in ((repo.get(f"pr{n}") or {}).get("reviews") or {}).get("nodes", []) if r["state"] in VERDICT_STATES]
                    if nodes:
                        latest = max(nodes, key=lambda r: r.get("submittedAt") or "")
                        verdicts[n] = {"state": latest["state"], "url": latest.get("url"), "submitted_at": latest.get("submittedAt")}
                _my_verdicts.update({"verdicts": verdicts, "numbers": key})
            except (DeskError, subprocess.TimeoutExpired, ValueError, KeyError, TypeError) as e:
                sys.stderr.write(f"verdict refresh failed: {e}\n")
            _my_verdicts["fetched_at"] = time.time()
        return dict(_my_verdicts["verdicts"])


def all_reviews() -> list[dict]:
    states = pr_states()
    reviews = []
    for path in DESK_DOCS.glob("*.json"):
        review = json.loads(path.read_text())
        live = states.get(review["number"]) or {}
        review["desk"] = _desk_state(review["number"])
        review["pr_state"] = live.get("state", "UNKNOWN")
        review["current_head"] = live.get("head")
        review["recheck"] = _recheck(review)
        review["recheck_job"] = RECHECKS.job(review["number"])
        reviews.append(review)
    verdicts = my_verdicts([r["number"] for r in reviews if r["pr_state"] in ("OPEN", "UNKNOWN")])
    for review in reviews:
        review["my_review"] = verdicts.get(review["number"])
    return sorted(reviews, key=lambda r: (r.get("reviewed_at", ""), r["number"]), reverse=True)


def _recheck_path(number: int) -> Path:
    return REVIEWS / f"{number}.recheck.json"


def _recheck(review: dict) -> dict | None:
    """The latest re-check, only while it still answers the saved review; a fresh review supersedes it."""
    path = _recheck_path(review["number"])
    if not path.exists():
        return None
    recheck = json.loads(path.read_text())
    return recheck if recheck.get("reviewed_head") == review["head"] else None


def _location(review: dict, index: int) -> tuple[str, str, int]:
    """Head, file and line an item points at: the re-checked spot when there is one, else the original."""
    item = _item(review, index)
    recheck = _recheck(review)
    moved = (recheck or {}).get("items", {}).get(str(index))
    if moved:
        return recheck["head"], moved["file"], moved["line"]
    return review["head"], item["file"], item["line"]


def _show(head: str, file: str) -> str:
    try:
        return _run(["git", "show", f"{head}:{file}"], cwd=REPO_CHECKOUT)
    except DeskError:
        _run(["git", "fetch", "-q", "origin", head], cwd=REPO_CHECKOUT)
        return _run(["git", "show", f"{head}:{file}"], cwd=REPO_CHECKOUT)


def snippet(number: int, index: int) -> dict:
    head, file, target = _location(_review(number), index)
    lines = _show(head, file).splitlines()
    start = max(1, target - SNIPPET_CONTEXT_LINES)
    end = min(len(lines), target + SNIPPET_CONTEXT_LINES)
    return {
        "file": file,
        "target": target,
        "lines": [{"n": n, "text": lines[n - 1]} for n in range(start, end + 1)],
    }


def _parse_diff(raw: str) -> list[dict]:
    files: list[dict] = []
    current: dict | None = None
    old = new = 0
    for line in raw.splitlines():
        header = DIFF_GIT_LINE.match(line)
        if header:
            current = {"path": header.group(2), "old_path": header.group(1), "status": "modified",
                       "additions": 0, "deletions": 0, "binary": False, "hunks": []}
            files.append(current)
            continue
        if current is None:
            continue
        hunk = HUNK_HEADER.match(line)
        if hunk:
            old, new = int(hunk.group(1)), int(hunk.group(2))
            current["hunks"].append({"header": line, "lines": []})
            continue
        if not current["hunks"]:
            if line.startswith("new file mode"):
                current["status"] = "added"
            elif line.startswith("deleted file mode"):
                current["status"] = "deleted"
            elif line.startswith("rename from "):
                current["status"], current["old_path"] = "renamed", line[len("rename from "):]
            elif line.startswith("rename to "):
                current["path"] = line[len("rename to "):]
            elif line.startswith("Binary files"):
                current["binary"] = True
            continue
        rows = current["hunks"][-1]["lines"]
        tag, text = line[:1], line[1:]
        if tag == "+":
            rows.append({"k": "add", "o": None, "n": new, "t": text})
            new += 1
            current["additions"] += 1
        elif tag == "-":
            rows.append({"k": "del", "o": old, "n": None, "t": text})
            old += 1
            current["deletions"] += 1
        elif tag in (" ", ""):
            rows.append({"k": "ctx", "o": old, "n": new, "t": text})
            old += 1
            new += 1
    return files


def pr_diff(number: int) -> dict:
    """The PR's diff at its current head, parsed into files and hunks; cached on disk per head SHA."""
    review = _review(number)
    known_head = (pr_states().get(number) or {}).get("head")
    if known_head and (DIFF_CACHE / f"{number}-{known_head}.json").exists():
        return json.loads((DIFF_CACHE / f"{number}-{known_head}.json").read_text())
    meta = json.loads(_run(["gh", "pr", "view", str(number), "--repo", REPO, "--json", "baseRefName,headRefOid"]))
    head, base = meta["headRefOid"], meta["baseRefName"]
    cached = DIFF_CACHE / f"{number}-{head}.json"
    if cached.exists():
        return json.loads(cached.read_text())
    _run(["git", "fetch", "-q", "origin", f"+refs/pull/{number}/head:refs/desk/pr/{number}"], cwd=REPO_CHECKOUT, timeout=FETCH_TIMEOUT_SECONDS)
    base_ref = f"refs/remotes/origin/{base}"
    try:
        _run(["git", "fetch", "-q", "origin", f"+refs/heads/{base}:{base_ref}"], cwd=REPO_CHECKOUT, timeout=FETCH_TIMEOUT_SECONDS)
    except DeskError:
        base_ref = "refs/remotes/origin/main"
    merge_base = _run(["git", "merge-base", base_ref, head], cwd=REPO_CHECKOUT).strip()
    raw = _run(["git", "diff", "--no-color", "--no-ext-diff", "--find-renames", merge_base, head], cwd=REPO_CHECKOUT, timeout=FETCH_TIMEOUT_SECONDS)
    result = {"number": number, "head": head, "base": base, "merge_base": merge_base,
              "reviewed_head": review["head"], "files": _parse_diff(raw)}
    DIFF_CACHE.mkdir(parents=True, exist_ok=True)
    tmp = cached.with_suffix(".tmp")
    tmp.write_text(json.dumps(result))
    tmp.replace(cached)
    return result


def set_viewed(number: int, head: str, path: str, viewed: bool) -> dict:
    """Viewed files are kept per head SHA, so new commits start the checklist over."""
    _review(number)
    if not head or not path:
        raise DeskError(HTTPStatus.BAD_REQUEST, "viewed needs a head and a path")
    state = _desk_state(number)
    record = state.get("viewed") or {}
    files = set(record.get("files", [])) if record.get("head") == head else set()
    if viewed:
        files.add(path)
    else:
        files.discard(path)
    state["viewed"] = {"head": head, "files": sorted(files)}
    _save_desk_state(number, state)
    return state


def github_login() -> str:
    if not _github_login:
        _github_login.append(_run(["gh", "api", "user", "--jq", ".login"]).strip())
    return _github_login[0]


def my_latest_review(number: int) -> dict | None:
    """Your latest review that sets a verdict; plain comments don't change whether they approved."""
    raw = _run(["gh", "api", f"repos/{REPO}/pulls/{number}/reviews", "--paginate", "--jq", ".[]"])
    me = github_login()
    verdicts = [
        json.loads(line)
        for line in raw.splitlines()
        if line.strip()
    ]
    verdicts = [
        r
        for r in verdicts
        if (r.get("user") or {}).get("login") == me and r.get("state") in ("APPROVED", "CHANGES_REQUESTED", "DISMISSED")
    ]
    if not verdicts:
        return None
    latest = max(verdicts, key=lambda r: r.get("submitted_at") or "")
    return {"state": latest["state"], "url": latest.get("html_url"), "submitted_at": latest.get("submitted_at")}


def pr_status(number: int) -> dict:
    cached = _status_cache.get(number)
    if cached and time.time() - cached[0] < STATUS_CACHE_SECONDS:
        return cached[1]
    raw = _run(["gh", "pr", "view", str(number), "--repo", REPO, "--json", "state,isDraft,reviewDecision,headRefOid"])
    status = json.loads(raw)
    status["my_review"] = my_latest_review(number)
    _status_cache[number] = (time.time(), status)
    return status


def save_edit(number: int, index: int, body: str) -> dict:
    review = _review(number)
    _item(review, index)
    state = _desk_state(number)
    entry = state["items"].setdefault(str(index), {})
    if entry.get("posted_url"):
        raise DeskError(HTTPStatus.CONFLICT, "this comment is already posted; edit it on GitHub instead")
    entry["body"] = body
    _save_desk_state(number, state)
    return state


def set_dismissed(number: int, index: int, dismissed: bool) -> dict:
    review = _review(number)
    _item(review, index)
    state = _desk_state(number)
    entry = state["items"].setdefault(str(index), {})
    if entry.get("posted_url"):
        raise DeskError(HTTPStatus.CONFLICT, "this comment is already posted")
    if dismissed:
        entry["dismissed_at"] = _now_iso()
    else:
        entry.pop("dismissed_at", None)
    _save_desk_state(number, state)
    return state


def post_comment(number: int, index: int, body: str) -> dict:
    head, file, line = _location(_review(number), index)
    state = _desk_state(number)
    entry = state["items"].setdefault(str(index), {})
    if entry.get("posted_url"):
        raise DeskError(HTTPStatus.CONFLICT, "this comment is already posted")
    payload = json.dumps({"body": body, "commit_id": head, "path": file, "line": line, "side": "RIGHT"})
    raw = _run(
        ["gh", "api", f"repos/{REPO}/pulls/{number}/comments", "--method", "POST", "--input", "-"], stdin=payload
    )
    posted = json.loads(raw)
    entry.update({"body": body, "posted_url": posted.get("html_url"), "posted_at": posted.get("created_at")})
    entry.pop("dismissed_at", None)
    _save_desk_state(number, state)
    return state


def approve(number: int, body: str) -> dict:
    _status_cache.pop(number, None)
    status = pr_status(number)
    if status.get("state") != "OPEN":
        raise DeskError(HTTPStatus.CONFLICT, f"#{number} is {status.get('state', 'not open').lower()}, so it can't be approved")
    if (status.get("my_review") or {}).get("state") == "APPROVED":
        raise DeskError(HTTPStatus.CONFLICT, f"you already approved #{number} on GitHub")
    payload = json.dumps({"event": "APPROVE", "body": body})
    raw = _run(["gh", "api", f"repos/{REPO}/pulls/{number}/reviews", "--method", "POST", "--input", "-"], stdin=payload)
    review = json.loads(raw)
    state = _desk_state(number)
    state.update({"approved_url": review.get("html_url"), "approved_at": review.get("submitted_at")})
    _save_desk_state(number, state)
    _status_cache.pop(number, None)
    _my_verdicts["fetched_at"] = 0.0
    return state


REVIEW_EVENTS = ("COMMENT", "APPROVE", "REQUEST_CHANGES")
SHA = re.compile(r"^[0-9a-f]{40}$")


def _line_spot(data: dict) -> dict:
    path, side, head = str(data.get("path", "")), data.get("side"), str(data.get("head", ""))
    try:
        line = int(data.get("line", 0))
    except (TypeError, ValueError):
        line = 0
    if not path or side not in ("LEFT", "RIGHT") or line < 1 or not SHA.match(head):
        raise DeskError(HTTPStatus.BAD_REQUEST, f"a line comment needs a path, a side, a line and a head SHA (got path={path!r} side={side!r} line={line})")
    spot = {"path": path, "line": line, "side": side, "head": head}
    if data.get("start_line") is None:
        return spot
    start_side = data.get("start_side")
    try:
        start_line = int(data["start_line"])
    except (TypeError, ValueError):
        start_line = 0
    if start_side not in ("LEFT", "RIGHT") or start_line < 1:
        raise DeskError(HTTPStatus.BAD_REQUEST, f"a multi-line comment needs a start side and line (got start_side={start_side!r} start_line={start_line})")
    if (start_side, start_line) != (side, line):
        spot.update({"start_line": start_line, "start_side": start_side})
    return spot


def _range_fields(spot: dict) -> dict:
    return {k: spot[k] for k in ("start_line", "start_side") if k in spot}


def save_draft(number: int, data: dict, body: str) -> dict:
    """Pending line comments live in the desk state until a review submits them."""
    _review(number)
    state = _desk_state(number)
    comments = state.setdefault("line_comments", [])
    draft_id = str(data.get("id", ""))
    if data.get("delete"):
        state["line_comments"] = [c for c in comments if not (c["id"] == draft_id and c["status"] == "draft")]
    elif draft_id:
        draft = next((c for c in comments if c["id"] == draft_id and c["status"] == "draft"), None)
        if draft is None:
            raise DeskError(HTTPStatus.NOT_FOUND, f"#{number} has no pending comment {draft_id}")
        if not body:
            raise DeskError(HTTPStatus.BAD_REQUEST, "the comment is empty")
        draft["body"] = body
    else:
        if not body:
            raise DeskError(HTTPStatus.BAD_REQUEST, "the comment is empty")
        comments.append({"id": secrets.token_hex(6), **_line_spot(data), "body": body, "status": "draft", "created_at": _now_iso()})
    _save_desk_state(number, state)
    return state


def post_line_comment(number: int, data: dict, body: str) -> dict:
    _review(number)
    spot = _line_spot(data)
    if not body:
        raise DeskError(HTTPStatus.BAD_REQUEST, "the comment is empty")
    payload = json.dumps({"body": body, "commit_id": spot["head"], "path": spot["path"], "line": spot["line"], "side": spot["side"], **_range_fields(spot)})
    raw = _run(["gh", "api", f"repos/{REPO}/pulls/{number}/comments", "--method", "POST", "--input", "-"], stdin=payload)
    posted = json.loads(raw)
    state = _desk_state(number)
    state.setdefault("line_comments", []).append(
        {"id": secrets.token_hex(6), **spot, "body": body, "status": "posted", "url": posted.get("html_url"), "posted_at": posted.get("created_at")}
    )
    _save_desk_state(number, state)
    return state


def submit_review(number: int, event: str, body: str) -> dict:
    """One GitHub review carrying the summary and every pending line comment."""
    if event not in REVIEW_EVENTS:
        raise DeskError(HTTPStatus.BAD_REQUEST, f"unknown review event {event!r}")
    _review(number)
    _status_cache.pop(number, None)
    status = pr_status(number)
    if status.get("state") != "OPEN":
        raise DeskError(HTTPStatus.CONFLICT, f"#{number} is {status.get('state', 'not open').lower()}, so it can't be reviewed")
    state = _desk_state(number)
    drafts = [c for c in state.get("line_comments", []) if c["status"] == "draft"]
    if event != "APPROVE" and not body and not drafts:
        raise DeskError(HTTPStatus.BAD_REQUEST, "add a summary or at least one line comment")
    payload: dict = {"event": event, "body": body}
    if drafts:
        heads = {c["head"] for c in drafts}
        payload["commit_id"] = heads.pop() if len(heads) == 1 else status.get("headRefOid")
        payload["comments"] = [{"path": c["path"], "line": c["line"], "side": c["side"], **_range_fields(c), "body": c["body"]} for c in drafts]
    raw = _run(["gh", "api", f"repos/{REPO}/pulls/{number}/reviews", "--method", "POST", "--input", "-"], stdin=json.dumps(payload))
    review = json.loads(raw)
    for c in drafts:
        c.update({"status": "posted", "url": review.get("html_url"), "posted_at": review.get("submitted_at")})
    if event == "APPROVE":
        state.update({"approved_url": review.get("html_url"), "approved_at": review.get("submitted_at")})
    _save_desk_state(number, state)
    _status_cache.pop(number, None)
    _my_verdicts["fetched_at"] = 0.0
    return state


RECHECK_PROMPT = """\
Re-check PR #{number} in {repo}. It was reviewed at commit {reviewed_head}; the author has
since pushed, and the head is now {head}. Both commits are already fetched. The full review is at
~/.claude/pr-reviews/{number}.md: read it for each item's reasoning and the ticket contract.

Decide, for each critical item below, whether its comment still stands at {head}. Start from
`git diff {reviewed_head} {head}`, then read the code with `git show {head}:<path>`. Judge the defect, not the
line: a renamed variable doesn't fix a bug, and a deleted line doesn't either if the defect moved elsewhere.
Only answer for these items; don't look for new problems. Never check anything out, write any file, or post
anything to GitHub or Slack.

{items}

Verdicts: "still_stands" (the comment applies as written), "partly_addressed" (some of it was fixed; the reason
says what's left), "addressed" (the defect is gone). The reason is one plain sentence a reviewer can trust
without opening the code. file and line say where the flagged code sits at {head}, a line the PR changed when
possible, so the comment can still be posted there; for an addressed item, the line that fixed it.

Reply with only this JSON in a ```json fence, one entry per item:
{{"items": [{{"index": 0, "verdict": "still_stands", "reason": "...", "file": "path/at/head.py", "line": 123}}]}}
"""


def _recheck_items_text(review: dict) -> str:
    return "\n\n".join(
        f"Item {i}: {c['title']}\nFlagged at {c['file']}:{c['line']} (reviewed commit)\nComment: {c['comment']}"
        for i, c in enumerate(review.get("critical") or [])
    )


def _parse_recheck(output: str, review: dict, head: str) -> dict:
    blocks = re.findall(r"```json\s*(\{.*?\})\s*```", output, re.S)
    if not blocks:
        raise ValueError("the re-check didn't return its JSON verdicts")
    answers = json.loads(blocks[-1]).get("items")
    count = len(review.get("critical") or [])
    items = {}
    for answer in answers if isinstance(answers, list) else []:
        index = answer.get("index")
        if not (isinstance(index, int) and 0 <= index < count) or answer.get("verdict") not in RECHECK_VERDICTS:
            continue
        line = answer.get("line")
        items[str(index)] = {
            "verdict": answer["verdict"],
            "reason": str(answer.get("reason") or "").strip(),
            "file": str(answer.get("file") or review["critical"][index]["file"]),
            "line": line if isinstance(line, int) and line > 0 else review["critical"][index]["line"],
        }
    if len(items) != count:
        raise ValueError(f"the re-check answered {len(items)} of {count} items")
    return {"reviewed_head": review["head"], "head": head, "checked_at": _now_iso(), "items": items}


class Rechecks:
    """Headless re-checks of a review's critical items against the PR's latest commit, one at a time per PR."""

    def __init__(self):
        self.lock = threading.Lock()
        self.jobs: dict[int, dict] = {}

    def job(self, number: int) -> dict | None:
        return self.jobs.get(number)

    def start(self, number: int) -> dict:
        review = _review(number)
        if not review.get("critical"):
            raise DeskError(HTTPStatus.CONFLICT, f"#{number} had nothing critical to re-check")
        live = json.loads(_run(["gh", "pr", "view", str(number), "--repo", REPO, "--json", "state,headRefOid"]))
        if live["state"] != "OPEN":
            raise DeskError(HTTPStatus.CONFLICT, f"#{number} is {live['state'].lower()}")
        head = live["headRefOid"]
        checked_head = (_recheck(review) or {}).get("head", review["head"])
        if head == checked_head:
            raise DeskError(HTTPStatus.CONFLICT, f"no new commits on #{number} since {head[:9]}")
        with self.lock:
            if (self.jobs.get(number) or {}).get("running"):
                raise DeskError(HTTPStatus.CONFLICT, f"#{number} is already being re-checked")
            self.jobs[number] = {"running": True, "started_at": _now_iso(), "head": head, "error": ""}
        _status_cache.pop(number, None)
        threading.Thread(target=self._run, args=(review, head), daemon=True).start()
        return self.jobs[number]

    def _run(self, review: dict, head: str) -> None:
        number = review["number"]
        job = self.jobs[number]
        try:
            _run(["git", "fetch", "-q", "origin", review["head"], head], cwd=REPO_CHECKOUT)
            prompt = RECHECK_PROMPT.format(
                number=number, repo=REPO, reviewed_head=review["head"], head=head, items=_recheck_items_text(review)
            )
            result = subprocess.run(
                [str(CLAUDE_BIN), "-p", prompt, "--permission-mode", "auto"],
                cwd=REPO_CHECKOUT,
                stdin=subprocess.DEVNULL,
                capture_output=True,
                text=True,
                timeout=RECHECK_TIMEOUT_SECONDS,
            )
            with WATCHER_LOG.open("a") as log:
                log.write(f"\n===== {_now_iso()} recheck #{number} at {head[:9]} (exit {result.returncode})\n{result.stdout}\n{result.stderr}")
            if result.returncode != 0:
                raise ValueError(f"claude exited {result.returncode}")
            recheck = _parse_recheck(result.stdout, review, head)
            path = _recheck_path(number)
            tmp = path.with_suffix(".tmp")
            tmp.write_text(json.dumps(recheck, indent=2))
            tmp.replace(path)
        except subprocess.TimeoutExpired:
            job["error"] = f"the re-check ran past {RECHECK_TIMEOUT_SECONDS // 60} minutes and was stopped"
        except (DeskError, OSError, ValueError) as e:
            job["error"] = str(e)
        finally:
            job.update({"running": False, "finished_at": _now_iso()})


RECHECKS = Rechecks()


def runner_config() -> runner.RunnerConfig:
    return runner.RunnerConfig(
        repo=REPO,
        checkout=REPO_CHECKOUT,
        reviews=REVIEWS,
        claude_bin=CLAUDE_BIN,
        linear_workspace=LINEAR_WORKSPACE,
        my_login=github_login,
    )


def runner_calls() -> runner.Calls:
    return runner.Calls.default(CLAUDE_BIN)


def runnable_find_step() -> flow.Step | None:
    loaded = flow.load_flow(FLOW_DIR)
    return None if flow.runnable_problem(loaded) else loaded.steps[0]


def _valid_hours(hours) -> dict | None:
    if not isinstance(hours, dict) or not isinstance(hours.get("days"), list):
        return None
    days, start, end = hours["days"], hours.get("start"), hours.get("end")
    numbers = [days, [start, end]]
    if not all(isinstance(n, int) and not isinstance(n, bool) for group in numbers for n in group):
        return None
    if not all(1 <= d <= 7 for d in days) or not 0 <= start <= end <= 23:
        return None
    return {"days": sorted(set(days)), "start": start, "end": end}


def working_hours(find_step: flow.Step | None) -> dict:
    """ISO weekdays and an inclusive hour range; the flow's Find step decides them unless running pr-watch."""
    if RUNNER != "flow":
        return {"days": [d + 1 for d in WORKDAYS], "start": WORK_HOURS.start, "end": WORK_HOURS.stop - 1}
    hours = _valid_hours(find_step.settings.get("hours")) if find_step else None
    return hours or _valid_hours(flow.DEFAULTS["find"]["hours"])


def hours_label(hours: dict) -> str:
    runs: list[list[int]] = []
    for day in sorted(set(hours["days"])):
        if runs and day == runs[-1][1] + 1:
            runs[-1][1] = day
        else:
            runs.append([day, day])
    days = [DAY_NAMES[a - 1] if a == b else f"{DAY_NAMES[a - 1]}–{DAY_NAMES[b - 1]}" for a, b in runs] or ["No days"]
    return ", ".join(days + [f"{hours['start']}–{hours['end']}"])


def source_label(find_step: flow.Step | None) -> str:
    if RUNNER != "flow":
        return WATCH_CHANNEL
    return runner.source_label(find_step) if find_step else "review requests"


def recent_step_failures() -> list:
    return runner.visible_step_failures(runner.load_state(REVIEWS))


def step_log(name: str) -> bytes:
    if not LOG_FILE.match(name):
        raise DeskError(HTTPStatus.NOT_FOUND, "no such log")
    path = runner.log_dir(REVIEWS) / name
    if not path.is_file():
        raise DeskError(HTTPStatus.NOT_FOUND, "no such log")
    return path.read_bytes()


class Watcher:
    """Runs one headless pr-watch tick every interval while the desk is open during working hours."""

    def __init__(self):
        self.lock = threading.Lock()
        self.running_since: float | None = None
        self.last_started: float | None = None
        self.last_finished: float | None = None
        self.last_result = ""
        self.last_exit: int | None = None
        self.app_seen_at = 0.0

    def mark_app_open(self) -> None:
        self.app_seen_at = time.time()

    def app_is_open(self) -> bool:
        return time.time() - self.app_seen_at < APP_OPEN_WINDOW_SECONDS

    @staticmethod
    def in_working_hours(moment: datetime.datetime | None = None, hours: dict | None = None) -> bool:
        moment = moment or datetime.datetime.now()
        hours = hours or working_hours(runnable_find_step() if RUNNER == "flow" else None)
        return moment.isoweekday() in hours["days"] and hours["start"] <= moment.hour <= hours["end"]

    @staticmethod
    def last_tick_from_state() -> float | None:
        try:
            iso = json.loads(WATCH_STATE.read_text()).get("last_tick_at")
            return datetime.datetime.fromisoformat(iso).timestamp() if iso else None
        except (OSError, ValueError):
            return None

    def last_tick(self) -> float | None:
        known = [t for t in (self.last_started, self.last_tick_from_state()) if t]
        return max(known) if known else None

    def next_due(self) -> float:
        last = self.last_tick()
        return (last or 0) + WATCH_INTERVAL_SECONDS

    def paused_reason(self, hours: dict | None = None) -> str:
        if not self.in_working_hours(hours=hours):
            return "outside working hours"
        if not self.app_is_open():
            return "desk closed"
        return ""

    def snapshot(self) -> dict:
        iso = lambda t: datetime.datetime.fromtimestamp(t).astimezone().isoformat(timespec="seconds") if t else None
        find_step = runnable_find_step() if RUNNER == "flow" else None
        hours = working_hours(find_step)
        return {
            "running": self.running_since is not None,
            "running_since": iso(self.running_since),
            "last_checked": iso(self.last_tick()),
            "last_finished": iso(self.last_finished),
            "last_result": self.last_result,
            "last_exit": self.last_exit,
            "next_due": iso(self.next_due()),
            "paused": self.paused_reason(hours),
            "interval_minutes": WATCH_INTERVAL_SECONDS // 60,
            "source_label": source_label(find_step),
            "hours_label": hours_label(hours),
            "step_failures": recent_step_failures(),
        }

    def start(self, manual: bool = False) -> bool:
        with self.lock:
            if self.running_since is not None:
                return False
            if not manual and (self.paused_reason() or time.time() < self.next_due()):
                return False
            self.running_since = self.last_started = time.time()
        threading.Thread(target=self._tick, daemon=True).start()
        return True

    def _tick(self) -> None:
        args = [str(CLAUDE_BIN), "-p", WATCH_PROMPT, "--permission-mode", "auto"]
        with WATCHER_LOG.open("a") as log:
            log.write(f"\n===== {_now_iso()} tick start ({RUNNER})\n")
            log.flush()
            try:
                if RUNNER == "flow":
                    self._tick_flow(log)
                    return
                result = subprocess.run(
                    args,
                    cwd=REPO_CHECKOUT,
                    stdin=subprocess.DEVNULL,
                    capture_output=True,
                    text=True,
                    timeout=WATCH_TIMEOUT_SECONDS,
                )
                output = (result.stdout or "").strip()
                log.write(output + "\n" + (result.stderr or ""))
                lines = [l for l in output.splitlines() if l.strip()]
                self.last_result = next((l for l in reversed(lines) if l.startswith("pr-watch:")), lines[-1] if lines else "")
                self.last_exit = result.returncode
            except subprocess.TimeoutExpired:
                self.last_result, self.last_exit = f"tick ran past {WATCH_TIMEOUT_SECONDS // 60} minutes and was stopped", -1
                log.write(self.last_result + "\n")
            except OSError as e:
                self.last_result, self.last_exit = f"couldn't start claude: {e}", -1
                log.write(self.last_result + "\n")
            finally:
                log.write(f"===== {_now_iso()} tick end (exit {self.last_exit})\n")
                self.last_finished = time.time()
                self.running_since = None

    def _tick_flow(self, log) -> None:
        try:
            line = runner.tick(runner_config(), runner_calls(), FLOW_DIR, datetime.datetime.now().astimezone())
        except Exception as e:  # a crashed tick is reported in the watch bar, not left running
            self.last_result, self.last_exit = f"flow: tick crashed ({e!r})", -1
        else:
            self.last_result, self.last_exit = line, 1 if line.startswith("flow: not run") else 0
        log.write(self.last_result + "\n")

    def loop(self) -> None:
        while True:
            try:
                self.start()
            except Exception as e:  # keep the scheduler alive; the next minute tries again
                sys.stderr.write(f"watcher scheduler error: {e}\n")
            time.sleep(60)


WATCHER = Watcher()


def _edited_at() -> str | None:
    mtimes = [p.stat().st_mtime for p in FLOW_DIR.glob("*.md")] if FLOW_DIR.is_dir() else []
    return datetime.datetime.fromtimestamp(max(mtimes)).astimezone().isoformat(timespec="seconds") if mtimes else None


def flow_payload(loaded: flow.Flow | None = None) -> dict:
    loaded = loaded or flow.load_flow(FLOW_DIR)
    return {
        "steps": [dataclasses.asdict(step) for step in loaded.steps],
        "errors": loaded.errors,
        "problem": flow.runnable_problem(loaded),
        "contracts": runner.contracts(),
        "edited_at": _edited_at(),
    }


def _step_file(file: str) -> str:
    if not STEP_FILE.match(file):
        raise DeskError(HTTPStatus.BAD_REQUEST, f"not a step file name: {file[:80]}")
    return file


def open_in_ghostty(number: int) -> dict:
    report = REVIEWS / f"{number}.md"
    if not report.is_file():
        raise DeskError(HTTPStatus.NOT_FOUND, f"no review report for #{number}")
    if not GHOSTTY_APP.is_dir():
        raise DeskError(HTTPStatus.CONFLICT, f"Ghostty isn't installed at {GHOSTTY_APP}; set ghostty_app in desk.config.json")
    workdir = REPO_CHECKOUT if REPO_CHECKOUT.is_dir() else REVIEWS
    prompt = (
        f"Read my review of PR #{number} at {report}. The PR is https://github.com/{REPO}/pull/{number}, "
        f"and its head is fetched locally as refs/desk/pr/{number}; don't check out or switch branches. "
        "Don't post anything to GitHub. Summarize the review in a few lines, then wait for my questions."
    )
    argv = ["open", "-na", str(GHOSTTY_APP), "--args", f"--working-directory={workdir}", "-e", str(CLAUDE_BIN), prompt]
    done = subprocess.run(argv, check=False, capture_output=True, text=True, timeout=15)
    if done.returncode != 0:
        raise DeskError(HTTPStatus.INTERNAL_SERVER_ERROR, f"couldn't open Ghostty: {(done.stderr or '').strip()[-200:]}")
    return {"opened": number}


def _try_number(data: dict) -> int:
    number = data.get("number")
    if isinstance(number, str) and number.strip().isdigit():
        number = int(number)
    if not isinstance(number, int) or isinstance(number, bool) or number <= 0:
        raise DeskError(HTTPStatus.BAD_REQUEST, "give a PR number")
    return number


def flow_get(path: str):
    if path == "/api/flow":
        return flow_payload()
    if path == "/api/skills":
        return flow.list_skills([USER_SKILLS, REPO_CHECKOUT / ".claude/skills"])
    if path == "/api/flow/try":
        return runner.TRIAL.status()
    return None


def flow_post(path: str, data: dict):
    match = STEP_ROUTE.match(path)
    if match:
        instructions = data.get("instructions")
        if isinstance(instructions, str) and len(instructions) > MAX_STEP_INSTRUCTIONS_CHARS:
            raise DeskError(HTTPStatus.BAD_REQUEST, f"keep the instructions under {MAX_STEP_INSTRUCTIONS_CHARS} characters")
        return dataclasses.asdict(flow.save_step(FLOW_DIR, _step_file(match.group(1)), data))
    if path == "/api/flow/add":
        return dataclasses.asdict(flow.add_custom_step(FLOW_DIR))
    if path == "/api/flow/delete":
        file = str(data.get("file", ""))
        flow.delete_step(FLOW_DIR, file)
        return {"deleted": file}
    if path == "/api/flow/order":
        files = data.get("files")
        if not isinstance(files, list) or not all(isinstance(f, str) for f in files):
            raise DeskError(HTTPStatus.BAD_REQUEST, "files must be a list of step file names")
        return flow_payload(flow.reorder(FLOW_DIR, files))
    if path == "/api/flow/reset":
        return {"backup": str(flow.reset_to_starter(FLOW_DIR, STARTER_DIR))}
    if path == "/api/flow/open":
        subprocess.run(["open", str(FLOW_DIR)], check=False, capture_output=True, timeout=10)
        return {"opened": True}
    if path == "/api/flow/try":
        return runner.TRIAL.start(runner_config(), runner_calls(), FLOW_DIR, _try_number(data))
    if path == "/api/flow/try/keep":
        return runner.TRIAL.keep(runner_config(), FLOW_DIR)
    if path == "/api/flow/try/discard":
        runner.TRIAL.discard()
        return runner.TRIAL.status()
    return None


class Handler(BaseHTTPRequestHandler):
    server_version = "PRDesk/1"

    def log_message(self, fmt, *args):
        sys.stderr.write("%s %s\n" % (self.log_date_time_string(), fmt % args))

    def _send(self, status: HTTPStatus, body: bytes, content_type: str) -> None:
        self.send_response(status)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.send_header("X-Content-Type-Options", "nosniff")
        self.end_headers()
        self.wfile.write(body)

    def _json(self, status: HTTPStatus, data) -> None:
        self._send(status, json.dumps(data).encode(), "application/json")

    def _host_is_local(self) -> bool:
        return self.headers.get("Host", "") in ALLOWED_HOSTS

    def _write_is_authorized(self) -> bool:
        origin = self.headers.get("Origin")
        return (
            secrets.compare_digest(self.headers.get("X-Desk-Token", ""), SESSION_TOKEN)
            and (origin is None or origin in ALLOWED_ORIGINS)
            and self.headers.get("Content-Type", "").startswith("application/json")
        )

    def do_GET(self):
        if not self._host_is_local():
            return self._send(HTTPStatus.FORBIDDEN, b"forbidden", "text/plain")
        path, _, query = self.path.partition("?")
        try:
            if path in ("/", "/index.html"):
                client_config = json.dumps({"repo": REPO, "watch_channel": WATCH_CHANNEL, "linear_workspace": LINEAR_WORKSPACE})
                html = (APP_DIR / "index.html").read_text().replace("__DESK_TOKEN__", SESSION_TOKEN).replace("__DESK_CONFIG__", client_config)
                return self._send(HTTPStatus.OK, html.encode(), "text/html; charset=utf-8")
            if path in STATIC:
                name, content_type = STATIC[path]
                return self._send(HTTPStatus.OK, (APP_DIR / name).read_bytes(), content_type)
            if path == "/api/reviews":
                WATCHER.mark_app_open()
                return self._json(HTTPStatus.OK, all_reviews())
            if path == "/api/token":
                return self._json(HTTPStatus.OK, {"token": SESSION_TOKEN})
            if path == "/api/watcher":
                return self._json(HTTPStatus.OK, WATCHER.snapshot())
            log_match = LOG_ROUTE.match(path)
            if log_match:
                return self._send(HTTPStatus.OK, step_log(log_match.group(1)), "text/plain; charset=utf-8")
            if path == "/api/skills" or path.startswith("/api/flow"):
                result = flow_get(path)
                if result is None:
                    return self._send(HTTPStatus.NOT_FOUND, b"not found", "text/plain")
                return self._json(HTTPStatus.OK, result)
            match = ROUTE.match(path)
            if match and match.group(2) == "snippet":
                index = int(dict(p.split("=", 1) for p in query.split("&") if "=" in p).get("i", "-1"))
                return self._json(HTTPStatus.OK, snippet(int(match.group(1)), index))
            if match and match.group(2) == "status":
                return self._json(HTTPStatus.OK, pr_status(int(match.group(1))))
            if match and match.group(2) == "diff":
                return self._json(HTTPStatus.OK, pr_diff(int(match.group(1))))
            return self._send(HTTPStatus.NOT_FOUND, b"not found", "text/plain")
        except DeskError as e:
            return self._json(e.status, {"error": str(e)})
        except OSError as e:
            return self._json(HTTPStatus.INTERNAL_SERVER_ERROR, {"error": str(e)})
        except ValueError:
            return self._json(HTTPStatus.BAD_REQUEST, {"error": "bad request"})

    def do_POST(self):
        if not (self._host_is_local() and self._write_is_authorized()):
            return self._send(HTTPStatus.FORBIDDEN, b"forbidden", "text/plain")
        try:
            length = int(self.headers.get("Content-Length", "0"))
            is_flow = self.path.startswith("/api/flow")
            cap = MAX_STEP_BODY_BYTES if STEP_ROUTE.match(self.path) else MAX_BODY_BYTES
            if is_flow and length > cap:
                raise DeskError(HTTPStatus.REQUEST_ENTITY_TOO_LARGE, f"the request is over {cap} bytes")
            data = json.loads(self.rfile.read(min(length, cap)) or b"{}")
            if is_flow:
                if not isinstance(data, dict):
                    raise DeskError(HTTPStatus.BAD_REQUEST, "send a JSON object")
                result = flow_post(self.path, data)
                if result is None:
                    return self._send(HTTPStatus.NOT_FOUND, b"not found", "text/plain")
                return self._json(HTTPStatus.OK, result)
            if self.path == "/api/watcher/run":
                started = WATCHER.start(manual=True)
                return self._json(HTTPStatus.OK, {"started": started, **WATCHER.snapshot()})
            match = ROUTE.match(self.path)
            if not match:
                return self._send(HTTPStatus.NOT_FOUND, b"not found", "text/plain")
            body = str(data.get("body", "")).strip()
            if len(body) > MAX_COMMENT_CHARS:
                raise DeskError(HTTPStatus.BAD_REQUEST, f"keep it under {MAX_COMMENT_CHARS} characters")
            number = int(match.group(1))
            if match.group(2) == "approve":
                return self._json(HTTPStatus.OK, approve(number, body))
            if match.group(2) == "recheck":
                return self._json(HTTPStatus.OK, RECHECKS.start(number))
            if match.group(2) == "terminal":
                return self._json(HTTPStatus.OK, open_in_ghostty(number))
            if match.group(2) == "drafts":
                return self._json(HTTPStatus.OK, save_draft(number, data, body))
            if match.group(2) == "comment":
                return self._json(HTTPStatus.OK, post_line_comment(number, data, body))
            if match.group(2) == "review":
                return self._json(HTTPStatus.OK, submit_review(number, str(data.get("event", "")), body))
            if match.group(2) == "viewed":
                return self._json(HTTPStatus.OK, set_viewed(number, str(data.get("head", "")), str(data.get("path", "")), bool(data.get("viewed"))))
            if match.group(3) is not None:
                index = int(match.group(3))
                if match.group(4) == "/dismiss":
                    return self._json(HTTPStatus.OK, set_dismissed(number, index, bool(data.get("dismissed"))))
                if not body:
                    raise DeskError(HTTPStatus.BAD_REQUEST, "the comment is empty")
                if match.group(4) == "/post":
                    return self._json(HTTPStatus.OK, post_comment(number, index, body))
                return self._json(HTTPStatus.OK, save_edit(number, index, body))
            return self._send(HTTPStatus.NOT_FOUND, b"not found", "text/plain")
        except DeskError as e:
            return self._json(e.status, {"error": str(e)})
        except flow.StepError as e:
            return self._json(HTTPStatus.BAD_REQUEST, {"error": e.reason, "file": e.file})
        except runner.RunnerError as e:
            return self._json(HTTPStatus.CONFLICT, {"error": str(e)})
        except OSError as e:
            return self._json(HTTPStatus.INTERNAL_SERVER_ERROR, {"error": str(e)})
        except (ValueError, json.JSONDecodeError):
            return self._json(HTTPStatus.BAD_REQUEST, {"error": "bad request"})


if __name__ == "__main__":
    if not REPO:
        sys.exit(f"Set \"repo\" (owner/name) in {CONFIG_FILE}; see desk.config.example.json")
    if RUNNER not in RUNNERS:
        sys.exit(f"\"runner\" in {CONFIG_FILE} must be one of {', '.join(RUNNERS)}, not {RUNNER!r}")
    flow.ensure_flow(FLOW_DIR, STARTER_DIR)
    DESK_DOCS.mkdir(parents=True, exist_ok=True)
    threading.Thread(target=WATCHER.loop, daemon=True).start()
    ThreadingHTTPServer((HOST, PORT), Handler).serve_forever()
