"""Live: factory/unattended.py drives a real `claude -p` (FR-2), on a toy project with local delivery,
including a run that is stopped in the middle of a job and run again."""
import json
import os
import shutil
import signal
import subprocess
import sys
import time
from datetime import datetime, timezone

from helpers import read_json, write_json
from helpers.fixture import REPO
from helpers.live import Live, _installed_plugins
from helpers.projects import TOY_ITEM, toy_project

CLAMP_ITEM = ("- [ ] B1 Add clamp(value, low, high) for integers in a new module clamp.py, with tests in test_clamp.py: "
              "returns low if value < low, high if value > high, else value; callers always pass int with low <= high\n")


def _project(fx, **settings):
    repo = toy_project(fx)
    cfg = read_json(repo / "factory" / "config.json")
    cfg["unattended"].update(settings, notify_command=f"cat > {fx.root}/notified.json")
    write_json(repo / "factory" / "config.json", cfg)
    # The wrapper passes no --settings, so the fixture itself turns the developer's other plugins off.
    (repo / ".claude").mkdir()
    write_json(repo / ".claude" / "settings.local.json", {"enabledPlugins": {k: False for k in _installed_plugins()}})
    (repo / ".gitignore").write_text((repo / ".gitignore").read_text() + ".claude/\n")
    fx.git(repo, "commit", "-qam", "fixture: unattended settings")
    return repo


def _run(fx, repo, live):
    r = fx.run([sys.executable, "factory/unattended.py", "run", "--plugin-dir", str(REPO)], cwd=repo,
               env=live.env, check=False, timeout=3600)
    log = repo / ".git" / "factory-unattended-last.log"
    if log.exists():
        shutil.copy(log, live.out / "unattended-last.log")
    (live.out / "wrapper.txt").write_text(f"exit {r.returncode}\n{r.stdout}\n{r.stderr}")
    print(f"  wrapper exit {r.returncode}\n" + "\n".join("    " + ln for ln in (r.stdout + r.stderr).splitlines()))
    lines = log.read_text().splitlines() if log.exists() else []
    result = next((json.loads(ln) for ln in lines if ln.startswith("{")), {})
    shown = {k: result.get(k) for k in ("type", "subtype", "is_error", "total_cost_usd", "num_turns")}
    print(f"  claude: {shown} {lines[-1] if lines else ''}\n  keys: {sorted(result)}")
    print(f"  denials: {json.dumps(result.get('permission_denials'))[:1500]}")
    return r, json.loads(r.stdout.strip().splitlines()[-1]), result


def test_unattended_run_finishes_a_job(fx):
    repo = _project(fx)
    with Live(fx, repo) as live:
        r, summary, _ = _run(fx, repo, live)
    assert r.returncode == 0 and summary["status"] == "finished", summary
    assert summary["done"], summary
    assert "def slugify" in fx.git(repo, "show", "main:textkit.py")
    assert json.loads((fx.root / "notified.json").read_text()) == summary


def test_unattended_run_stops_at_the_spending_cap(fx):
    repo = _project(fx, max_usd=0.05)
    with Live(fx, repo) as live:
        live.env["CLAUDE_CODE_DISABLE_ADVISOR_TOOL"] = "1"  # nothing to learn here from paying for one
        r, summary, _ = _run(fx, repo, live)
    assert r.returncode == 1 and "spending cap" in summary["reason"], summary


def _alive(pgid):
    try:
        os.killpg(pgid, 0)
        return True
    except (ProcessLookupError, PermissionError):
        return False


def _interrupt_mid_job(fx, repo, live):
    """Start the wrapper, wait until a job is being built, then SIGTERM the wrapper only."""
    argv = [sys.executable, "factory/unattended.py", "run", "--plugin-dir", str(REPO)]
    child = None
    with open(live.out / "interrupted.txt", "w") as out:
        wrapper = subprocess.Popen(argv, cwd=repo, env=live.env, stdout=out, stderr=out, start_new_session=True)
        try:
            end = time.time() + 1800
            while True:
                try:
                    jobs = read_json(repo / "factory" / "board.json")["jobs"]
                except (OSError, ValueError):
                    jobs = []
                if jobs and jobs[0]["stage"] in ("build", "verify", "review"):
                    break
                assert wrapper.poll() is None, f"the run ended before it could be interrupted ({wrapper.returncode})"
                assert time.time() < end, "the moment to interrupt never came"
                time.sleep(2)
            child = int(subprocess.run(["pgrep", "-P", str(wrapper.pid)], capture_output=True,
                                       text=True).stdout.split()[0])
            assert os.getpgid(child) == child and _alive(child), "the wrapper's child is not the claude session"
            wrapper.send_signal(signal.SIGTERM)
            wrapper.wait(timeout=120)
            time.sleep(5)
            assert not _alive(child), "claude outlived the wrapper"
        finally:  # never leave a session spending after the test
            if wrapper.poll() is None:
                wrapper.kill()
            if child and _alive(child):
                os.killpg(child, signal.SIGKILL)
    return wrapper.returncode, jobs[0]


def test_an_interrupted_unattended_run_is_finished_by_the_next_one(fx):
    repo = _project(fx, max_usd=15, max_minutes=60)
    backlog = repo / "factory" / "backlog.md"
    backlog.write_text(backlog.read_text().replace(TOY_ITEM, CLAMP_ITEM))
    fx.git(repo, "commit", "-qam", "fixture: an item with nothing to decide")
    with Live(fx, repo) as live:
        live.env["CLAUDE_CODE_DISABLE_ADVISOR_TOOL"] = "1"
        code, before = _interrupt_mid_job(fx, repo, live)
        print(f"  interrupted {before['id']} in {before['stage']}: wrapper exit {code}, "
              f"notified {(fx.root / 'notified.json').exists()}\n"
              f"  output: {(live.out / 'interrupted.txt').read_text().strip()}")
        stopped = json.loads((fx.root / "notified.json").read_text())  # the refused rerun below overwrites it
        assert code == 1 and stopped["status"] == "failed" and stopped["reason"] == "interrupted", (code, stopped)
        print("  git status: " + fx.git(repo, "status", "--porcelain").replace("\n", " | "))

        r = fx.run([sys.executable, "factory/unattended.py", "run", "--plugin-dir", str(REPO)], cwd=repo,
                   env=live.env, check=False, timeout=300)
        assert r.returncode == 2 and "active in the last 15 minutes" in r.stdout, r.stdout + r.stderr
        last = (repo / "factory" / "events.jsonl").read_text().strip().splitlines()[-1]
        age = (datetime.now(timezone.utc) - datetime.fromisoformat(json.loads(last)["at"])).total_seconds()
        print(f"  refused as expected; waiting {max(0, 910 - age):.0f}s", flush=True)
        time.sleep(max(0, 910 - age))

        r, summary, _ = _run(fx, repo, live)
    assert "starting: run resume" in r.stdout
    assert r.returncode == 0 and summary["status"] == "finished", summary
    board = read_json(repo / "factory" / "board.json")
    assert [j["id"] for j in board["jobs"]] == [before["id"]], "a second job was started for the item"
    assert board["jobs"][0]["stage"] == "done", board["jobs"][0].get("parked_reason")
    assert board["run"]["jobs_done"] == 1 and board["run"]["status"] == "done", board["run"]
    assert "- [x] " in (repo / "factory" / "backlog.md").read_text()
    assert "def clamp" in fx.git(repo, "show", "main:clamp.py")
    assert '"recover"' in (repo / "factory" / "events.jsonl").read_text(), "resume did not use factoryctl recover"
    assert fx.git(repo, "branch", "--show-current") == "main"
    assert not fx.git(repo, "status", "--porcelain", "--", "factory"), "factory state was left uncommitted"
    assert json.loads((fx.root / "notified.json").read_text()) == summary
