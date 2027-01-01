#!/usr/bin/env python3
"""Run the factory with nobody at the keyboard: lock, start `claude -p`, judge the result by the board, notify.

  python3 factory/unattended.py run [--plugin-dir DIR]   one unattended `/factory run`
  python3 factory/unattended.py save                     on CI: commit and push what an interrupted run left

Settings are under `unattended` in factory/config.json. Exit code 0: the run finished (jobs may be parked);
1: it did not finish; 2: it was not started.
"""
import argparse
import json
import os
import signal
import subprocess
import sys
from datetime import datetime, timezone
from pathlib import Path

sys.dont_write_bytecode = True  # no __pycache__ in factory/, which gets committed
sys.path.insert(0, str(Path(__file__).resolve().parent))
import factoryctl as ctl  # noqa: E402

try:
    import fcntl
except ImportError:  # Windows: no runner lock
    fcntl = None

ALLOWED_TOOLS = ["Bash(git merge --no-ff factory/*)", "Bash(python3 factory/factoryctl.py deliver *)"]
CREDENTIAL_VARS = ["ANTHROPIC_API_KEY", "ANTHROPIC_AUTH_TOKEN"]
MID_JOB = ("spec", "build", "verify", "review", "triage", "decision")
KILL_GRACE_SECONDS = 30
SOURCE_TIMEOUT_SECONDS = 300  # per intake command: this happens before the run's own time limit starts


class NotStarted(Exception):
    pass


class Interrupted(BaseException):
    """Ctrl-C, SIGTERM or a closed terminal: stop claude, then still save and report."""


STOP_SIGNALS = [getattr(signal, n) for n in ("SIGINT", "SIGTERM", "SIGHUP") if hasattr(signal, n)]


def say(text, stream=None):
    stream = stream or sys.stdout
    try:
        print(text, file=stream, flush=True)
    except OSError:  # the terminal is gone: the run must still get as far as notify_command
        os.dup2(os.open(os.devnull, os.O_WRONLY), stream.fileno())


def ignore_stop_signals():
    """Once is enough (CI sends SIGINT and then SIGTERM): a second one must not cut the report short."""
    for sig in STOP_SIGNALS:
        signal.signal(sig, signal.SIG_IGN)


def interrupted(signum, frame):
    ignore_stop_signals()
    raise Interrupted()


def on_ci(env):
    return str(env.get("CI", "")).lower() in ("1", "true") or env.get("GITHUB_ACTIONS") == "true"


def factory_ctl(fac, *args):
    """A factoryctl command in its own process; (exit code, output)."""
    r = subprocess.run([sys.executable, str(fac.dir / "factoryctl.py"), "--dir", str(fac.dir), *args],
                       cwd=fac.root, capture_output=True, text=True)
    return r.returncode, (r.stdout + r.stderr).strip()


def git_path(fac, name):
    r = fac.git("rev-parse", "--git-common-dir", check=False)
    if r.returncode != 0:
        raise NotStarted("not a git repository")
    common = Path(r.stdout.strip())
    return (common if common.is_absolute() else fac.root / common) / name


def take_lock(fac):
    """Held until this process ends. Not factory.lock: factoryctl takes that one for each command."""
    f = open(git_path(fac, "factory-unattended.lock"), "a")
    if fcntl:
        try:
            fcntl.flock(f, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError:
            f.close()
            raise NotStarted("another unattended run holds the lock")
    return f


def claude_env(settings, env):
    env = dict(env)
    key = env.get("ANTHROPIC_API_KEY")
    if settings["credential"] == "subscription":
        for name in CREDENTIAL_VARS:  # a variable left in the shell must not be billed by accident
            env.pop(name, None)
        if on_ci(env) and not env.get("CLAUDE_CODE_OAUTH_TOKEN"):
            raise NotStarted("CLAUDE_CODE_OAUTH_TOKEN is not set (create it with `claude setup-token`)")
    elif not key:
        raise NotStarted("unattended.credential is api_key but ANTHROPIC_API_KEY is not set")
    # The default ten-minute wait can end a run before its subagents have finished.
    env["CLAUDE_CODE_PRINT_BG_WAIT_CEILING_MS"] = str(settings["max_minutes"] * 60000)
    env["FACTORY_UNATTENDED"] = "1"  # factoryctl then takes "the human decided" only from the human's own action
    return env


def recently_active(fac, board):
    """True when a job marked in flight by a run logged something in the last 15 minutes."""
    run = board.get("run") or {}
    if run.get("status") != "running":
        return False
    events, _ = fac.events()
    if not events:
        return False
    return (datetime.now(timezone.utc) - datetime.fromisoformat(events[-1]["at"])).total_seconds() < 900


def pending_actions(fac):
    """Dashboard clicks a run would apply."""
    try:
        queued = [json.loads(ln) for ln in (fac.dir / "actions.jsonl").read_text().splitlines() if ln.strip()]
        applied_path = fac.dir / "actions-applied.json"
        applied = json.loads(applied_path.read_text()).get("applied", []) if applied_path.exists() else []
        done = {a.get("id") for a in applied}
        return any(a.get("id") not in done for a in queued)
    except FileNotFoundError:
        return False
    except (OSError, ValueError, AttributeError):
        return True  # unreadable: let the run look


def nothing_to_do(fac, board):
    if pending_actions(fac):
        return False
    if planning(board, fac.load_config()):
        return board["plan"]["status"] != "running"  # at a gate, only an answer moves it
    if any(j["stage"] in MID_JOB for j in board["jobs"]):
        return False
    if any(j["stage"] == "needs-human" and str(j.get("parked_reason")).startswith("NEEDS PR") for j in board["jobs"]):
        return False
    return factory_ctl(fac, "ready", "--first")[1] == "none"  # it exits 1 then


def planning(board, cfg):
    """A plan in progress that autopilot is to carry on. Without autopilot a plan waits for its human."""
    plan = board.get("plan") or {}
    return bool(ctl.config_value(cfg, "autopilot.enabled")) and plan.get("status") not in (None, "done")


def build_command(settings, board, plugin_dir, plan=False):
    status = (board.get("run") or {}).get("status")
    command = "run resume" if status in ("running", "stopped") else "run"
    # The run stops between jobs a little before the wrapper would kill it in the middle of one.
    prompt = f"/software-factory:factory {command} --unattended --budget {max(1, settings['max_minutes'] * 9 // 10)}"
    if plan:
        command, prompt = "plan", "/software-factory:factory plan --unattended"
    argv = ["claude", "-p", prompt]
    if plugin_dir:
        argv += ["--plugin-dir", str(Path(plugin_dir).resolve())]
    argv += ["--permission-mode", "auto", "--permission-prompts", "none",
             "--max-budget-usd", str(settings["max_usd"]), "--output-format", "json",
             "--allowedTools", *ALLOWED_TOOLS]  # takes every following argument, so it stays last
    return command, argv


def stop_group(proc):
    for sig in (signal.SIGTERM, signal.SIGKILL):
        try:
            os.killpg(proc.pid, sig)
        except (ProcessLookupError, PermissionError):
            return
        try:
            proc.communicate(timeout=KILL_GRACE_SECONDS)
            return
        except subprocess.TimeoutExpired:
            continue


def run_claude(fac, argv, env, seconds):
    """(exit code, stdout, stderr, timed out). The whole process group ends with this call."""
    try:
        proc = subprocess.Popen(argv, cwd=fac.root, env=env, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
                                stderr=subprocess.PIPE, text=True, start_new_session=True)
    except OSError as e:
        raise NotStarted(f"cannot start claude: {ctl.clean(e)}")
    try:
        out, err = proc.communicate(timeout=seconds)
        return proc.returncode, out, err, False
    except subprocess.TimeoutExpired:
        stop_group(proc)
        return proc.returncode, "", "", True
    except BaseException:  # the wrapper itself is being stopped
        stop_group(proc)
        raise


def parse_result(out):
    for text in (out, out.strip().rsplit("\n", 1)[-1]):
        try:
            data = json.loads(text)
        except ValueError:
            continue
        if isinstance(data, dict):
            return data
    return {}


def save(fac, env):
    """On a CI runner: commit the factory state and push it and the in-flight job branches. Returns the problems."""
    cfg = fac.load_config()
    if not on_ci(env) or ctl.config_value(cfg, "delivery.mode") != "pr":
        return []  # this checkout stays, and may hold the human's own uncommitted edits under docs/
    board = fac.load_board()
    default = board.get("default_branch")
    current = fac.git("symbolic-ref", "--short", "-q", "HEAD", check=False).stdout.strip()
    if current != default:
        return [f"state not saved: the checkout is on {current or 'a detached HEAD'}, not {default}"]
    problems = []
    paths = [p for p in ctl.STATE_PATHS if (fac.root / p).exists()]
    fac.git("add", "--all", "--", *paths)
    if fac.git("diff", "--cached", "--quiet", "--", *paths, check=False).returncode != 0:
        r = fac.git("commit", "--quiet", "-m", "factory: save run state", "--", *paths, check=False)
        if r.returncode != 0:
            problems.append(f"state not committed: {ctl.clean(r.stderr or r.stdout, 160)}")
    for job in board["jobs"]:
        if job["stage"] in ("done", "cancelled") or not fac.rev(job["branch"]):
            continue
        r = fac.git("push", "--quiet", "origin", f"refs/heads/{job['branch']}:refs/heads/{job['branch']}", check=False)
        if r.returncode != 0:
            problems.append(f"{job['id']}: push refused: {ctl.clean(r.stderr, 160)}")
    code, out = factory_ctl(fac, "deliver", "--state", "--wait", "90")
    last = out.rsplit("\n", 1)[-1]
    if code != 0 or last.startswith("NEXT: leave"):
        problems.append(ctl.clean(last, 200))
    return problems


def summarize(before, after, result):
    """Built from the board and the tool's own words only: no issue text, log text or model output."""
    was_done = {j["id"] for j in before.get("jobs", []) if j["stage"] == "done"}
    jobs = after.get("jobs", [])
    done = [j["id"] for j in jobs if j["stage"] == "done" and j["id"] not in was_done]
    parked = []
    for j in jobs:
        if j["stage"] != "needs-human":
            continue
        code = str(j.get("parked_reason") or "").split(":")[0]
        parked.append({"id": j["id"], "reason": code if code in ctl.REASONS else "OTHER"})
    named = set(done) | {p["id"] for p in parked}
    urls = [j["delivery"]["url"] for j in jobs if j["id"] in named and (j.get("delivery") or {}).get("url")]
    denials = result.get("permission_denials") or []
    return {"done": done, "parked": parked, "pull_requests": urls,
            "cost_usd": result.get("total_cost_usd"),
            "denied_tools": sorted({str(d.get("tool_name", "?")) for d in denials if isinstance(d, dict)}),
            "run_status": (after.get("run") or {}).get("status")}


def notify(fac, command, summary, env):
    env = {k: v for k, v in env.items() if k not in CREDENTIAL_VARS + ["CLAUDE_CODE_OAUTH_TOKEN"]}
    try:
        r = subprocess.run(command, shell=True, cwd=fac.root, env=env, input=json.dumps(summary) + "\n",
                           capture_output=True, text=True, timeout=60)
        if r.returncode != 0:
            say(f"notify_command exited {r.returncode}", sys.stderr)
    except (OSError, subprocess.TimeoutExpired) as e:
        say(f"notify_command failed: {type(e).__name__}", sys.stderr)


def judge(started_before, board, code, result, timed_out, settings, plan=False):
    """None when the run finished, else why it did not."""
    run = board.get("run") or {}
    if timed_out:
        return f"stopped after {settings['max_minutes']} minutes"
    if result.get("subtype") == "error_max_budget_usd":
        return f"the spending cap of {settings['max_usd']} USD was reached"
    if code != 0 or result.get("is_error"):
        return f"claude failed (exit {code})"
    if plan:
        if (board.get("plan") or {}).get("status") in ("awaiting-approval", "awaiting-questions", "done"):
            return None
        return "claude exited with the plan neither finished nor waiting at a gate"
    if run.get("started") == started_before or run.get("status") not in ("done", "stopped"):
        return "claude exited without finishing a run (the board does not show a new finished run)"
    return None


def intake_on(cfg):
    return bool(ctl.config_value(cfg, "intake.github_issues.enabled") or
                ctl.config_value(cfg, "intake.followups.enabled") or ctl.config_value(cfg, "intake.sources"))


def pull_intake(fac):
    """Collect new work before deciding whether there is anything to run; the keys of new critical items."""
    code, out = factory_ctl(fac, "intake", "pull", "--timeout", str(SOURCE_TIMEOUT_SECONDS))
    if code != 0:  # intake never stops a run
        say(f"intake: {ctl.clean(out, 200)}", sys.stderr)
        return []
    lines = out.splitlines()
    for line in lines:
        if line.startswith("SKIPPED"):
            say(f"intake: {line}", sys.stderr)
    return [ln.split(" ", 1)[1] for ln in lines if ln.startswith("CRITICAL ")]


def report_back(fac, env):
    """After the work: say on each issue where it stands, then save. Problems are printed, never fatal."""
    code, out = factory_ctl(fac, "intake", "sync")
    for line in out.splitlines():
        if code != 0 or line.startswith("SKIPPED"):
            say(f"intake: {ctl.clean(line, 200)}", sys.stderr)
    try:
        saved = save(fac, env)
    except (ctl.Refused, ctl.CannotRun) as e:
        saved = [f"state not saved: {ctl.clean(e, 200)}"]
    for problem in saved:
        say(problem, sys.stderr)
    return saved


def run(fac, plugin_dir, env, notify_command=None, max_usd=None):
    """(exit code, summary)."""
    ci = on_ci(env)
    cfg = fac.load_config()
    settings = {k: ctl.config_value(cfg, f"unattended.{k}") for k in ctl.DEFAULT_CONFIG["unattended"]}
    if max_usd is not None:
        settings["max_usd"] = min(settings["max_usd"], max_usd)
    pr_mode = ctl.config_value(cfg, "delivery.mode") == "pr"
    if ci and not pr_mode:
        raise NotStarted("delivery.mode is local: on a CI runner the work would be lost with the runner")
    if ci and not plugin_dir:
        raise NotStarted("on a CI runner pass --plugin-dir (a checkout of the plugin at a pinned tag)")
    environment = claude_env(settings, env)
    # First of all, before anything moves a branch or logs an event.
    if not ci and recently_active(fac, fac.load_board()):
        raise NotStarted("a run is marked running and was active in the last 15 minutes: is a session working on it?")
    if pr_mode:  # start from what an earlier run left on origin, before reading the board
        code, out = factory_ctl(fac, "deliver", "--state")
        stale = "NEXT: leave" in out and ("conflicts with" in out or "changes more than" in out)
        if ci and stale:  # its content never reached this fresh checkout
            raise NotStarted(f"the earlier state is not in this checkout: {ctl.clean(out.rsplit(chr(10), 1)[-1], 200)}")
        if code != 0:
            raise NotStarted(f"cannot fetch the factory state: {ctl.clean(out, 200)}")
        code, out = factory_ctl(fac, "restore")
        if code != 0:
            raise NotStarted(f"cannot restore job branches: {ctl.clean(out, 200)}")
    critical = pull_intake(fac) if intake_on(cfg) else []
    if critical and notify_command:  # at once, not when the run ends; keys only, never the item's text
        notify(fac, notify_command, {"status": "critical intake", "items": critical}, env)
    board = fac.load_board()
    if nothing_to_do(fac, board):
        saved = report_back(fac, env) if intake_on(cfg) else []  # or a runner forgets what it just collected
        return 0, dict(summarize(board, board, {}), status="nothing to do", **({"not_saved": len(saved)} if saved else {}))
    plan = planning(board, cfg)
    command, argv = build_command(settings, board, plugin_dir, plan)
    started_before = (board.get("run") or {}).get("started")
    say(f"starting: {command} (cap {settings['max_usd']} USD, {settings['max_minutes']} minutes)")
    result, why, saved = {}, "interrupted", []
    after = board
    try:
        code, out, err, timed_out = run_claude(fac, argv, environment, settings["max_minutes"] * 60)
        result = parse_result(out)
        # Kept under .git for the person at this machine; never printed, as CI logs can be public.
        ctl.write_atomic(git_path(fac, "factory-unattended-last.log"), f"{out}\n{err}\nexit {code}\n")
        after = fac.load_board()
        why = judge(started_before, after, code, result, timed_out, settings, plan)
    except Interrupted:  # why still says so
        say("interrupted: claude is stopped; saving and reporting", sys.stderr)
        after = fac.load_board()
    finally:
        saved = report_back(fac, env)
    summary = summarize(board, after, result)
    summary["status"] = "failed" if why else "finished"
    if why:
        summary["reason"] = why
    if saved:
        summary["not_saved"] = len(saved)
    return (1 if why else 0), summary


def main(argv=None):
    ap = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    ap.add_argument("--dir", default=str(Path(__file__).resolve().parent), help="the factory/ folder (default: mine)")
    sub = ap.add_subparsers(dest="cmd", required=True)
    p = sub.add_parser("run", help="one unattended factory run")
    p.add_argument("--plugin-dir", help="load the plugin from this folder instead of the installed one")
    p.add_argument("--max-usd", type=float, help="spend no more than this, if below unattended.max_usd")
    sub.add_parser("save", help="on CI: commit and push what an interrupted run left")
    args = ap.parse_args(argv)
    fac = ctl.Factory(args.dir)
    env = dict(os.environ)

    for sig in STOP_SIGNALS:
        if signal.getsignal(sig) != signal.SIG_IGN:  # whoever started us chose that: nohup, or `&` in a script
            signal.signal(sig, interrupted)

    command = None
    try:
        lock = take_lock(fac)  # noqa: F841  held while this process lives
        if args.cmd == "save":
            problems = save(fac, env)
            say("\n".join(problems) or "saved")
            return 1 if problems else 0
        command = ctl.config_value(fac.load_config(), "unattended.notify_command")  # as it was before the run
        code, summary = run(fac, args.plugin_dir, env, command, args.max_usd)
    except NotStarted as e:
        code, summary = 2, {"status": "not started", "reason": str(e)}
    except (ctl.Refused, ctl.CannotRun) as e:
        code, summary = 2, {"status": "not started", "reason": ctl.clean(e, 300)}
    except Interrupted:  # before claude started, or while its result was being reported
        code, summary = 1, {"status": "failed", "reason": "interrupted"}
    ignore_stop_signals()
    say(json.dumps(summary))
    if command:
        notify(fac, command, summary, env)
    return code


if __name__ == "__main__":
    sys.exit(main())
