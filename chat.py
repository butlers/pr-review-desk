"""Ask Claude: per-PR chat threads run as headless, resumable Claude sessions that only read code."""

from __future__ import annotations

import datetime
import json
import re
import secrets
import subprocess
import threading
import uuid
from pathlib import Path
from typing import Callable

ANSWER_TIMEOUT_SECONDS = 600
DEFAULT_EFFORT = "low"
ACTIVITY_CHARS = 80
MAX_THREADS_PER_PR = 50
ERROR_TAIL_CHARS = 300
READ_ONLY_TOOLS = "Read,Grep,Glob,Bash"
ALLOWED_BASH = (
    "Bash(git show:*)", "Bash(git diff:*)", "Bash(git log:*)", "Bash(git blame:*)", "Bash(git grep:*)",
    "Bash(git ls-files:*)", "Bash(git merge-base:*)", "Bash(rg:*)", "Bash(grep:*)", "Bash(ls:*)", "Bash(wc:*)",
)
DENIED_TOOLS = (
    "Edit", "Write", "NotebookEdit", "WebFetch", "WebSearch",
    "Bash(gh pr review:*)", "Bash(gh pr comment:*)", "Bash(gh pr merge:*)", "Bash(gh pr close:*)",
    "Bash(gh issue comment:*)", "Bash(gh pr edit:*)", "Bash(gh api:*)", "Bash(git push:*)", "Bash(git checkout:*)",
    "Bash(git switch:*)", "Bash(git reset:*)",
)
SUGGESTION_FENCE = re.compile(r"```review-comment[ \t]*\n(.*?)\n```", re.S)
ANCHOR_SIDES = ("LEFT", "RIGHT")
SHA = re.compile(r"^[0-9a-f]{40}$")


class ChatError(Exception):
    def __init__(self, status: int, message: str):
        super().__init__(message)
        self.status = status


def _now_iso() -> str:
    return datetime.datetime.now().astimezone().isoformat(timespec="seconds")


def split_suggestion(text: str) -> tuple[str, str]:
    """The answer without its review-comment block, and the block's text (the last one wins)."""
    found = SUGGESTION_FENCE.findall(text or "")
    return SUGGESTION_FENCE.sub("", text or "").strip(), (found[-1].strip() if found else "")


def clean_anchor(data) -> dict | None:
    if data in (None, {}):
        return None
    if not isinstance(data, dict):
        raise ChatError(400, "a thread's anchor must be an object")
    path, side, head = str(data.get("path", "")), data.get("side"), str(data.get("head", ""))
    try:
        line = int(data.get("line", 0))
        start_line = int(data["start_line"]) if data.get("start_line") is not None else None
    except (TypeError, ValueError):
        raise ChatError(400, f"a thread's anchor needs whole line numbers (got line={data.get('line')!r})")
    if not path or side not in ANCHOR_SIDES or line < 1 or not SHA.match(head):
        raise ChatError(400, f"a thread's anchor needs a path, a side, a line and a head SHA (got path={path!r} side={side!r} line={line})")
    anchor = {"path": path, "side": side, "line": line, "head": head}
    if start_line is not None:
        start_side = data.get("start_side")
        if start_side not in ANCHOR_SIDES or start_line < 1:
            raise ChatError(400, f"a ranged anchor needs a start side and line (got start_side={start_side!r} start_line={start_line})")
        if (start_side, start_line) != (side, line):
            anchor.update({"start_line": start_line, "start_side": start_side})
    return anchor


def claude_argv(claude_bin: Path, prompt: str, session_id: str, resume: bool, model: str = "", effort: str = DEFAULT_EFFORT) -> list:
    tuning = (["--model", model] if model else []) + (["--effort", effort] if effort else [])
    return [
        str(claude_bin), "-p", prompt, *tuning,
        "--output-format", "stream-json", "--verbose", "--include-partial-messages",
        "--permission-mode", "default", "--strict-mcp-config",
        "--tools", READ_ONLY_TOOLS,
        "--allowedTools", ",".join(("Read", "Grep", "Glob") + ALLOWED_BASH),
        "--disallowedTools", ",".join(DENIED_TOOLS),
        "--resume" if resume else "--session-id", session_id,
    ]


def describe_tool(name: str, raw_input: str) -> str:
    """A short status line for a tool call: which file, search or command."""
    try:
        args = json.loads(raw_input or "{}")
    except ValueError:
        args = {}
    if name == "Read" and args.get("file_path"):
        detail = f"Reading {Path(args['file_path']).name}"
    elif name == "Grep" and args.get("pattern"):
        detail = f"Searching for {args['pattern']}"
    elif name == "Glob" and args.get("pattern"):
        detail = f"Looking for {args['pattern']}"
    elif name == "Bash" and args.get("command"):
        detail = f"Running {args['command']}"
    else:
        detail = f"Using {name}"
    detail = " ".join(detail.split())
    return (detail[:ACTIVITY_CHARS - 1] + "…") if len(detail) > ACTIVITY_CHARS else detail + "…"


class Job:
    """One answer being written: the text so far, the tool in use, and how it ended."""

    def __init__(self):
        self.running = True
        self.text = ""
        self.activity = ""
        self.error = ""
        self.started_at = _now_iso()
        self.result = ""
        self.session_started = False
        self.tool = None

    def snapshot(self) -> dict:
        return {"running": self.running, "text": self.text, "activity": self.activity, "error": self.error, "started_at": self.started_at}

    def feed(self, line: str) -> None:
        try:
            event = json.loads(line)
        except ValueError:
            return
        kind = event.get("type")
        if kind == "system" and event.get("subtype") == "init":
            self.session_started = True
        elif kind == "stream_event":
            inner = event.get("event") or {}
            if inner.get("type") == "message_start" and self.text and not self.text.endswith("\n\n"):
                self.text += "\n\n"
            elif inner.get("type") == "content_block_start" and (inner.get("content_block") or {}).get("type") == "tool_use":
                self.tool = {"name": inner["content_block"].get("name", "a tool"), "input": ""}
                self.activity = f"Using {self.tool['name']}…"
            elif inner.get("type") == "content_block_delta" and (inner.get("delta") or {}).get("type") == "input_json_delta" and self.tool:
                self.tool["input"] += inner["delta"].get("partial_json", "")
            elif inner.get("type") == "content_block_stop" and self.tool:
                self.activity = describe_tool(self.tool["name"], self.tool["input"])
                self.tool = None
            elif inner.get("type") == "content_block_delta" and (inner.get("delta") or {}).get("type") == "text_delta":
                self.text += inner["delta"].get("text", "")
                self.activity = ""
        elif kind == "result":
            self.result = event.get("result") or ""
            if event.get("is_error"):
                self.error = self.result or f"Claude stopped ({event.get('subtype', 'error')})"


class Chats:
    def __init__(self, claude_bin: Path, spawn: Callable = subprocess.Popen, timeout: int = ANSWER_TIMEOUT_SECONDS,
                 model: str = "", effort: str = DEFAULT_EFFORT):
        self.claude_bin = claude_bin
        self.model = model
        self.effort = effort
        self.spawn = spawn
        self.timeout = timeout
        self.lock = threading.RLock()
        self.jobs: dict[tuple, Job] = {}

    def _load(self, path: Path) -> dict:
        return json.loads(path.read_text()) if path.exists() else {"threads": []}

    def _save(self, path: Path, data: dict) -> None:
        tmp = path.with_suffix(".tmp")
        tmp.write_text(json.dumps(data, indent=2))
        tmp.replace(path)

    def threads(self, path: Path, key: str) -> list:
        with self.lock:
            threads = self._load(path)["threads"]
            for t in threads:
                job = self.jobs.get((key, t["id"]))
                t["job"] = job.snapshot() if job else None
            return threads

    def thread(self, path: Path, key: str, thread_id: str) -> dict:
        found = next((t for t in self.threads(path, key) if t["id"] == thread_id), None)
        if found is None:
            raise ChatError(404, f"no chat thread {thread_id!r} on {key}")
        return found

    def delete(self, path: Path, key: str, thread_id: str) -> list:
        with self.lock:
            job = self.jobs.get((key, thread_id))
            if job and job.running:
                raise ChatError(409, f"thread {thread_id} on {key} is still answering; wait for it to finish")
            data = self._load(path)
            data["threads"] = [t for t in data["threads"] if t["id"] != thread_id]
            self._save(path, data)
            self.jobs.pop((key, thread_id), None)
        return self.threads(path, key)

    def ask(self, path: Path, key: str, cwd: Path, text: str, thread_id: str = "", anchor=None,
            preamble: Callable[[dict | None], str] | None = None) -> dict:
        """Add the question to a thread (a new one when no id is given) and start Claude answering it."""
        text = (text or "").strip()
        if not text:
            raise ChatError(400, "ask a question first")
        with self.lock:
            data = self._load(path)
            if thread_id:
                thread = next((t for t in data["threads"] if t["id"] == thread_id), None)
                if thread is None:
                    raise ChatError(404, f"no chat thread {thread_id!r} on {key}")
                job = self.jobs.get((key, thread_id))
                if job and job.running:
                    raise ChatError(409, f"thread {thread_id} on {key} is still answering the last question")
            else:
                if len(data["threads"]) >= MAX_THREADS_PER_PR:
                    raise ChatError(409, f"{key} already has {MAX_THREADS_PER_PR} chat threads; delete one first")
                anchor = clean_anchor(anchor)
                thread = {"id": secrets.token_hex(6), "anchor": anchor, "session_id": str(uuid.uuid4()),
                          "session_started": False, "created_at": _now_iso(), "messages": []}
                data["threads"].append(thread)
            first = not thread["messages"]
            prompt = (preamble(thread["anchor"]) + "\n\nMy question: " + text) if first and preamble else text
            thread["messages"].append({"role": "user", "text": text, "at": _now_iso()})
            thread["updated_at"] = _now_iso()
            self._save(path, data)
            job = Job()
            self.jobs[(key, thread["id"])] = job
        argv = claude_argv(self.claude_bin, prompt, thread["session_id"], thread["session_started"], self.model, self.effort)
        threading.Thread(target=self._run, args=(path, key, thread["id"], job, argv, cwd), daemon=True).start()
        return self.thread(path, key, thread["id"])

    def _run(self, path: Path, key: str, thread_id: str, job: Job, argv: list, cwd: Path) -> None:
        stderr = ""
        try:
            proc = self.spawn(argv, cwd=str(cwd), stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
                              stderr=subprocess.PIPE, text=True)
            timer = threading.Timer(self.timeout, proc.kill)
            timer.start()
            try:
                for line in proc.stdout:
                    job.feed(line)
                stderr = proc.stderr.read() if proc.stderr else ""
                code = proc.wait()
            finally:
                timer.cancel()
            if code != 0 and not job.error:
                job.error = (f"the answer ran past {self.timeout // 60} minutes and was stopped" if code < 0
                             else f"claude exited {code}: {stderr.strip()[-ERROR_TAIL_CHARS:] or 'no output'}")
        except OSError as e:
            job.error = f"couldn't start claude: {e}"
        finally:
            answer = (job.result or job.text).strip()
            with self.lock:
                data = self._load(path)
                thread = next((t for t in data["threads"] if t["id"] == thread_id), None)
                if thread is not None:
                    if job.session_started:
                        thread["session_started"] = True
                    if answer:
                        body, suggestion = split_suggestion(answer)
                        message = {"role": "claude", "text": body, "at": _now_iso()}
                        if suggestion and thread.get("anchor"):
                            message["suggestion"] = suggestion
                        thread["messages"].append(message)
                    if job.error:
                        thread["messages"].append({"role": "error", "text": job.error, "at": _now_iso()})
                    thread["updated_at"] = _now_iso()
                    self._save(path, data)
                job.running = False
                job.activity = ""
