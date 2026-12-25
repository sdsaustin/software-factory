#!/usr/bin/env python3
"""Local dashboard server for the software factory. Standard library only.

Serves the files in this directory (dashboard.html, board.json, ...) and accepts
one write: POST /api/action, which appends a human decision to actions.jsonl.
GET /api/doctor runs `factoryctl.py doctor` (read-only, fixed arguments, no input from the request).
It never touches board.json; the /factory session is the only writer of state
and picks queued actions up with `/factory apply`.

Run:  python3 factory/server.py [--port 8000]
Binds to 127.0.0.1 only. Open the printed URL (its #t=... part is a per-run token).
"""
import argparse
import hmac
import subprocess
import time
import json
import os
import re
import secrets
import sys
import threading
import uuid
from datetime import datetime, timezone
from http.server import SimpleHTTPRequestHandler, ThreadingHTTPServer

ROOT = os.path.dirname(os.path.abspath(__file__))
ACTIONS = os.path.join(ROOT, "actions.jsonl")
BOARD = os.path.join(ROOT, "board.json")
INBOX = os.path.join(ROOT, "inbox.json")
MAX_BODY = 16 * 1024
JOB_RE = re.compile(r"^\d{3,}-[a-z0-9][a-z0-9-]{0,60}$")
TYPES = {"approve", "rework", "resume", "signoff", "promote"}
INTAKE = os.path.join(ROOT, "intake", "index.json")
KEY_RE = re.compile(r"^[a-z][a-z0-9_]{0,30}-[A-Za-z0-9][A-Za-z0-9._-]{0,60}$")
CTRL_RE = re.compile(r"[\x00-\x08\x0b\x0c\x0e-\x1f\x7f]")
LOCK = threading.Lock()
DOCTOR = {"at": 0.0, "result": None}
DOCTOR_CACHE_SECONDS = 10


def run_doctor():
    """Run the read-only health check at most once per DOCTOR_CACHE_SECONDS; nothing from the request reaches it."""
    tool = os.path.join(ROOT, "factoryctl.py")
    if not os.path.isfile(tool):
        return 404, {"error": "factoryctl.py is missing: run /software-factory:init"}
    with LOCK:
        if DOCTOR["result"] and time.monotonic() - DOCTOR["at"] < DOCTOR_CACHE_SECONDS:
            return 200, dict(DOCTOR["result"], cached=True)
        try:
            r = subprocess.run([sys.executable, "-I", tool, "--dir", ROOT, "doctor"], cwd=os.path.dirname(ROOT),
                               capture_output=True, text=True, timeout=30)
            result = {"ok": r.returncode == 0, "output": (r.stdout + r.stderr)[-20000:]}
        except (OSError, subprocess.TimeoutExpired) as e:
            result = {"ok": False, "output": f"health check could not run: {e.__class__.__name__}"}
        DOCTOR.update(at=time.monotonic(), result=result)
        return 200, dict(result, cached=False)


def load_board():
    try:
        with open(BOARD, encoding="utf-8") as f:
            return json.load(f)
    except (OSError, ValueError):
        return {}


def has_signoff_entry(job):
    """True if inbox.json holds an open early sign-off entry for this job."""
    try:
        with open(INBOX, encoding="utf-8") as f:
            entries = json.load(f).get("entries", [])
    except (OSError, ValueError, AttributeError):
        return False
    return any(isinstance(e, dict) and e.get("job") == job and e.get("reason") == "SIGN-OFF" for e in entries)


def waiting_item(key):
    """True if the intake index lists this key as not yet promoted or dismissed."""
    try:
        with open(INTAKE, encoding="utf-8") as f:
            items = json.load(f).get("items", [])
    except (OSError, ValueError, AttributeError):
        return False
    return any(isinstance(i, dict) and i.get("key") == key and i.get("status") == "new" for i in items)


def validate(d, board):
    """Return an error string, or None if the action is acceptable."""
    if not isinstance(d, dict):
        return "body must be an object"
    t = d.get("type")
    if t not in TYPES:
        return "unknown action type"
    job = d.get("job")
    if t == "promote":
        key = d.get("key")
        if job is not None or not isinstance(key, str) or not KEY_RE.match(key) or not waiting_item(key):
            return "no such intake item waiting for promotion"
    elif t == "resume":
        if job is not None:
            return "resume takes no job"
        if (board.get("run") or {}).get("status") != "stopped":
            return "there is no stopped run to resume"
    else:
        if not isinstance(job, str) or not JOB_RE.match(job):
            return "bad job id"
        j = next((x for x in board.get("jobs", []) if x.get("id") == job), None)
        if t == "signoff":
            # An early sign-off is given while the job is still running, so it is not needs-human yet.
            if j is None or j.get("stage") == "done" or not has_signoff_entry(job):
                return "this job has no open sign-off question"
        elif j is None or j.get("stage") != "needs-human":
            return "job is not waiting for a human"
        if t == "approve" and not os.path.isfile(os.path.join(ROOT, "jobs", job, "build.md")):
            return "nothing to merge yet: this job was never built; answer it with rework"
    answers = d.get("answers", {})
    if not isinstance(answers, dict) or len(answers) > 10:
        return "bad answers"
    for k, v in answers.items():
        if not (isinstance(k, str) and re.fullmatch(r"\d{1,2}", k)
                and isinstance(v, str) and re.fullmatch(r"[a-z0-9]{1,8}", v)):
            return "bad answers"
    note = d.get("note", "")
    if not isinstance(note, str) or len(note) > 4000:
        return "bad note"
    if t == "rework" and not (note.strip() or answers):
        return "rework needs a note or an answer"
    return None


def make_handler(port, token):
    allowed_hosts = {f"127.0.0.1:{port}", f"localhost:{port}", f"[::1]:{port}"}

    class Handler(SimpleHTTPRequestHandler):
        def __init__(self, *a, **kw):
            super().__init__(*a, directory=ROOT, **kw)

        def end_headers(self):
            self.send_header("Cache-Control", "no-store")
            self.send_header("X-Content-Type-Options", "nosniff")
            super().end_headers()

        def log_message(self, fmt, *args):
            if self.command == "POST":
                sys.stderr.write("%s - %s\n" % (self.address_string(), fmt % args))

        def _host_ok(self):
            return self.headers.get("Host", "") in allowed_hosts

        def _json(self, code, obj):
            body = json.dumps(obj).encode()
            self.send_response(code)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def do_GET(self):
            if not self._host_ok():
                return self._json(403, {"error": "bad host"})
            if self.path.split("?")[0] == "/api/ping":
                return self._json(200, {"ok": True})
            if self.path.split("?")[0] == "/api/doctor":
                return self._json(*run_doctor())
            return super().do_GET()

        def do_HEAD(self):
            if not self._host_ok():
                return self._json(403, {"error": "bad host"})
            return super().do_HEAD()

        def do_POST(self):
            if self.path != "/api/action":
                return self._json(404, {"error": "not found"})
            if not self._host_ok():
                return self._json(403, {"error": "bad host"})
            origin = self.headers.get("Origin")
            if origin is not None and origin != f"http://{self.headers.get('Host')}":
                return self._json(403, {"error": "bad origin"})
            if not hmac.compare_digest(self.headers.get("X-Factory-Token", ""), token):
                return self._json(403, {"error": "bad token"})
            if not self.headers.get("Content-Type", "").startswith("application/json"):
                return self._json(415, {"error": "send application/json"})
            try:
                n = int(self.headers.get("Content-Length", "0"))
            except ValueError:
                return self._json(400, {"error": "bad length"})
            if n <= 0 or n > MAX_BODY:
                return self._json(413, {"error": "body too large"})
            try:
                d = json.loads(self.rfile.read(n))
            except ValueError:
                return self._json(400, {"error": "bad json"})
            err = validate(d, load_board())
            if err:
                return self._json(409, {"error": err})
            rec = {
                "id": uuid.uuid4().hex,
                "at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
                "type": d["type"],
                "job": d.get("job"),
                "answers": d.get("answers", {}),
                "note": CTRL_RE.sub("", d.get("note", "")).strip(),
            }
            if rec["type"] == "promote":
                rec["key"] = d["key"]
            with LOCK:
                with open(ACTIONS, "a", encoding="utf-8") as f:
                    f.write(json.dumps(rec) + "\n")
                    f.flush()
                    os.fsync(f.fileno())
            return self._json(201, {"id": rec["id"]})

    return Handler


def main():
    ap = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    ap.add_argument("--port", type=int, default=8000)
    args = ap.parse_args()
    token = secrets.token_urlsafe(24)
    for port in range(args.port, args.port + 21):
        try:
            srv = ThreadingHTTPServer(("127.0.0.1", port), make_handler(port, token))
            break
        except OSError:
            continue
    else:
        sys.exit(f"No free port in {args.port}-{args.port + 20}.")
    out = lambda s: print(s, flush=True)  # flush: the URL must show even when piped
    out("Software Factory dashboard")
    out(f"  http://127.0.0.1:{port}/dashboard.html#t={token}")
    out("Open that exact URL: the #t=... part lets the page queue actions.")
    out("Queued actions are applied by running /factory apply in your Claude session. Ctrl+C stops.")
    try:
        srv.serve_forever()
    except KeyboardInterrupt:
        pass


if __name__ == "__main__":
    main()
