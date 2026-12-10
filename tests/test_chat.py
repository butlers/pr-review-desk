import io
import json
import tempfile
import time
import unittest
from pathlib import Path
from unittest import mock

import chat
import server

HEAD = "b" * 40
ANCHOR = {"path": "webhooks/delivery.py", "side": "RIGHT", "line": 126, "head": HEAD}


def stream(*texts, result=None, init=True, is_error=False):
    lines = [{"type": "system", "subtype": "init", "session_id": "s"}] if init else []
    for text in texts:
        lines.append({"type": "stream_event", "event": {"type": "message_start"}})
        lines.append({"type": "stream_event", "event": {"type": "content_block_delta", "delta": {"type": "text_delta", "text": text}}})
    lines.append({"type": "result", "subtype": "error" if is_error else "success", "is_error": is_error,
                  "result": result if result is not None else texts[-1] if texts else ""})
    return "".join(json.dumps(l) + "\n" for l in lines)


class FakeProc:
    def __init__(self, out, code=0, stderr=""):
        self.stdout = io.StringIO(out)
        self.stderr = io.StringIO(stderr)
        self.code = code

    def wait(self):
        return self.code

    def kill(self):
        self.code = -9


class Spawner:
    def __init__(self, *procs):
        self.procs = list(procs)
        self.calls = []

    def __call__(self, argv, **kwargs):
        self.calls.append((argv, kwargs))
        return self.procs.pop(0)


class ChatsTest(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.path = self.root / "482.chat.json"

    def chats(self, *procs):
        self.spawn = Spawner(*procs)
        return chat.Chats(Path("/bin/claude"), spawn=self.spawn)

    def settle(self, chats, thread_id):
        deadline = time.time() + 5
        while chats.jobs[("acme/web#482", thread_id)].running:
            self.assertLess(time.time(), deadline, "the answer never finished")
            time.sleep(0.01)
        return chats.thread(self.path, "acme/web#482", thread_id)

    def ask(self, chats, text, **kw):
        return chats.ask(self.path, "acme/web#482", self.root, text, preamble=lambda a: f"CONTEXT for {a and a['line']}", **kw)

    def test_a_line_thread_starts_a_session_with_context_and_lifts_out_the_suggested_comment(self):
        answer = "It holds the worker.\n\n```review-comment\nCould this re-enqueue instead?\n```"
        chats = self.chats(FakeProc(stream("Let me look.", answer)))
        started = self.ask(chats, "Is sleeping safe here?", anchor=ANCHOR)
        thread = self.settle(chats, started["id"])

        argv = self.spawn.calls[0][0]
        self.assertEqual(argv[argv.index("--session-id") + 1], thread["session_id"])
        self.assertNotIn("--resume", argv)
        self.assertEqual(argv[2], "CONTEXT for 126\n\nMy question: Is sleeping safe here?")
        self.assertIn("Edit", argv[argv.index("--disallowedTools") + 1].split(","))
        self.assertEqual(argv[argv.index("--effort") + 1], "low")
        self.assertNotIn("--model", argv)
        self.assertEqual(self.spawn.calls[0][1]["cwd"], str(self.root))
        self.assertEqual([m["role"] for m in thread["messages"]], ["user", "claude"])
        self.assertEqual(thread["messages"][1]["text"], "It holds the worker.")
        self.assertEqual(thread["messages"][1]["suggestion"], "Could this re-enqueue instead?")
        self.assertTrue(thread["session_started"])
        self.assertEqual(thread["anchor"], ANCHOR)

    def test_a_follow_up_resumes_the_session_with_just_the_question(self):
        chats = self.chats(FakeProc(stream("First.")), FakeProc(stream("Second.")))
        first = self.settle(chats, self.ask(chats, "One?")["id"])
        second = self.settle(chats, self.ask(chats, "Two?", thread_id=first["id"])["id"])

        argv = self.spawn.calls[1][0]
        self.assertEqual(argv[argv.index("--resume") + 1], first["session_id"])
        self.assertEqual(argv[2], "Two?")
        self.assertEqual([m["text"] for m in second["messages"]], ["One?", "First.", "Two?", "Second."])

    def test_a_whole_pr_thread_never_carries_a_suggestion(self):
        chats = self.chats(FakeProc(stream("Fine.\n```review-comment\nnit\n```")))
        thread = self.settle(chats, self.ask(chats, "Summary?")["id"])
        self.assertIsNone(thread["anchor"])
        self.assertNotIn("suggestion", thread["messages"][1])

    def test_a_second_question_waits_for_the_first_answer(self):
        chats = self.chats(FakeProc(stream("x")))
        job = chat.Job()
        chats.jobs[("acme/web#482", "t1")] = job
        self.path.write_text(json.dumps({"threads": [{"id": "t1", "anchor": None, "session_id": "s", "session_started": True, "messages": [{"role": "user", "text": "q"}]}]}))
        with self.assertRaises(chat.ChatError) as caught:
            self.ask(chats, "again?", thread_id="t1")
        self.assertEqual(caught.exception.status, 409)
        with self.assertRaises(chat.ChatError):
            chats.delete(self.path, "acme/web#482", "t1")

    def test_a_failed_run_keeps_the_question_and_says_why(self):
        chats = self.chats(FakeProc("", code=1, stderr="Error: not logged in"))
        thread = self.settle(chats, self.ask(chats, "Hello?")["id"])
        self.assertEqual([m["role"] for m in thread["messages"]], ["user", "error"])
        self.assertIn("not logged in", thread["messages"][1]["text"])
        self.assertFalse(thread["session_started"])

    def test_a_session_that_never_started_is_started_again_not_resumed(self):
        chats = self.chats(FakeProc("", code=1, stderr="boom"), FakeProc(stream("ok")))
        first = self.settle(chats, self.ask(chats, "Hello?")["id"])
        self.settle(chats, self.ask(chats, "Again?", thread_id=first["id"])["id"])
        self.assertIn("--session-id", self.spawn.calls[1][0])

    def test_deleting_a_thread_removes_only_it(self):
        chats = self.chats(FakeProc(stream("a")), FakeProc(stream("b")))
        keep = self.settle(chats, self.ask(chats, "Keep?")["id"])
        drop = self.settle(chats, self.ask(chats, "Drop?")["id"])
        left = chats.delete(self.path, "acme/web#482", drop["id"])
        self.assertEqual([t["id"] for t in left], [keep["id"]])

    def test_bad_anchors_are_refused_with_the_reason(self):
        for bad in ({"path": "a.py", "side": "UP", "line": 1, "head": HEAD},
                    {"path": "a.py", "side": "RIGHT", "line": 0, "head": HEAD},
                    {"path": "a.py", "side": "RIGHT", "line": 3, "head": "nope"},
                    {"path": "a.py", "side": "RIGHT", "line": 3, "head": HEAD, "start_line": 1}):
            with self.subTest(anchor=bad), self.assertRaises(chat.ChatError):
                chat.clean_anchor(bad)
        ranged = chat.clean_anchor({**ANCHOR, "start_line": 120, "start_side": "RIGHT"})
        self.assertEqual((ranged["start_line"], ranged["line"]), (120, 126))


class ActivityTest(unittest.TestCase):
    def test_a_tool_call_says_which_file_search_or_command(self):
        job = chat.Job()
        start = {"type": "stream_event", "event": {"type": "content_block_start", "content_block": {"type": "tool_use", "name": "Bash"}}}
        part = lambda s: {"type": "stream_event", "event": {"type": "content_block_delta", "delta": {"type": "input_json_delta", "partial_json": s}}}
        stop = {"type": "stream_event", "event": {"type": "content_block_stop"}}
        for event in (start, part('{"command": "git show '), part(f'{HEAD[:9]}:a.py"}}'), stop):
            job.feed(json.dumps(event))
        self.assertEqual(job.activity, f"Running git show {HEAD[:9]}:a.py…")
        self.assertEqual(chat.describe_tool("Read", '{"file_path": "/x/webhooks/delivery.py"}'), "Reading delivery.py…")
        self.assertEqual(chat.describe_tool("Grep", "not json"), "Using Grep…")

    def test_the_desk_config_can_change_model_and_effort(self):
        argv = chat.claude_argv(Path("/bin/claude"), "q", "s", False, model="sonnet", effort="medium")
        self.assertEqual((argv[argv.index("--model") + 1], argv[argv.index("--effort") + 1]), ("sonnet", "medium"))


class PreambleTest(unittest.TestCase):
    def setUp(self):
        self.diff = {"head": HEAD, "base": "main", "merge_base": "c" * 40,
                     "files": server._parse_diff("diff --git a/w.py b/w.py\n@@ -1,2 +1,2 @@\n keep\n-old\n+new\n")}
        self.t = server.Target(repo="acme/web", folder=Path(tempfile.mkdtemp()), checkout=Path("/nowhere"), watched=True, enabled=True)
        for name, value in (("_review", lambda t, n: {"title": "Retry budget"}), ("pr_diff", lambda t, n: self.diff),
                            ("_show", lambda t, head, path: "keep\nnew\n")):
            patcher = mock.patch.object(server, name, value)
            patcher.start()
            self.addCleanup(patcher.stop)

    def test_a_line_question_carries_the_file_at_head_so_claude_needs_no_tools(self):
        text = server.chat_preamble(self.t, 7, {"path": "w.py", "side": "RIGHT", "line": 2, "head": HEAD})
        self.assertIn("modified  w.py (+1 -1)", text)
        self.assertIn("    2 new", text)
        self.assertIn("```diff\n+new\n```", text)
        self.assertTrue(text.endswith("Run a tool only when the answer depends on code that isn't shown here."))

    def test_a_whole_pr_question_carries_the_diff_unless_it_is_too_long(self):
        self.assertIn("```diff\n--- w.py\n+++ w.py\n@@ -1,2 +1,2 @@\n keep\n-old\n+new", server.chat_preamble(self.t, 7, None))
        with mock.patch.object(server, "CHAT_DIFF_LINES", 2):
            self.assertNotIn("full diff", server.chat_preamble(self.t, 7, None))


class AnchorExcerptTest(unittest.TestCase):
    def test_the_excerpt_covers_the_anchored_range_across_both_sides(self):
        files = server._parse_diff(
            "diff --git a/w.py b/w.py\n@@ -1,3 +1,3 @@\n keep\n-old\n+new\n tail\n"
        )
        diff = {"files": files}
        ranged = {"path": "w.py", "side": "RIGHT", "line": 2, "start_side": "LEFT", "start_line": 2, "head": HEAD}
        self.assertEqual(server._anchor_excerpt(diff, ranged), "-old\n+new")
        self.assertEqual(server._anchor_excerpt(diff, {**ANCHOR, "path": "other.py"}), "(this file isn't in the diff)")


if __name__ == "__main__":
    unittest.main()
