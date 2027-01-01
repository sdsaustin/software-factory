#!/usr/bin/env python3
"""Keep the factory going with nobody at the keyboard: run it, let the deputy decide what waits, run it again.

  python3 factory/autopilot.py [--plugin-dir DIR]

Needs autopilot.enabled, a focus and docs/mandate.md in factory/config.json's project. Every limit is enforced
here and in factoryctl, not in a prompt: which decisions the deputy may take, two attempts per job or plan
pass, the mandate's total budget, and a stop when a whole cycle changes nothing. Exit code 0: nothing is left
to do without you; 1: stopped early; 2: not started.
"""
import argparse
import hashlib
import json
import os
import signal
import subprocess
import sys
import time
import uuid
from pathlib import Path

sys.dont_write_bytecode = True
sys.path.insert(0, str(Path(__file__).resolve().parent))
import factoryctl as ctl  # noqa: E402
import unattended as un  # noqa: E402

MAX_ATTEMPTS = 2           # deputy calls per job, and per plan pass
DEPUTY_MAX_USD = 2.0       # one deputy call
DEPUTY_TIMEOUT = 900
MIN_RUN_USD = 1.0          # do not start anything with less than this left
BUSY_WAITS = 4             # times to wait out a run that looks alive
BUSY_SECONDS = int(os.environ.get("FACTORY_AUTOPILOT_BUSY_SECONDS", "300"))
MAX_CYCLES = 100
GATES = ("awaiting-approval", "awaiting-questions")


class Stop(Exception):
    def __init__(self, why, code=1):
        super().__init__(why)
        self.code = code


# ---------------------------------------------------------------- what is on disk

def ledger_path(fac):
    return un.git_path(fac, "factory-autopilot-ledger.json")  # outside the work tree: no agent writes it


def load_ledger(fac):
    try:
        data = json.loads(ledger_path(fac).read_text(encoding="utf-8"))
    except FileNotFoundError:
        data = {}
    except ValueError:
        raise Stop(f"the spending ledger {ledger_path(fac)} is damaged; fix it before autopilot spends more", 2)
    return dict({"spent": 0.0, "attempts": {}, "left": {}}, **data)


def save_ledger(fac, ledger):
    ctl.write_atomic(ledger_path(fac), json.dumps(ledger, indent=2) + "\n")


def frozen(fac):
    """What autopilot is judged by. A session it drives can write these files, so a change stops it."""
    cfg = fac.load_config()
    mandate = fac.root / ctl.MANDATE
    return (ctl.config_value(cfg, "focus"), ctl.config_value(cfg, "autopilot.enabled"),
            hashlib.sha256(mandate.read_bytes()).hexdigest() if mandate.is_file() else None)


def fingerprint(fac):
    """Progress is a job or the plan moving; an action merely being applied is not."""
    board = fac.load_board()
    jobs = [(j["id"], j["stage"], j["round"], j["execution"]["attempt"], j.get("decision")) for j in board["jobs"]]
    ticked = sum(1 for i in ctl.backlog_items(fac) if i["checked"]) if fac.backlog_path.exists() else 0
    plan = board.get("plan") or {}
    records, done = ctl.queued_actions(fac)
    answered = sum(1 for r in records if r.get("type") == "plan" and r.get("id") in done)  # a re-run pass looks alike
    return json.dumps([jobs, ticked, plan.get("pass"), plan.get("status"), answered])


def pending_ids(fac):
    records, done = ctl.queued_actions(fac)
    return [r for r in records if r.get("id") not in done]


# ---------------------------------------------------------------- the deputy

def find_plugin(given):
    if given:
        return Path(given).resolve()
    listed = Path.home() / ".claude" / "plugins" / "installed_plugins.json"
    try:
        plugins = json.loads(listed.read_text(encoding="utf-8")).get("plugins", {})
        for name, entries in plugins.items():
            if name.startswith("software-factory@"):
                return Path((entries[0] if isinstance(entries, list) else entries)["installPath"])
    except (OSError, ValueError, AttributeError, KeyError, IndexError, TypeError):
        pass
    raise Stop("cannot find the software-factory plugin: pass --plugin-dir", 2)


def deputy_agent(plugin):
    """(model, effort, system prompt) from agents/deputy.md."""
    try:
        text = (plugin / "agents" / "deputy.md").read_text(encoding="utf-8")
        _, head, body = text.split("---\n", 2)
        front = dict(line.split(": ", 1) for line in head.splitlines() if ": " in line)
        return front["model"], front["effort"], body.strip()
    except (OSError, ValueError, KeyError):
        raise Stop(f"cannot read {plugin}/agents/deputy.md", 2)


def schema(choices, questions=()):
    props = {"choice": {"type": "string", "enum": list(choices) + ["escalate"]},
             "reason": {"type": "string"}, "note": {"type": "string"},
             "confidence": {"type": "string", "enum": ["low", "medium", "high"]},
             "reversibility": {"type": "string", "enum": ["reversible", "hard", "irreversible"]},
             "mandate_line": {"type": "string"}, "must_reach_human": {"type": "boolean"}}
    required = sorted(props)
    if questions:
        props["answers"] = {"type": "object", "additionalProperties": False,
                            "properties": {str(q["id"]): {"type": "string", "enum": [o["key"] for o in q["options"]]}
                                           for q in questions}}
    return {"type": "object", "properties": props, "required": required, "additionalProperties": False}


def ask_deputy(fac, agent, prompt, shape, env, ledger):
    """One read-only `claude -p` call; the answer object, or None. Its cost goes on the ledger either way."""
    model, effort, system = agent
    left = fac_budget(fac) - ledger["spent"]
    cap = round(min(DEPUTY_MAX_USD, left), 2)
    argv = ["claude", "-p", prompt, "--system-prompt", system, "--model", model, "--effort", effort,
            "--json-schema", json.dumps(shape), "--tools", "Read,Grep,Glob", "--strict-mcp-config",
            "--no-session-persistence", "--permission-mode", "auto", "--permission-prompts", "none",
            "--max-budget-usd", str(cap), "--output-format", "json"]
    settings = {k: ctl.config_value(fac.load_config(), f"unattended.{k}") for k in ctl.DEFAULT_CONFIG["unattended"]}
    environment = un.claude_env(settings, env)
    ledger["spent"] += cap  # charged in full until the call says what it cost
    save_ledger(fac, ledger)
    code, out, _, timed_out = un.run_claude(fac, argv, environment, DEPUTY_TIMEOUT)
    result = un.parse_result(out)
    cost = result.get("total_cost_usd")
    if isinstance(cost, (int, float)) and not timed_out:
        ledger["spent"] += cost - cap
        save_ledger(fac, ledger)
    if timed_out or code != 0 or result.get("is_error"):
        return None
    answer = result.get("structured_output")
    return answer if isinstance(answer, dict) else None


def fac_budget(fac):
    return ctl.read_mandate(fac)["budget"]


def well_formed(answer, shape):
    if not isinstance(answer, dict):
        return False
    for key in shape["required"]:
        rule, value = shape["properties"][key], answer.get(key)
        if rule["type"] == "string" and not isinstance(value, str):
            return False
        if rule["type"] == "boolean" and not isinstance(value, bool):
            return False
        if "enum" in rule and value not in rule["enum"]:
            return False
    return True


def supported(line, mandate_text):
    line = line.strip().lstrip("-").strip()
    return len(line) >= 8 and any(line in ln for ln in mandate_text.splitlines() if not ln.startswith("#"))


def careful(focus, action, answer, mandate_text, need_line=False):
    """The deputy's own doubts can only take a choice away. None when `action` stands."""
    if answer["choice"] == "escalate" or answer["must_reach_human"]:
        return "the deputy left it for you"
    if answer["reversibility"] == "irreversible" or (focus == "hardened-mvp" and answer["reversibility"] != "reversible"):
        return f"the deputy calls it {answer['reversibility']}"
    if action == "approve" and answer["confidence"] == "low":
        return "the deputy is not confident enough to merge it"
    if (need_line or action != "rework") and not supported(answer["mandate_line"], mandate_text):
        return "no line of the mandate supports it"
    return None


def one_line(text, limit=1500):
    return " ".join(ctl.clean(str(text), limit).split())


def record(fac, job, what, detail):
    with fac.locked():
        fac.append_event({"kind": "deputy", "job": job, "result": what, "reason": ctl.clean(detail, 300)},
                         fac.load_config())


def queue(fac, rec):
    rec = dict({"id": uuid.uuid4().hex, "at": ctl.now(), "by": "deputy", "answers": {}}, **rec)
    with open(fac.dir / "actions.jsonl", "a", encoding="utf-8") as f:
        f.write(json.dumps(rec) + "\n")


def leave(ledger, fac, mark, why):
    """Remember that this is yours, so the deputy is not paid to look at the same thing again."""
    ledger["left"][mark] = why
    save_ledger(fac, ledger)
    return why


def advise(fac, key, text):
    """Production focus: write what the deputy would do, and do nothing."""
    path = fac.dir / "autopilot-advice.md"
    head = "" if path.exists() else "# Deputy recommendations\nNothing below was applied. You decide.\n"
    with open(path, "a", encoding="utf-8") as f:
        f.write(f"{head}\n## {key} ({ctl.now()})\n{text}\n")


def consult(fac, agent, env, ledger, key, prompt, shape, judge):
    """Up to MAX_ATTEMPTS calls, counted across restarts. (accepted record, None) or (None, why it is yours)."""
    why = "two attempts are used up"
    while ledger["attempts"].get(key, 0) < MAX_ATTEMPTS:
        if fac_budget(fac) - ledger["spent"] < MIN_RUN_USD:
            raise Stop("the mandate's budget is spent")
        ledger["attempts"][key] = ledger["attempts"].get(key, 0) + 1
        save_ledger(fac, ledger)
        answer = ask_deputy(fac, agent, prompt, shape, env, ledger)
        if not well_formed(answer, shape):
            why = "the deputy's answer was unreadable"
            record(fac, None, "malformed", key)
            continue
        return judge(answer)
    return None, why


def decide_job(fac, agent, env, ledger, focus, job, entry):
    """Queue the deputy's action for one parked job. None when queued, else why it waits for you."""
    board = fac.load_board()
    reason = job.get("parked_reason") or ""
    built = (fac.dir / "jobs" / job["id"] / "build.md").is_file() and bool(fac.rev(job["branch"]))
    blockers = ctl.deputy_blockers(fac, board, job)
    questions = [q for q in entry.get("questions") or [] if q.get("options")]
    # Production asks for advice under the rules of the next focus down, and queues none of it.
    rules = "hardened-mvp" if focus == "production" else focus
    allowed = [a for a in ("approve", "rework") if ctl.deputy_refusal(rules, reason, a, blockers) is None]
    if not built:
        allowed = [a for a in allowed if a == "rework"]
    if not allowed:
        return ctl.deputy_refusal(rules, reason, "approve", blockers) or "there is nothing the deputy may do"
    key, mark = job["id"], f"{job['id']}|{reason}"
    if mark in ledger["left"]:
        return ledger["left"][mark]
    choices = ["answer"] if questions else allowed
    shape = schema(choices, questions)
    mandate_text = ctl.read_mandate(fac)["text"]
    prompt = (f"Focus: {focus}. Decide parked job {job['id']} ({job['title']}). Its folder: factory/jobs/{job['id']}/.\n"
              f"Why it waits: {reason}\nInbox entry:\n{json.dumps(entry)}\n"
              + ("Answer every question with one of its option keys." if questions else
                 f"You may choose: {', '.join(choices)}."))

    def judge(answer):
        action, answers = answer["choice"], {}
        if action == "answer":
            answers = answer.get("answers")
            if not isinstance(answers, dict):
                return None, "the deputy did not answer every question"
            picked = []
            for q in questions:
                option = next((o for o in q["options"] if o["key"] == answers.get(str(q["id"]))), None)
                if not option:
                    return None, "the deputy did not answer every question"
                picked.append(option.get("then"))
            action = "rework" if "rework" in picked or not built else "approve"
        why = None if action == "escalate" else ctl.deputy_refusal(rules, reason, action, blockers)
        why = why or careful(rules, action, answer, mandate_text, need_line=answer["choice"] == "answer")
        if why:
            return None, why
        note = one_line(f"{answer['note']} (deputy: {answer['reason']}; mandate: {answer['mandate_line'] or 'none'})")
        return {"type": action, "job": job["id"], "answers": answers, "note": note}, None

    rec, why = consult(fac, agent, env, ledger, key, prompt, shape, judge)
    if focus == "production":
        advise(fac, key, f"{rec['type']}: {rec['note']}" if rec else f"leave it: {why}")
        return leave(ledger, fac, mark, "in production focus you decide; see factory/autopilot-advice.md")
    if not rec:
        record(fac, job["id"], "escalated", why)
        return leave(ledger, fac, mark, why)
    queue(fac, rec)
    record(fac, job["id"], f"queued {rec['type']}", rec["note"])
    return None


def decide_gate(fac, agent, env, ledger, focus, plan):
    """The same for a plan pass that waits for approval or answers."""
    key = f"plan-{plan.get('feature') or 'product'}-{plan.get('pass')}-{plan.get('status')}"
    if key in ledger["left"]:
        return ledger["left"][key]
    asking = plan.get("status") == "awaiting-questions"
    choices = ["answer"] if asking else ["approve", "rework"]
    shape = schema(choices)
    mandate_text = ctl.read_mandate(fac)["text"]
    prompt = (f"Focus: {focus}. The plan waits at pass {plan.get('pass')} ({plan.get('status')}). "
              f"Read factory/plan-gate.md and the documents it names. You may choose: {', '.join(choices)}.")

    def judge(answer):
        choice = answer["choice"]
        why = careful("hardened-mvp" if focus == "production" else focus, choice, answer, mandate_text) \
            if choice != "answer" else careful(focus, "rework", answer, mandate_text, need_line=True)
        if why:
            return None, why
        note = f"{answer['note']}\n(deputy: {one_line(answer['reason'])}; mandate: {answer['mandate_line'] or 'none'})"
        return {"type": "plan", "job": None, "pass": plan.get("pass"), "choice": choice, "note": note[:4000]}, None

    rec, why = consult(fac, agent, env, ledger, key, prompt, shape, judge)
    if focus == "production":
        advise(fac, key, f"{rec['choice']}: {rec['note']}" if rec else f"leave it: {why}")
        return leave(ledger, fac, key, "in production focus you approve the plan; see factory/autopilot-advice.md")
    if not rec:
        record(fac, None, "escalated", f"{key}: {why}")
        return leave(ledger, fac, key, why)
    queue(fac, rec)
    record(fac, None, f"queued plan {rec['choice']}", f"pass {rec['pass']}")
    return None


def decide(fac, agent, env, ledger, focus):
    """Everything that waits. {what: why it is yours}."""
    board = fac.load_board()
    try:
        entries = json.loads((fac.dir / "inbox.json").read_text(encoding="utf-8")).get("entries", [])
    except (OSError, ValueError, AttributeError):
        entries = []
    waiting, mine = {r.get("job") for r in pending_ids(fac)}, {}
    plan = board.get("plan") or {}
    if plan.get("status") in GATES and not any(r.get("type") == "plan" for r in pending_ids(fac)):
        why = decide_gate(fac, agent, env, ledger, focus, plan)
        if why:
            mine["plan"] = why
    for job in board["jobs"]:
        if job["stage"] != "needs-human" or job["id"] in waiting:
            continue
        entry = next((e for e in entries if isinstance(e, dict) and e.get("job") == job["id"]
                      and e.get("reason") != "SIGN-OFF"), {})
        why = decide_job(fac, agent, env, ledger, focus, job, entry)
        if why:
            mine[job["id"]] = why
    return mine


# ---------------------------------------------------------------- the loop

def run_once(fac, plugin_dir, env, cap):
    argv = [sys.executable, str(fac.dir / "unattended.py"), "--dir", str(fac.dir), "run", "--max-usd", str(cap)]
    if plugin_dir:
        argv += ["--plugin-dir", plugin_dir]
    proc = subprocess.Popen(argv, cwd=fac.root, env=env, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, text=True)
    try:
        out, _ = proc.communicate()
    except BaseException:
        proc.terminate()  # the wrapper stops claude, saves and reports
        proc.communicate()
        raise
    return proc.returncode, un.parse_result(out)


def loop(fac, args, env, ledger, state):
    plugin = find_plugin(args.plugin_dir)
    agent, start, busy = deputy_agent(plugin), frozen(fac), 0
    focus = start[0]
    for _ in range(MAX_CYCLES):
        if frozen(fac) != start:
            raise Stop("the mandate, the focus or autopilot.enabled changed while it ran")
        before = fingerprint(fac)
        state["mine"] = decide(fac, agent, env, ledger, focus)
        board = fac.load_board()
        if un.nothing_to_do(fac, board):
            return
        left = fac_budget(fac) - ledger["spent"]
        if left < MIN_RUN_USD:
            raise Stop("the mandate's budget is spent")
        cap = round(min(ctl.config_value(fac.load_config(), "unattended.max_usd"), left), 2)
        ledger["spent"] += cap  # charged in full until the run says what it cost
        save_ledger(fac, ledger)
        code, summary = run_once(fac, args.plugin_dir, env, cap)
        cost = summary.get("cost_usd")
        if code == 2 or summary.get("status") == "nothing to do":
            ledger["spent"] -= cap
        elif isinstance(cost, (int, float)):
            ledger["spent"] += cost - cap
        save_ledger(fac, ledger)
        state["runs"] += 1
        if code == 2:
            if "active in the last 15 minutes" in str(summary.get("reason")) and busy < BUSY_WAITS:
                busy += 1
                time.sleep(BUSY_SECONDS)
                continue
            raise Stop(f"a run could not start: {summary.get('reason')}")
        busy = 0
        if code != 0:
            raise Stop(f"a run failed: {summary.get('reason')}")
        if fingerprint(fac) == before:
            raise Stop("a whole cycle changed nothing")
    raise Stop(f"{MAX_CYCLES} cycles without finishing")


def main(argv=None):
    ap = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    ap.add_argument("--dir", default=str(Path(__file__).resolve().parent), help="the factory/ folder (default: mine)")
    ap.add_argument("--plugin-dir", help="load the plugin from this folder instead of the installed one")
    args = ap.parse_args(argv)
    fac = ctl.Factory(args.dir)
    env = dict(os.environ)
    for sig in un.STOP_SIGNALS:
        if signal.getsignal(sig) != signal.SIG_IGN:
            signal.signal(sig, un.interrupted)
    state, ledger, command = {"mine": {}, "runs": 0}, None, None
    try:
        cfg = fac.load_config()
        if not ctl.config_value(cfg, "autopilot.enabled"):
            raise Stop("autopilot.enabled is off in factory/config.json", 2)
        problems = ctl.autopilot_problems(fac, cfg)
        if problems:
            raise Stop("; ".join(f"{what} ({fix})" for what, fix in problems), 2)
        command = ctl.config_value(cfg, "unattended.notify_command")
        lock = open(un.git_path(fac, "factory-autopilot.lock"), "a")  # noqa: F841  held while this process lives
        if un.fcntl:
            try:
                un.fcntl.flock(lock, un.fcntl.LOCK_EX | un.fcntl.LOCK_NB)
            except OSError:
                raise Stop("another autopilot holds the lock", 2)
        ledger = load_ledger(fac)
        loop(fac, args, env, ledger, state)
        code, why = 0, "nothing is left to do without you"
    except Stop as e:
        code, why = e.code, str(e)
    except (un.NotStarted, ctl.Refused, ctl.CannotRun) as e:
        code, why = 2, ctl.clean(e, 300)
    except un.Interrupted:
        code, why = 1, "interrupted"
    un.ignore_stop_signals()
    report = {"status": "finished" if code == 0 else "not started" if code == 2 else "stopped", "reason": why,
              "runs": state["runs"], "waiting_for_you": state["mine"]}
    if ledger:
        report["spent_usd"] = round(ledger["spent"], 2)
        try:
            jobs = fac.load_board()["jobs"]
            report["done"] = [j["id"] for j in jobs if j["stage"] == "done"]
            for j in jobs:
                if j["stage"] == "needs-human":
                    report["waiting_for_you"].setdefault(j["id"], ctl.clean(j.get("parked_reason"), 200))
        except (ctl.Refused, ctl.CannotRun):
            pass
    un.say(json.dumps(report))
    if command:
        un.notify(fac, command, report, env)
    return code


if __name__ == "__main__":
    sys.exit(main())
