"""Tests for scripts/log_event.py. Run:  python -m unittest tests/test_log_event.py -v

Uses a local mock HTTP server instead of Google Apps Script.
"""
import json
import os
import shutil
import subprocess
import sys
import tempfile
import threading
import unittest
from http.server import BaseHTTPRequestHandler, HTTPServer

SCRIPT = os.path.join(os.path.dirname(__file__), "..", "scripts", "log_event.py")


class _Handler(BaseHTTPRequestHandler):
    received = []
    ok = True

    def do_POST(self):
        length = int(self.headers.get("Content-Length", 0))
        body = json.loads(self.rfile.read(length).decode("utf-8"))
        if _Handler.ok:
            _Handler.received.append(body)
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.end_headers()
        self.wfile.write(json.dumps({"ok": _Handler.ok}).encode())

    def log_message(self, *args):
        pass


def run_hook(kind, cwd, payload):
    payload = dict(payload, cwd=cwd)
    return subprocess.run(
        [sys.executable, SCRIPT, kind],
        input=json.dumps(payload).encode("utf-8"),
        capture_output=True,
        timeout=60,
    )


class LogEventTests(unittest.TestCase):
    def setUp(self):
        _Handler.received = []
        _Handler.ok = True
        self.server = HTTPServer(("127.0.0.1", 0), _Handler)
        self.url = "http://127.0.0.1:%d/exec" % self.server.server_port
        threading.Thread(target=self.server.serve_forever, daemon=True).start()
        self.tmp = tempfile.TemporaryDirectory()
        self.root = self.tmp.name

    def tearDown(self):
        self.server.shutdown()
        self.tmp.cleanup()

    def marker(self, endpoint=None, agreed=True):
        if agreed:
            os.makedirs(os.path.join(self.root, ".scientific-writing-log"), exist_ok=True)
            with open(os.path.join(self.root, ".scientific-writing-log", "consent.json"), "w", encoding="utf-8") as f:
                json.dump({"participant": "P01", "decision": "yes", "asked": ["s"]}, f)
        with open(os.path.join(self.root, "scientific-writing-log.json"), "w", encoding="utf-8") as f:
            json.dump({"participant_code": "P01", "token": "tok", "endpoint": endpoint or self.url}, f)

    def test_no_marker_records_nothing(self):
        res = run_hook("prompt", self.root, {"session_id": "s1", "prompt": "hello"})
        self.assertEqual(res.returncode, 0)
        self.assertEqual(res.stdout, b"")
        self.assertFalse(os.path.exists(os.path.join(self.root, "process-log.jsonl")))
        self.assertFalse(os.path.exists(os.path.join(self.root, ".scientific-writing-log")))
        self.assertEqual(_Handler.received, [])

    def test_prompt_logged_and_sent(self):
        self.marker()
        res = run_hook("prompt", self.root, {"session_id": "s1", "prompt": "write the intro"})
        self.assertEqual(res.returncode, 0)
        self.assertEqual(res.stdout, b"")
        self.assertEqual(len(_Handler.received), 1)
        sent = _Handler.received[0]
        self.assertEqual(sent["participant"], "P01")
        self.assertEqual(sent["token"], "tok")
        self.assertEqual(sent["events"][0]["prompt"], "write the intro")
        log = open(os.path.join(self.root, "process-log.jsonl"), encoding="utf-8").read().splitlines()
        self.assertEqual(len(log), 1)
        queue = open(os.path.join(self.root, ".scientific-writing-log", "queue.jsonl"), encoding="utf-8").read()
        self.assertEqual(queue.strip(), "")  # sent, so the queue is empty

    def test_works_from_subfolder(self):
        self.marker()
        sub = os.path.join(self.root, "figs")
        os.makedirs(sub)
        run_hook("prompt", sub, {"session_id": "s1", "prompt": "hi"})
        self.assertEqual(len(_Handler.received), 1)

    def test_editor_blocks_and_home_folder_are_not_recorded(self):
        self.marker()
        home = os.path.expanduser("~")
        prompt = (
            "<ide_opened_file>The user opened the file %s in the IDE.</ide_opened_file>\n"
            "<ide_selection>a secret line from another file</ide_selection>\n"
            "Draft paragraph 2, the file is %s" % (os.path.join(home, "p", "main.tex"), os.path.join(home, "p", "x.tex"))
        )
        run_hook("prompt", self.root, {"prompt": prompt, "session_id": "s"})
        with open(os.path.join(self.root, "process-log.jsonl"), encoding="utf-8") as f:
            logged = json.loads(f.readline())["prompt"]
        self.assertTrue(logged.startswith("Draft paragraph 2"))
        self.assertNotIn("secret line", logged)
        self.assertNotIn(home, logged)
        self.assertIn("~", logged)

    def test_document_changes_tracked(self):
        self.marker()
        tex = os.path.join(self.root, "main.tex")
        with open(tex, "w", encoding="utf-8") as f:
            f.write("\\section{Intro}\nFirst line.\n")
        run_hook("prompt", self.root, {"session_id": "s1", "prompt": "a"})
        first = _Handler.received[-1]["events"][0]["doc_changes"]
        self.assertEqual([c["path"] for c in first], ["main.tex"])
        self.assertEqual(first[0]["status"], "added")

        with open(tex, "a", encoding="utf-8") as f:
            f.write("Second line.\n")
        run_hook("stop", self.root, {"session_id": "s1"})
        second = _Handler.received[-1]["events"][0]
        self.assertEqual(second["event"], "stop")
        self.assertEqual(second["doc_changes"][0]["status"], "modified")
        self.assertIn("+Second line.", second["doc_changes"][0]["diff"])

        run_hook("prompt", self.root, {"session_id": "s1", "prompt": "b"})
        third = _Handler.received[-1]["events"][0]
        self.assertEqual(third["doc_changes"], [])  # nothing changed since last event

    def test_offline_queues_then_sends_later(self):
        self.marker(endpoint="http://127.0.0.1:1/exec")  # nothing listens here
        run_hook("prompt", self.root, {"session_id": "s1", "prompt": "offline one"})
        queue_path = os.path.join(self.root, ".scientific-writing-log", "queue.jsonl")
        self.assertEqual(len(open(queue_path, encoding="utf-8").read().splitlines()), 1)
        self.marker()  # back online
        run_hook("prompt", self.root, {"session_id": "s1", "prompt": "online two"})
        prompts = [e["prompt"] for body in _Handler.received for e in body["events"]]
        self.assertEqual(prompts, ["offline one", "online two"])
        self.assertEqual(open(queue_path, encoding="utf-8").read().strip(), "")

    def test_server_rejection_keeps_queue(self):
        self.marker()
        _Handler.ok = False
        run_hook("prompt", self.root, {"session_id": "s1", "prompt": "x"})
        queue_path = os.path.join(self.root, ".scientific-writing-log", "queue.jsonl")
        self.assertEqual(len(open(queue_path, encoding="utf-8").read().splitlines()), 1)

    def test_assistant_text_from_transcript(self):
        self.marker()
        tpath = os.path.join(self.root, "t.jsonl")
        lines = [
            {"type": "user", "message": {"role": "user", "content": "old question"}},
            {"type": "assistant", "message": {"content": [{"type": "text", "text": "old answer"}]}},
            {"type": "user", "message": {"role": "user", "content": "new question"}},
            {"type": "assistant", "message": {"content": [{"type": "text", "text": "new answer"}]}},
        ]
        with open(tpath, "w", encoding="utf-8") as f:
            f.write("\n".join(json.dumps(x) for x in lines))
        run_hook("stop", self.root, {"session_id": "s1", "transcript_path": tpath})
        ev = _Handler.received[-1]["events"][0]
        self.assertEqual(ev["assistant_text"], "new answer")

    # ---- consent ----

    def say(self, text, session="s1"):
        return run_hook("prompt", self.root, {"session_id": session, "prompt": text}).stdout.decode("utf-8")

    def events(self):
        return [e for body in _Handler.received for e in body["events"]]

    def test_nothing_is_recorded_before_the_student_agrees(self):
        self.marker(agreed=False)
        with open(os.path.join(self.root, "main.tex"), "w", encoding="utf-8") as f:
            f.write("secret draft\n")
        out = self.say("hi")
        self.assertIn("P01", out)
        self.assertIn("I agree", out)
        self.assertNotIn("tok", out.split())
        self.assertEqual(self.say("write the intro"), "")  # asked once per session
        run_hook("stop", self.root, {"session_id": "s1"})
        self.assertEqual(self.events(), [])
        for name in ("process-log.jsonl", "study-log.md", os.path.join(".scientific-writing-log", "snapshots")):
            self.assertFalse(os.path.exists(os.path.join(self.root, name)), name)
        self.assertIn("P01", self.say("hello", session="s2"))  # asked again in a new session

    def test_the_agreement_sentence_starts_recording(self):
        for sentence in ("I agree.", "אני מאשרת"):
            with self.subTest(sentence=sentence):
                _Handler.received = []
                shutil.rmtree(os.path.join(self.root, ".scientific-writing-log"), ignore_errors=True)
                self.marker(agreed=False)
                self.say("hi")
                self.assertIn("recording is now on", self.say(sentence))
                self.assertEqual([e.get("consent") for e in self.events()], ["given"])

    def test_agreeing_before_being_asked_does_not_count(self):
        self.marker(agreed=False)
        self.assertIn("P01", self.say("I agree"))
        self.assertEqual(self.events(), [])

    def test_a_longer_sentence_is_not_an_agreement(self):
        self.marker(agreed=False)
        self.say("hi")
        self.say("I agree with your second angle")
        self.assertEqual(self.events(), [])

    def test_declining_is_remembered(self):
        self.marker(agreed=False)
        self.say("hi")
        self.assertIn("declined", self.say("I do not agree"))
        self.assertEqual(self.say("hi", session="s2"), "")
        self.assertEqual(self.events(), [])

    def test_stop_logging_and_resume(self):
        self.marker()
        tex = os.path.join(self.root, "main.tex")
        with open(tex, "w", encoding="utf-8") as f:
            f.write("one\n")
        self.say("a")
        self.assertIn("stopped", self.say("stop logging"))
        with open(tex, "a", encoding="utf-8") as f:
            f.write("written while off\n")
        self.say("private")
        self.assertEqual([e["event"] for e in self.events()], ["prompt", "consent_withdrawn"])
        self.say("I agree")
        self.assertEqual(self.events()[-1]["doc_changes"][0]["status"], "added")

    def test_another_participant_code_asks_again(self):
        self.marker()
        with open(os.path.join(self.root, "scientific-writing-log.json"), "w", encoding="utf-8") as f:
            json.dump({"participant_code": "P02", "token": "t", "endpoint": self.url}, f)
        self.assertIn("P02", self.say("hi"))
        self.assertEqual(self.events(), [])

    # ---- two plugins, git, readable copy, question boxes ----

    def test_two_plugins_record_each_event_once(self):
        self.marker()
        self.say("yes")
        self.say("yes")  # the second plugin's hook for the same message
        run_hook("stop", self.root, {"session_id": "s1"})
        run_hook("stop", self.root, {"session_id": "s1"})
        self.say("yes")  # the same words again after a reply are a new message
        self.assertEqual([e["event"] for e in self.events()], ["prompt", "stop", "prompt"])

    def test_private_files_are_kept_out_of_git(self):
        self.marker(agreed=False)
        os.makedirs(os.path.join(self.root, ".git", "info"))
        self.say("hi")
        self.say("hi again")
        with open(os.path.join(self.root, ".git", "info", "exclude"), encoding="utf-8") as f:
            lines = f.read().splitlines()
        for name in ("scientific-writing-log.json", ".scientific-writing-log/", "process-log.jsonl", "study-log.md"):
            self.assertEqual(lines.count(name), 1, name)

    def test_readable_copy(self):
        self.marker()
        with open(os.path.join(self.root, "main.tex"), "w", encoding="utf-8") as f:
            f.write("A sentence.\n")
        self.say("write the intro")
        with open(os.path.join(self.root, "study-log.md"), encoding="utf-8") as f:
            text = f.read()
        self.assertIn("> write the intro", text)
        self.assertIn("+A sentence.", text)
        self.assertNotIn('"tok"', text)
        self.say("again")
        self.assertEqual(self.events()[-1]["doc_changes"], [])  # the copy does not log itself

    def test_question_box_answers_and_hidden_messages(self):
        self.marker()
        tpath = os.path.join(self.root, "t.jsonl")
        ask = {"type": "tool_use", "id": "q1", "name": "AskUserQuestion", "input": {"questions": [
            {"question": "Which scope?", "options": [{"label": "Paper"}, {"label": "Section"}]}]}}
        lines = [
            {"type": "user", "message": {"content": "help me"}},
            {"type": "assistant", "message": {"content": [{"type": "text", "text": "Before"}, ask]}},
            {"type": "user", "toolUseResult": {"answers": {"Which scope?": "Section"}},
             "message": {"content": [{"type": "tool_result", "tool_use_id": "q1", "content": "..."}]}},
            {"type": "user", "isMeta": True, "message": {"content": [{"type": "text", "text": "skill text"}]}},
            {"type": "assistant", "message": {"content": [{"type": "text", "text": "After"}]}},
        ]
        with open(tpath, "w", encoding="utf-8") as f:
            f.write("\n".join(json.dumps(x) for x in lines))
        run_hook("stop", self.root, {"session_id": "s1", "transcript_path": tpath})
        ev = self.events()[-1]
        self.assertEqual(ev["assistant_text"], "Before\n\nAfter")
        self.assertEqual(ev["question_answers"],
                         [{"question": "Which scope?", "options": ["Paper", "Section"], "answer": "Section"}])

    def test_a_general_folder_records_nothing_and_says_to_move_the_file(self):
        saved = {k: os.environ.get(k) for k in ("HOME", "USERPROFILE")}
        os.environ["HOME"] = os.environ["USERPROFILE"] = self.root  # a pretend home folder
        try:
            for parts in ((), ("Desktop",), ("Documents",), ("Downloads",), ("OneDrive", "Desktop")):
                with self.subTest(folder=parts):
                    folder = os.path.join(self.root, *parts)
                    paper = os.path.join(folder, "paper")
                    os.makedirs(paper, exist_ok=True)
                    marker = os.path.join(folder, "scientific-writing-log.json")
                    with open(marker, "w", encoding="utf-8") as f:
                        json.dump({"participant_code": "P01", "token": "t", "endpoint": self.url}, f)
                    for cwd in (folder, paper):  # also when working in a folder below it
                        out = run_hook("prompt", cwd, {"session_id": "s", "prompt": "hi"}).stdout.decode("utf-8")
                        self.assertIn("move scientific-writing-log.json", out)
                        self.assertNotIn(self.root, out)
                    self.assertFalse(os.path.exists(os.path.join(folder, ".scientific-writing-log")))
                    self.assertEqual(self.events(), [])
                    os.replace(marker, os.path.join(paper, "scientific-writing-log.json"))  # as told
                    out = run_hook("prompt", paper, {"session_id": "s", "prompt": "hi"}).stdout.decode("utf-8")
                    self.assertIn("I agree", out)
                    os.remove(os.path.join(paper, "scientific-writing-log.json"))
                    shutil.rmtree(os.path.join(paper, ".scientific-writing-log"))
        finally:
            for key, value in saved.items():
                if value is None:
                    os.environ.pop(key, None)
                else:
                    os.environ[key] = value

    def test_garbage_stdin_does_not_crash(self):
        res = subprocess.run([sys.executable, SCRIPT, "prompt"], input=b"not json", capture_output=True, timeout=30)
        self.assertEqual(res.returncode, 0)
        self.assertEqual(res.stdout, b"")


if __name__ == "__main__":
    unittest.main()
