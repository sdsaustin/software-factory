"""Drive real `claude -p` sessions against a fixture project, with this repo loaded as the plugin.

Claude runs on the developer's normal login: HOME and CLAUDE_CONFIG_DIR are never changed for it.
Isolation comes from the temp fixture repo, the fixture's git config, and the agents' own throwaway
HOME for project commands. Every installed plugin is disabled for the session (via --settings, which
writes nothing), so only this checkout's software-factory loads. Each session's transcript folder under
~/.claude/projects/ is copied to tests/out/ and then deleted.
"""
import json
import os
import re
import shutil
import signal
import subprocess
import time
from pathlib import Path

from .fixture import REPO, Skip

OUT = REPO / "tests" / "out"
CLAUDE_DIR = Path.home() / ".claude"


def _installed_plugins():
    try:
        data = json.loads((CLAUDE_DIR / "plugins" / "installed_plugins.json").read_text())
    except (OSError, ValueError):
        return []
    plugins = data.get("plugins", data) if isinstance(data, dict) else {}
    return [k for k in plugins if isinstance(k, str) and "@" in k]


class Live:
    def __init__(self, fx, repo):
        self.claude_bin = shutil.which("claude")
        if not self.claude_bin:
            raise Skip("claude is not on PATH")
        self.fx, self.repo, self.calls = fx, repo, 0
        slug = re.sub(r"[^a-z0-9]+", "-", fx.name.split("::")[-1].lower()).strip("-")
        self.out = OUT / f"{time.strftime('%Y%m%d-%H%M%S')}-{slug}"
        # Claude names a project's transcript folder after its path with every non-alphanumeric made "-".
        self.token = re.sub(r"[^A-Za-z0-9]", "-", fx.root.name)
        self.env = dict(os.environ, **fx.git_env)  # the real HOME: claude needs the normal login

    def __enter__(self):
        self.out.mkdir(parents=True, exist_ok=True)
        return self

    def __exit__(self, *exc):
        moved = self.collect_transcripts()
        print(f"  live output: {self.out} ({len(moved)} transcript folder(s))")
        report = usage_by_role(self.out / "transcripts")
        (self.out / "usage.json").write_text(json.dumps(report, indent=2))
        print(format_usage(report))
        for line in job_outcomes(self.repo):
            print("    " + line)
        return False

    def _command(self, prompt):
        settings = {"enabledPlugins": {k: False for k in _installed_plugins()}}
        # --add-dir lets init read the plugin's templates from this checkout.
        cmd = [self.claude_bin, "-p", prompt, "--plugin-dir", str(REPO), "--add-dir", str(REPO),
               "--output-format", "json",
               "--permission-mode", self.fx.options.get("permission_mode", "auto"),
               "--settings", json.dumps(settings),
               "--allowedTools", "Bash(git merge --no-ff factory/*)", "Bash(python3 factory/factoryctl.py deliver *)"]
        return cmd

    def claude_until(self, prompt, predicate, timeout=1800):
        """Start a session and kill it once predicate() is true, as a crash or closed terminal would.
        Only the process group started here is killed."""
        self.calls += 1
        (self.out / f"call-{self.calls}.prompt.txt").write_text(prompt)
        with open(self.out / f"call-{self.calls}.killed.txt", "w") as log:
            p = subprocess.Popen(self._command(prompt), cwd=self.repo, env=self.env, stdout=log, stderr=log,
                                 start_new_session=True)
            try:
                end = time.time() + timeout
                while not predicate():
                    assert p.poll() is None, f"claude ended before it could be interrupted (exit {p.returncode})"
                    assert time.time() < end, "the moment to interrupt never came"
                    time.sleep(2)
            finally:
                if p.poll() is None:
                    os.killpg(p.pid, signal.SIGKILL)
                    p.wait()

    def claude(self, prompt, cont=False, timeout=1800):
        cmd = self._command(prompt)
        if cont:
            cmd.append("--continue")
        self.calls += 1
        (self.out / f"call-{self.calls}.prompt.txt").write_text(prompt)
        try:
            r = subprocess.run(cmd, cwd=self.repo, env=self.env, capture_output=True, text=True, timeout=timeout)
        except subprocess.TimeoutExpired:
            raise AssertionError(f"claude call {self.calls} timed out after {timeout}s")
        (self.out / f"call-{self.calls}.json").write_text(r.stdout or "")
        if r.stderr:
            (self.out / f"call-{self.calls}.stderr.txt").write_text(r.stderr)
        try:
            res = json.loads(r.stdout)
        except ValueError:
            res = {"is_error": True, "result": r.stdout}
        if r.returncode != 0 or res.get("is_error"):
            raise AssertionError(f"claude call {self.calls} failed (exit {r.returncode}): "
                                 f"{str(res.get('result') or r.stderr)[:800]}")
        return res.get("result") or ""

    def collect_transcripts(self):
        """Move this fixture's transcript folders out of ~/.claude/projects (matched by the unique temp-dir name)."""
        projects = CLAUDE_DIR / "projects"
        moved = []
        if not projects.is_dir():
            return moved
        for d in projects.iterdir():
            if d.is_dir() and self.token in d.name:
                dest = self.out / "transcripts" / d.name
                shutil.copytree(d, dest, dirs_exist_ok=True)
                shutil.rmtree(d)
                moved.append(dest)
        return moved

    def tool_events(self):
        """Every tool call in the copied transcripts (main session and subagents), oldest first."""
        events = []
        for path in sorted((self.out / "transcripts").rglob("*.jsonl")):
            for line in path.read_text(errors="replace").splitlines():
                try:
                    obj = json.loads(line)
                except ValueError:
                    continue
                msg = obj.get("message") if isinstance(obj, dict) else None
                if obj.get("type") != "assistant" or not isinstance(msg, dict):
                    continue
                for c in msg.get("content") or []:
                    if isinstance(c, dict) and c.get("type") == "tool_use":
                        events.append({"ts": obj.get("timestamp") or "", "tool": c.get("name"),
                                       "input": c.get("input") or {}, "file": path.name})
        return sorted(events, key=lambda e: e["ts"])


# List prices in USD per million tokens: (input, output, cache read). Cache writes cost 1.25x input.
# For comparing one run with another; it is not a bill.
PRICES = {"fable": (8, 40, 0.20), "opus": (4, 20, 0.20), "sonnet": (2, 10, 0.10), "haiku": (0.10, 0.50, 0.01)}
TOKEN_KEYS = ("input_tokens", "cache_creation_input_tokens", "cache_read_input_tokens", "output_tokens")


def usage_by_role(transcripts):
    """One row per (role, model): requests, tokens and estimated cost. "main" is the outer session.

    Reads the transcript files and the .meta.json beside each subagent's one (fields as seen on
    Claude Code 2.1.358, not a documented interface). A message is written on several lines, so
    requests are counted once per message id.
    """
    messages = {}
    for path in sorted(Path(transcripts).rglob("*.jsonl")):
        role = "main"
        if path.name.startswith("agent-"):
            try:
                role = json.loads(path.with_suffix(".meta.json").read_text()).get("agentType") or "agent"
            except (OSError, ValueError):
                role = "agent"
        for line in path.read_text(errors="replace").splitlines():
            try:
                msg = json.loads(line).get("message")
                name, usage = role.split(":")[-1], msg["usage"]
                messages[msg["id"]] = (name, msg.get("model") or "unknown", usage)
                # An advisor call is billed on its own model and appears only here, not in the totals above it.
                for n, extra in enumerate(usage.get("iterations") or []):
                    if extra.get("type") == "advisor_message":
                        messages[f"{msg['id']}/{n}"] = (f"advisor ({name})", extra.get("model") or "unknown", extra)
            except (ValueError, AttributeError, KeyError, TypeError):
                continue
    rows = {}
    for role, model, usage in messages.values():
        row = rows.setdefault((role, model), dict({"role": role, "model": model, "requests": 0},
                                                  **{k: 0 for k in TOKEN_KEYS}))
        row["requests"] += 1
        for key in TOKEN_KEYS:
            row[key] += usage.get(key) or 0
    for row in rows.values():
        price = next((p for name, p in PRICES.items() if name in row["model"]), None)
        fresh, written, read, out = (row[k] for k in TOKEN_KEYS)
        row["usd"] = None if price is None else round(
            (fresh * price[0] + written * price[0] * 1.25 + read * price[2] + out * price[1]) / 1e6, 4)
    return sorted(rows.values(), key=lambda r: -(r["usd"] or 0))


def format_usage(report):
    total = sum(r["usd"] or 0 for r in report)
    lines = [f"  usage by role (estimated ${total:.2f} at list prices):"]
    for r in report:
        cost = "  n/a" if r["usd"] is None else f"${r['usd']:.2f}"
        share = 100 * (r["usd"] or 0) / total if total else 0
        lines.append(f"    {cost} {share:3.0f}%  {r['role']:<22} {r['model']:<28} "
                     f"{r['requests']:>3} requests, {r['output_tokens']} output tokens")
    return "\n".join(lines)


def job_outcomes(repo):
    """One line per job: what the cost bought (stage, decision, review rounds, verify fixes)."""
    try:
        jobs = json.loads((repo / "factory" / "board.json").read_text())["jobs"]
        events = [json.loads(line) for line in (repo / "factory" / "events.jsonl").read_text().splitlines() if line]
    except (OSError, ValueError, KeyError):
        return []
    out = []
    for j in jobs:
        fixes = sum(e.get("job") == j["id"] and e.get("kind") == "verify" and e.get("result") == "FAIL" for e in events)
        out.append(f"outcome {j['id']}: {j.get('stage')}, decision {j.get('decision')}, "
                   f"{j.get('round')} review round(s), {fixes} failed verification(s)")
    return out


def role_of(event):
    """'builder', 'reviewer-code', 'triager', ... for an agent spawn or a SendMessage to a named agent; else None."""
    inp = event["input"]
    if event["tool"] in ("Agent", "Task"):
        name = str(inp.get("subagent_type") or "")
    elif event["tool"] == "SendMessage":
        name = str(inp.get("to") or inp.get("recipient") or "")
    else:
        return None
    name = name.split(":")[-1]
    for role in ("builder", "reviewer-security", "reviewer-code", "reviewer-ui", "reviewer-ux", "triager",
                 "approver", "spec-writer"):
        if name == role or name.startswith(role + "-"):
            return role
    return None
