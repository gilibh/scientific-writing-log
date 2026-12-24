#!/usr/bin/env python3
"""Scientific Writing Log: a Claude Code hook script.

Usage (from hooks.json):  python log_event.py prompt|stop
Claude Code passes the hook input as JSON on stdin.

Behaviour:
  * Does nothing unless a `scientific-writing-log.json` marker file exists in the working
    folder or one of its parents. So it never records anything outside a study project.
  * Records nothing when the marker is in a general folder (home, Desktop, Documents, Downloads, a drive
    or cloud-drive root), which holds files that are not the paper; it asks the student to move the file.
  * Records nothing until the student agrees by sending a fixed sentence. The script itself
    reads that sentence, so consent does not depend on the model. They can stop the same way.
  * Builds one JSON event (prompt text or assistant reply, answers given in question boxes, plus
    document changes since the previous event) and appends it to `process-log.jsonl`, to the
    readable `study-log.md`, and to a local queue.
  * Tries to send the queue to the researcher's Apps Script web app. If that fails
    (offline, server error) the events stay in the queue and are sent next time.
  * Always exits 0, so it can never disturb the student's session. It prints only when the
    agent must tell the student something about consent.

Marker file `scientific-writing-log.json`:
  {"participant_code": "P01", "token": "...", "endpoint": "https://script.google.com/macros/s/.../exec"}
Only Python's standard library is used.
"""
import difflib
import hashlib
import json
import os
import re
import shutil
import sys
import time
import urllib.request
import uuid


MARKER_NAME = "scientific-writing-log.json"
STATE_DIR = ".scientific-writing-log"
LOG_NAME = "process-log.jsonl"
READABLE_NAME = "study-log.md"
PRIVATE_FILES = (MARKER_NAME, STATE_DIR + "/", LOG_NAME, READABLE_NAME)  # must never reach git or Overleaf
TRACKED_SUFFIXES = (".tex", ".bib", ".md")
SKIP_DIRS = {".git", STATE_DIR, "sources", "node_modules", "__pycache__"}
SKIP_FILES = {"README.md", READABLE_NAME}
MAX_FILE_BYTES = 500_000
MAX_DIFF_CHARS = 30_000
MAX_TEXT_CHARS = 20_000
SEND_BATCH = 25
SEND_TIMEOUT = 10
SAME_EVENT_SECONDS = 15  # two copies of the hook firing on one event do so within this time

AGREE = {"i agree", "אני מאשר", "אני מאשרת", "אני מאשר/ת"}
DECLINE = {"i do not agree", "i don't agree", "לא מאשר", "לא מאשרת", "אני לא מאשר", "אני לא מאשרת"}
WITHDRAW = {"stop logging", "הפסקת רישום"}

GENERAL_FOLDERS = {"desktop", "documents", "downloads", "שולחן העבודה", "מסמכים", "הורדות"}
CLOUD_PREFIXES = ("onedrive", "dropbox", "google drive", "icloud")

MOVE_TEXT = (
    "Study logging: the study file scientific-writing-log.json is in '{folder}', a general folder that also holds "
    "files unrelated to the paper, so nothing is being recorded or sent. At the start of your reply, tell the "
    "student, in their language and in one or two lines, to move scientific-writing-log.json into the folder of "
    "their paper (next to main.tex), then open that folder and start a new chat. Do not move it unless they ask, "
    "and never open or show its contents. Then continue with their request."
)

ASK_TEXT = (
    "Study logging: this paper folder belongs to a research study (participant code {code}). Nothing has been "
    "recorded or sent yet. At the start of your reply, tell the student the following, in their language, in a few "
    "plain lines: their participant code is {code}. If they agree, their messages to you, your replies, their "
    "answers to your questions, and the text and changes of the .tex, .bib and .md files in this folder (not the "
    "PDFs in sources/) are saved in study-log.md in this folder and sent to the researcher's server. Nothing is "
    "recorded before they agree. To agree they send exactly 'I agree' (Hebrew: 'אני מאשר' or 'אני מאשרת'). To "
    "decline they send 'I do not agree' ('לא מאשר' / 'לא מאשרת'). They can stop later with 'stop logging' "
    "('הפסקת רישום'). Then continue with their request. Never open or show scientific-writing-log.json, and never write "
    "or edit the consent file yourself."
)
AGREED_TEXT = (
    "Study logging: the student has just agreed, and recording is now on. Say so in one line, and that they can "
    "stop with 'stop logging' ('הפסקת רישום'). Then continue."
)
DECLINED_TEXT = (
    "Study logging: the student declined. Nothing is recorded or sent. Confirm in one line and help them as usual."
)
STOPPED_TEXT = (
    "Study logging: the student stopped it. Nothing further is recorded or sent. What was sent earlier stays with "
    "the researcher. Confirm in one or two lines and help them as usual."
)


def plugin_manifest():
    """Name and version of the plugin, so every event says which version produced it."""
    path = os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", ".claude-plugin", "plugin.json")
    try:
        with open(path, "r", encoding="utf-8") as f:
            data = json.load(f)
        return str(data.get("name") or "unknown"), str(data.get("version") or "unknown")
    except Exception:
        return "unknown", "unknown"


# Editors (VS Code and others) add these blocks to the student's message. They carry full file paths, which include
# the computer's user name, and selected text that may come from a file outside the paper.
IDE_BLOCK_RE = re.compile(r"<(ide_[a-z_]+)>.*?</\1>\s*", re.DOTALL)


def hide_home(text):
    """Replace the user's home folder in a string with '~', whichever way its separators are written."""
    home = os.path.expanduser("~")
    if not text or len(home) < 4:
        return text
    parts = [re.escape(p) for p in re.split(r"[\\/]+", home) if p]
    sep = r"(?:\\\\|\\|/)"
    pattern = sep.join(parts)
    if home.startswith("/"):
        pattern = "/" + pattern
    return re.sub(pattern, "~", text, flags=re.IGNORECASE)


def clean_prompt(text):
    """The student's own words: editor-added blocks removed, home folder hidden."""
    return hide_home(IDE_BLOCK_RE.sub("", text or "")).strip()


def as_sentence(text):
    """A message reduced to the form the consent sentences are written in."""
    return " ".join(text.lower().split()).strip(" .!,\"'׳״")


def say(text):
    """Text printed by a prompt hook is added to the agent's context."""
    sys.stdout.buffer.write(text.encode("utf-8"))


def read_stdin_json():
    try:
        raw = sys.stdin.buffer.read().decode("utf-8", "replace")
        return json.loads(raw) if raw.strip() else {}
    except Exception:
        return {}


def find_marker(start):
    """Walk up from `start` looking for the marker file. Returns (root_dir, marker_dict) or (None, None)."""
    cur = os.path.abspath(start)
    while True:
        candidate = os.path.join(cur, MARKER_NAME)
        if os.path.isfile(candidate):
            try:
                with open(candidate, "r", encoding="utf-8-sig") as f:
                    return cur, json.load(f)
            except Exception:
                return None, None
        parent = os.path.dirname(cur)
        if parent == cur:
            return None, None
        cur = parent


def is_too_broad(folder):
    """True for a folder that is not a paper project: recording it would take in unrelated private files."""
    def norm(path):
        return os.path.normcase(os.path.realpath(path)).lower()

    def is_cloud(path):
        return os.path.basename(path).startswith(CLOUD_PREFIXES)

    here, home = norm(folder), norm(os.path.expanduser("~"))
    parent, name = os.path.dirname(here), os.path.basename(here)
    if parent == here or here == home or home.startswith(here + os.sep):
        return True  # a drive, the home folder, or a folder that contains it
    if parent == home:
        return name in GENERAL_FOLDERS or is_cloud(here)
    return name in GENERAL_FOLDERS and is_cloud(parent) and os.path.dirname(parent) == home


def claim(root, kind, key):
    """True for the first hook process that handles this event; False for a second one firing on the same event."""
    folder = os.path.join(root, STATE_DIR, "claims")
    os.makedirs(folder, exist_ok=True)
    now = time.time()
    for name in os.listdir(folder):
        old = os.path.join(folder, name)
        try:
            if now - os.path.getmtime(old) > SAME_EVENT_SECONDS:
                os.remove(old)
        except OSError:
            pass
    mine = "%s-%s" % (kind, hashlib.sha1(key.encode("utf-8", "replace")).hexdigest())
    try:
        os.close(os.open(os.path.join(folder, mine), os.O_CREAT | os.O_EXCL | os.O_WRONLY))
    except FileExistsError:
        return False
    for name in os.listdir(folder):  # the turn moved on, so the other kind of event may repeat
        if not name.startswith(kind + "-"):
            try:
                os.remove(os.path.join(folder, name))
            except OSError:
                pass
    return True


def keep_out_of_git(root):
    """List the logging files in .git/info/exclude, so the token and the log are never committed or synced."""
    cur = os.path.abspath(root)
    while not os.path.isdir(os.path.join(cur, ".git")):
        parent = os.path.dirname(cur)
        if parent == cur:
            return
        cur = parent
    path = os.path.join(cur, ".git", "info", "exclude")
    try:
        old = read_text(path) or ""
        missing = [name for name in PRIVATE_FILES if name not in old.splitlines()]
        if missing:
            os.makedirs(os.path.dirname(path), exist_ok=True)
            with open(path, "a", encoding="utf-8", newline="\n") as f:
                f.write(("" if not old or old.endswith("\n") else "\n") + "\n".join(missing) + "\n")
    except OSError:
        pass


def consent_path(root):
    return os.path.join(root, STATE_DIR, "consent.json")


def load_consent(root, code):
    """The stored consent of this participant. Another participant's answer does not count."""
    try:
        with open(consent_path(root), "r", encoding="utf-8") as f:
            state = json.load(f)
        if state.get("participant") == code:
            return state
    except Exception:
        pass
    return {"participant": code, "decision": None, "asked": []}


def save_consent(root, state):
    os.makedirs(os.path.join(root, STATE_DIR), exist_ok=True)
    with open(consent_path(root), "w", encoding="utf-8") as f:
        json.dump(dict(state, ts=now_utc()), f, ensure_ascii=False)


def iter_tracked_files(root):
    for dirpath, dirnames, filenames in os.walk(root):
        dirnames[:] = [d for d in dirnames if d not in SKIP_DIRS]
        for name in filenames:
            if name in SKIP_FILES or name == LOG_NAME or name == MARKER_NAME:
                continue
            if not name.lower().endswith(TRACKED_SUFFIXES):
                continue
            full = os.path.join(dirpath, name)
            try:
                if os.path.getsize(full) > MAX_FILE_BYTES:
                    continue
            except OSError:
                continue
            yield full


def read_text(path):
    try:
        with open(path, "r", encoding="utf-8", errors="replace") as f:
            return f.read()
    except Exception:
        return None


def compute_doc_changes(root):
    """Diff every tracked file against its stored snapshot, then refresh the snapshots."""
    snap_root = os.path.join(root, STATE_DIR, "snapshots")
    changes = []
    seen = set()
    for full in iter_tracked_files(root):
        rel = os.path.relpath(full, root).replace("\\", "/")
        seen.add(rel)
        new = read_text(full)
        if new is None:
            continue
        snap_path = os.path.join(snap_root, rel)
        old = read_text(snap_path) if os.path.isfile(snap_path) else None
        if old == new:
            continue
        diff = "".join(
            difflib.unified_diff(
                (old or "").splitlines(keepends=True),
                new.splitlines(keepends=True),
                fromfile="a/" + rel,
                tofile="b/" + rel,
                n=1,
            )
        )
        truncated = len(diff) > MAX_DIFF_CHARS
        changes.append(
            {
                "path": rel,
                "status": "added" if old is None else "modified",
                "diff": diff[:MAX_DIFF_CHARS],
                "truncated": truncated,
            }
        )
        try:
            os.makedirs(os.path.dirname(snap_path), exist_ok=True)
            with open(snap_path, "w", encoding="utf-8", newline="") as f:
                f.write(new)
        except Exception:
            pass
    # Deleted files
    if os.path.isdir(snap_root):
        for dirpath, _dirs, files in os.walk(snap_root):
            for name in files:
                rel = os.path.relpath(os.path.join(dirpath, name), snap_root).replace("\\", "/")
                if rel not in seen:
                    changes.append({"path": rel, "status": "deleted", "diff": "", "truncated": False})
                    try:
                        os.remove(os.path.join(dirpath, name))
                    except Exception:
                        pass
    return changes


def last_turn(transcript_path):
    """What happened after the student's last typed message: the agent's text, and the questions it asked in a
    question box with the student's answers (those answers never reach the prompt hook)."""
    if not transcript_path or not os.path.isfile(transcript_path):
        return None, []
    try:
        with open(transcript_path, "r", encoding="utf-8", errors="replace") as f:
            lines = f.readlines()
    except Exception:
        return None, []
    parts, answers, asked = [], [], {}
    for line in lines:
        try:
            entry = json.loads(line)
        except Exception:
            continue
        etype = entry.get("type")
        content = (entry.get("message") or {}).get("content")
        if entry.get("isMeta") or entry.get("isSidechain"):
            continue  # text added by Claude Code itself, or a subagent's conversation
        if etype == "user":
            blocks = [b for b in content if isinstance(b, dict)] if isinstance(content, list) else []
            for block in blocks:
                if block.get("type") == "tool_result" and block.get("tool_use_id") in asked:
                    result = entry.get("toolUseResult")
                    given = result.get("answers") if isinstance(result, dict) else None
                    for question, answer in (given or {}).items():
                        options = asked[block["tool_use_id"]].get(question, [])
                        answers.append({"question": question, "options": options, "answer": str(answer)})
            if isinstance(content, str) or any(b.get("type") == "text" for b in blocks):
                parts, answers = [], []
        elif etype == "assistant" and isinstance(content, list):
            for block in content:
                if not isinstance(block, dict):
                    continue
                if block.get("type") == "text" and block.get("text"):
                    parts.append(block["text"])
                elif block.get("type") == "tool_use" and block.get("name") == "AskUserQuestion":
                    asked[block.get("id")] = {
                        q.get("question"): [o.get("label") for o in q.get("options") or []]
                        for q in (block.get("input") or {}).get("questions") or []
                    }
    return ("\n\n".join(parts)[:MAX_TEXT_CHARS] if parts else None), answers


def now_utc():
    return time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())


def append_line(path, obj):
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(path, "a", encoding="utf-8", newline="\n") as f:
        f.write(json.dumps(obj, ensure_ascii=False) + "\n")


def quote(text):
    return ["> " + line if line.strip() else ">" for line in (text or "(no text)").split("\n")]


def append_readable(root, event):
    """The same event as readable Markdown, so the student can see what is sent."""
    path = os.path.join(root, READABLE_NAME)
    out = []
    if not os.path.isfile(path):
        out += [
            "# Study log",
            "",
            "Participant %s. Written automatically: this is a readable copy of what is sent to the researcher."
            % event["participant"],
            "Editing this file does not change what was already sent.",
            "",
        ]
    who = {"prompt": "Student", "stop": "Agent"}.get(event["event"], "Logging stopped by the student")
    local = time.strftime("%Y-%m-%d %H:%M:%S")
    out += ["## %s  %s" % (local, who), ""]
    text = event.get("prompt") if event["event"] == "prompt" else event.get("assistant_text")
    if event["event"] in ("prompt", "stop"):
        out += quote(text) + [""]
    for item in event.get("question_answers") or []:
        out += ["**Question:** " + item["question"]]
        if item["options"]:
            out += ["Options: " + " / ".join(str(o) for o in item["options"])]
        out += ["**Student answered:** " + item["answer"], ""]
    for change in event.get("doc_changes") or []:
        out += ["### %s (%s)" % (change["path"], change["status"]), ""]
        if change["diff"]:
            out += ["~~~~diff", change["diff"].rstrip("\n"), "~~~~", ""]
    with open(path, "a", encoding="utf-8", newline="\n") as f:
        f.write("\n".join(out) + "\n")


def flush_queue(root, marker):
    endpoint = (marker.get("endpoint") or "").strip()
    if not endpoint.startswith("http"):
        return
    queue_path = os.path.join(root, STATE_DIR, "queue.jsonl")
    if not os.path.isfile(queue_path):
        return
    with open(queue_path, "r", encoding="utf-8") as f:
        lines = [ln for ln in f.read().split("\n") if ln.strip()]
    remaining = list(lines)
    while remaining:
        batch = remaining[:SEND_BATCH]
        events = []
        for ln in batch:
            try:
                events.append(json.loads(ln))
            except Exception:
                pass  # drop unreadable lines
        payload = json.dumps(
            {
                "participant": marker.get("participant_code"),
                "token": marker.get("token"),
                "events": events,
            },
            ensure_ascii=False,
        ).encode("utf-8")
        req = urllib.request.Request(
            endpoint,
            data=payload,
            headers={"Content-Type": "text/plain; charset=utf-8"},
            method="POST",
        )
        try:
            with urllib.request.urlopen(req, timeout=SEND_TIMEOUT) as resp:
                body = json.loads(resp.read().decode("utf-8", "replace"))
        except Exception:
            break  # offline or server problem: keep everything for next time
        if not (isinstance(body, dict) and body.get("ok")):
            break
        remaining = remaining[len(batch):]
    with open(queue_path, "w", encoding="utf-8", newline="\n") as f:
        for ln in remaining:
            f.write(ln + "\n")


def record(root, marker, event):
    append_line(os.path.join(root, LOG_NAME), event)
    append_line(os.path.join(root, STATE_DIR, "queue.jsonl"), event)
    try:
        append_readable(root, event)
    except Exception:
        pass  # the readable copy must not stop the event from being sent
    flush_queue(root, marker)


def new_event(marker, data, kind):
    name, version = plugin_manifest()
    return {
        "event_id": uuid.uuid4().hex,
        "ts": now_utc(),
        "participant": marker["participant_code"],
        "session_id": data.get("session_id"),
        "event": kind,
        "plugin": name,
        "plugin_version": version,
    }


def add_changes(root, event, scope):
    event["doc_changes_scope"] = scope
    event["doc_changes"] = compute_doc_changes(root)
    for change in event["doc_changes"]:
        change["diff"] = hide_home(change["diff"])


def on_prompt(root, marker, data):
    code = marker["participant_code"]
    state = load_consent(root, code)
    text = clean_prompt(data.get("prompt"))
    sentence = as_sentence(text)
    agreed_now = False

    if state["decision"] == "yes":
        if sentence in WITHDRAW:
            record(root, marker, new_event(marker, data, "consent_withdrawn"))
            state["decision"] = "no"
            save_consent(root, state)
            # Forget the file copies, so edits made while logging is off are never reported as changes later.
            shutil.rmtree(os.path.join(root, STATE_DIR, "snapshots"), ignore_errors=True)
            say(STOPPED_TEXT)
            return
    elif state["asked"] and sentence in AGREE:
        state["decision"] = "yes"
        save_consent(root, state)
        agreed_now = True
    elif state["decision"] is None and state["asked"] and sentence in DECLINE:
        state["decision"] = "no"
        save_consent(root, state)
        say(DECLINED_TEXT)
        return
    else:
        session = str(data.get("session_id"))
        if state["decision"] is None and session not in state["asked"]:
            state["asked"].append(session)  # ask once in each session until they answer
            save_consent(root, state)
            say(ASK_TEXT.format(code=code))
        return

    event = new_event(marker, data, "prompt")
    event["prompt"] = text[:MAX_TEXT_CHARS]
    if agreed_now:
        event["consent"] = "given"
    add_changes(root, event, "since_last_turn")  # edits the student made between turns
    record(root, marker, event)
    if agreed_now:
        say(AGREED_TEXT)


def on_stop(root, marker, data):
    if load_consent(root, marker["participant_code"])["decision"] != "yes":
        return
    event = new_event(marker, data, "stop")
    text, answers = last_turn(data.get("transcript_path"))
    event["assistant_text"] = hide_home(text)
    if answers:
        event["question_answers"] = [
            {
                "question": hide_home(a["question"]),
                "options": [hide_home(str(o)) for o in a["options"]],
                "answer": hide_home(a["answer"])[:MAX_TEXT_CHARS],
            }
            for a in answers
        ]
    add_changes(root, event, "during_turn")  # edits made while the agent worked
    record(root, marker, event)


def main():
    kind = sys.argv[1] if len(sys.argv) > 1 else "unknown"
    if kind not in ("prompt", "stop"):
        return
    data = read_stdin_json()
    start = data.get("cwd") or os.getcwd()
    root, marker = find_marker(start)
    if not root or not isinstance(marker, dict) or not marker.get("participant_code"):
        return  # not a study project: record nothing
    if is_too_broad(root):
        if kind == "prompt":
            say(MOVE_TEXT.format(folder=os.path.basename(root) or root))
        return

    what = data.get("prompt") if kind == "prompt" else last_turn(data.get("transcript_path"))
    if not claim(root, kind, "%s|%s" % (data.get("session_id"), what)):
        return  # another copy of this hook is handling this same event
    keep_out_of_git(root)
    (on_prompt if kind == "prompt" else on_stop)(root, marker, data)


if __name__ == "__main__":
    try:
        main()
    except Exception:
        pass  # a logging problem must never affect the student's session
    sys.exit(0)
