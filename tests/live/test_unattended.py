"""Live: factory/unattended.py drives a real `claude -p` (FR-2), on a toy project with local delivery."""
import json
import os
import shutil
import sys

from helpers import read_json, write_json
from helpers.fixture import REPO
from helpers.live import Live, _installed_plugins
from helpers.projects import toy_project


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
