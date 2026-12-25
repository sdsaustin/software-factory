"""Unattended runs (FR-2): tests/fake_claude.py stands in for `claude`, tests/fake_gh.py for `gh`."""
import json
import os
import shutil
import signal
import subprocess
import sys
import time

from helpers import read_json, write_json
from helpers.fixture import FACTORY_TEMPLATES, REPO
from helpers.jobs import JOB, board, job
from helpers.projects import toy_project
from helpers.server import load_module

CREDENTIALS = ("CI", "GITHUB_ACTIONS", "ANTHROPIC_API_KEY", "ANTHROPIC_AUTH_TOKEN", "CLAUDE_CODE_OAUTH_TOKEN")


def _shim(fx, folder, name, script):
    path = folder / name
    path.write_text(f'#!/bin/sh\nexec "{sys.executable}" "{REPO / "tests" / script}" "$@"\n')
    path.chmod(0o755)


def _setup(fx, plan=None, pr=False, **settings):
    repo = toy_project(fx)
    cfg_path = repo / "factory" / "config.json"
    cfg = read_json(cfg_path)
    cfg["unattended"] = dict(cfg["unattended"], notify_command=f"cat > {fx.root}/notified.json", **settings)
    if pr:
        cfg["delivery"].update(mode="pr", check_grace_seconds=0)
    write_json(cfg_path, cfg)
    fx.git(repo, "commit", "-qam", "factory: settings")
    for name in CREDENTIALS:
        fx.env.pop(name, None)
    fake = fx.root / "fake"
    fake.mkdir()
    write_json(fake / "plan.json", plan or {"steps": ["finish"]})
    _shim(fx, fake, "claude", "fake_claude.py")
    fx.env.update(PATH=f"{fake}{os.pathsep}{fx.env['PATH']}", FAKE_CLAUDE=str(fake))
    if pr:
        origin = fx.root / "origin.git"
        fx.git(repo, "clone", "-q", "--bare", str(repo), str(origin))
        fx.git(repo, "remote", "add", "origin", str(origin))
        _shim(fx, fake, "gh", "fake_gh.py")
        fx.env.update(FAKE_GH=str(fake), FAKE_GH_ORIGIN=str(origin))
    return repo, fake


def _wrapper(fx, repo, *args, **env):
    r = fx.run([sys.executable, str(repo / "factory" / "unattended.py"), *(args or ["run"])], cwd=repo,
               env=dict(fx.env, **env), check=False, timeout=120)
    lines = r.stdout.strip().splitlines()
    summary = json.loads(lines[-1]) if lines and lines[-1].startswith("{") else None
    return r, summary


def _calls(fake):
    log = fake / "calls.jsonl"
    return [json.loads(ln) for ln in log.read_text().splitlines()] if log.exists() else []


def test_finished_run_with_a_parked_job(fx):
    repo, fake = _setup(fx, {"steps": ["park", "finish"]})
    r, summary = _wrapper(fx, repo, ANTHROPIC_API_KEY="shell-key", ANTHROPIC_AUTH_TOKEN="shell-token")
    assert r.returncode == 0, r.stdout + r.stderr
    assert summary == {"done": [], "parked": [{"id": JOB, "reason": "DECISION"}], "pull_requests": [],
                       "cost_usd": 1.25, "denied_tools": ["Bash"], "run_status": "done", "status": "finished"}
    sent = (fx.root / "notified.json").read_text()
    assert json.loads(sent) == summary and "LEAKED" not in sent + r.stdout + r.stderr
    call = _calls(fake)[0]
    argv = call["argv"]
    assert argv[:2] == ["-p", "/software-factory:factory run --unattended --budget 216"]
    assert argv[argv.index("--permission-mode") + 1] == "auto"
    assert argv[argv.index("--permission-prompts") + 1] == "none"
    assert argv[argv.index("--max-budget-usd") + 1] == "20"
    assert argv[argv.index("--allowedTools") + 1:] == ["Bash(git merge --no-ff factory/*)",
                                                        "Bash(python3 factory/factoryctl.py deliver *)"]
    assert "bypassPermissions" not in argv and "--bare" not in argv and "--plugin-dir" not in argv
    assert not [k for k in call["env"] if k.startswith("ANTHROPIC")], "no key reaches claude on a subscription"
    assert call["env"]["CLAUDE_CODE_PRINT_BG_WAIT_CEILING_MS"] == str(240 * 60000)
    assert not (repo / "factory" / "__pycache__").exists()


def test_runs_that_did_not_finish(fx):
    repo, fake = _setup(fx)
    assert _wrapper(fx, repo)[0].returncode == 0
    for plan, why in (({"steps": []}, "without finishing a run"),
                      ({"steps": [], "exit": 1, "result": {"subtype": "error_max_budget_usd", "is_error": True}},
                       "spending cap"),
                      ({"steps": ["finish"], "result": {"is_error": True}}, "claude failed")):
        write_json(fake / "plan.json", plan)
        r, summary = _wrapper(fx, repo)
        assert r.returncode == 1 and summary["status"] == "failed" and why in summary["reason"], (plan, summary)


def test_an_interrupted_run_is_resumed_but_not_under_a_live_session(fx):
    repo, fake = _setup(fx, {"steps": []})
    fx.ctl(repo, "set", 'run={"status":"running","started":"2026-01-01T00:00:00+00:00","current":null,"jobs_done":0}')
    fx.ctl(repo, "job-new", JOB, "--title", "Add slugify", "--item", "B1")
    r, summary = _wrapper(fx, repo)
    assert r.returncode == 2 and "last 15 minutes" in summary["reason"] and not _calls(fake)
    log = repo / "factory" / "events.jsonl"
    log.write_text("".join(json.dumps(dict(json.loads(ln), at="2026-01-01T00:00:00+00:00")) + "\n"
                           for ln in log.read_text().splitlines()))
    write_json(fake / "plan.json", {"steps": ["finish"]})
    assert _wrapper(fx, repo)[0].returncode == 0
    assert _calls(fake)[0]["argv"][1].startswith("/software-factory:factory run resume --unattended")


def _age_events(repo):
    log = repo / "factory" / "events.jsonl"
    log.write_text("".join(json.dumps(dict(json.loads(ln), at="2026-01-01T00:00:00+00:00")) + "\n"
                           for ln in log.read_text().splitlines()))


def test_a_local_pr_mode_resume_is_not_blocked_by_its_own_restore(fx):
    repo, fake = _setup(fx, {"steps": ["midjob"], "exit": 1}, pr=True)
    assert _wrapper(fx, repo)[0].returncode == 1
    _age_events(repo)
    before = (repo / "factory" / "events.jsonl").read_text()
    write_json(fake / "plan.json", {"steps": []})
    r, summary = _wrapper(fx, repo)
    assert len(_calls(fake)) == 2, summary
    assert _calls(fake)[1]["argv"][1].startswith("/software-factory:factory run resume")
    assert (repo / "factory" / "events.jsonl").read_text() == before, "a present worktree is left alone"


def test_a_runner_never_starts_from_stale_state(fx):
    repo, fake = _setup(fx, pr=True)
    origin, other = fx.root / "origin.git", fx.root / "other"
    (repo / "factory" / "learnings.md").write_text("from the last run\n")
    fx.git(repo, "commit", "-qam", "factory: record")
    fx.ctl(repo, "deliver", "--state")  # opens the state pull request
    fx.git(fx.root, "clone", "-q", str(origin), str(other))
    (other / "factory" / "learnings.md").write_text("something else\n")
    fx.git(other, "commit", "-qam", "factory: record")
    fx.git(other, "push", "-q", "origin", "main")
    r, summary = _wrapper(fx, other, "run", "--plugin-dir", str(REPO), CI="true", CLAUDE_CODE_OAUTH_TOKEN="t")
    assert r.returncode == 2 and "conflicts with" in summary["reason"] and not _calls(fake), summary


def test_nothing_to_do_costs_nothing(fx):
    repo, fake = _setup(fx)
    backlog = repo / "factory" / "backlog.md"
    backlog.write_text(backlog.read_text().replace("- [ ] B1", "- [x] B1"))
    r, summary = _wrapper(fx, repo)
    assert r.returncode == 0 and summary["status"] == "nothing to do" and not _calls(fake)


def test_refusals_start_nothing(fx):
    repo, fake = _setup(fx)
    r, summary = _wrapper(fx, repo, CI="true", CLAUDE_CODE_OAUTH_TOKEN="t")
    assert r.returncode == 2 and "delivery.mode is local" in summary["reason"]
    assert json.loads((fx.root / "notified.json").read_text()) == summary
    cfg_path = repo / "factory" / "config.json"
    cfg = read_json(cfg_path)
    cfg["unattended"]["credential"] = "api_key"
    write_json(cfg_path, cfg)
    r, summary = _wrapper(fx, repo)
    assert r.returncode == 2 and "ANTHROPIC_API_KEY is not set" in summary["reason"]
    assert _wrapper(fx, repo, ANTHROPIC_API_KEY="k")[0].returncode == 0
    assert _calls(fake)[0]["env"]["ANTHROPIC_API_KEY"] == "k"
    cfg["delivery"]["mode"] = "pr"
    cfg["unattended"]["credential"] = "subscription"
    write_json(cfg_path, cfg)
    r, summary = _wrapper(fx, repo, "run", CI="true", ANTHROPIC_API_KEY="k")
    assert r.returncode == 2 and "--plugin-dir" in summary["reason"]
    r, summary = _wrapper(fx, repo, "run", "--plugin-dir", str(REPO), CI="true", ANTHROPIC_API_KEY="k")
    assert r.returncode == 2 and "CLAUDE_CODE_OAUTH_TOKEN" in summary["reason"]
    assert len(_calls(fake)) == 1


def test_one_runner_at_a_time(fx):
    import fcntl
    repo, fake = _setup(fx)
    with open(repo / ".git" / "factory-unattended.lock", "a") as held:
        fcntl.flock(held, fcntl.LOCK_EX)
        r, summary = _wrapper(fx, repo)
    assert r.returncode == 2 and "holds the lock" in summary["reason"] and not _calls(fake)


def test_the_time_limit_ends_the_whole_process_group(fx):
    repo, fake = _setup(fx, {"steps": ["sleep"]})
    wrapper = load_module(FACTORY_TEMPLATES, "unattended.py")
    fac = wrapper.ctl.Factory(repo / "factory")
    _, _, _, timed_out = wrapper.run_claude(fac, ["sh", "-c", "claude & wait"], fx.env, 2)
    assert timed_out
    pid = int((fake / "pid").read_text())
    for _ in range(50):
        try:
            os.kill(pid, 0)
        except ProcessLookupError:
            break
        time.sleep(0.1)
    else:
        raise AssertionError("the grandchild of the killed command is still running")
    settings = {"max_minutes": 1, "max_usd": 1}
    assert "after 1 minutes" in wrapper.judge(None, board(repo), 0, {}, True, settings)


def test_a_fresh_runner_picks_up_an_interrupted_job(fx):
    repo, fake = _setup(fx, {"steps": ["midjob"], "exit": 1,
                             "result": {"subtype": "error_max_budget_usd", "is_error": True}}, pr=True)
    origin = fx.root / "origin.git"
    runner = {"CI": "true", "CLAUDE_CODE_OAUTH_TOKEN": "t"}
    r, summary = _wrapper(fx, repo, "run", "--plugin-dir", str(REPO), **runner)
    assert r.returncode == 1 and "not_saved" not in summary, r.stdout + r.stderr
    half = job(repo)["workspace"]
    assert fx.git(origin, "show", f"factory/{JOB}:textkit.py") == "half = 'built'"
    assert f'"{JOB}"' in fx.git(origin, "show", "main:factory/board.json")

    shutil.rmtree(half["path"])  # the runner and its disk are gone
    clone = fx.root / "clone"
    fx.git(fx.root, "clone", "-q", str(origin), str(clone))
    shutil.rmtree(repo)
    write_json(fake / "plan.json", {"steps": []})
    _wrapper(fx, clone, "run", "--plugin-dir", str(REPO), **runner)
    second = _calls(fake)[-1]["argv"]
    assert second[1].startswith("/software-factory:factory run resume")
    assert second[second.index("--plugin-dir") + 1] == str(REPO)
    tree = job(clone)["workspace"]["path"]
    assert tree != half["path"] and (clone.parent / ".software-factory-worktrees" / "clone" / JOB).is_dir()
    assert fx.git(tree, "show", "HEAD:textkit.py") == "half = 'built'"
    assert "NEXT: `worktree create`" in fx.ctl(clone, "recover", JOB, "--confirmed").stdout


def test_a_local_run_never_commits_the_humans_edits(fx):
    repo, _ = _setup(fx, {"steps": []}, pr=True)
    (repo / "docs").mkdir()
    (repo / "docs" / "draft.md").write_text("mine, unfinished\n")
    head = fx.git(repo, "rev-parse", "HEAD")
    _wrapper(fx, repo)
    r, _ = _wrapper(fx, repo, "save")
    assert r.returncode == 0 and fx.git(repo, "rev-parse", "HEAD") == head
    assert fx.git(repo, "status", "--porcelain", "docs") == "?? docs/"


def test_settings_are_validated_and_migrated(fx):
    repo, _ = _setup(fx)
    cfg_path = repo / "factory" / "config.json"
    good = read_json(cfg_path)
    for key, value in (("credential", "oauth"), ("max_usd", 0), ("max_usd", True), ("max_minutes", 1.5),
                       ("notify_command", "")):
        write_json(cfg_path, dict(good, unattended=dict(good["unattended"], **{key: value})))
        assert f"unattended.{key}" in fx.ctl(repo, "check", check=False).stderr, (key, value)
    write_json(cfg_path, dict(good, unattended=dict(good["unattended"], api_key="x")))
    assert "secrets are not allowed" in fx.ctl(repo, "check", check=False).stderr
    old = {k: v for k, v in good.items() if k != "unattended"}
    write_json(cfg_path, old)
    fx.ctl(repo, "migrate", "--apply")
    assert read_json(cfg_path)["unattended"] == {"credential": "subscription", "max_usd": 20, "max_minutes": 240,
                                                 "notify_command": None}


def _intake(fx, repo, items, auto_ready=False):
    lines = "".join(json.dumps(i) + "\n" for i in items)
    (fx.root / "items.jsonl").write_text(lines)
    cfg_path = repo / "factory" / "config.json"
    cfg = read_json(cfg_path)
    cfg["intake"]["sources"] = [{"name": "errors", "command": f"cat {fx.root}/items.jsonl", "auto_ready": auto_ready}]
    write_json(cfg_path, cfg)
    fx.git(repo, "commit", "-qam", "factory: intake")


def _empty_backlog(fx, repo):
    (repo / "factory" / "backlog.md").write_text("# Backlog\n")
    fx.git(repo, "commit", "-qam", "factory: drained")


def test_an_intake_item_starts_a_run_and_a_critical_one_notifies_at_once(fx):
    repo, fake = _setup(fx)
    _empty_backlog(fx, repo)
    log = fx.root / "all.jsonl"
    cfg_path = repo / "factory" / "config.json"
    cfg = read_json(cfg_path)
    cfg["unattended"]["notify_command"] = f"cat >> {log}"
    write_json(cfg_path, cfg)
    _intake(fx, repo, [{"key": "e1", "title": "LEAKED crash", "severity": "critical"}], auto_ready=True)
    r, summary = _wrapper(fx, repo)
    assert r.returncode == 0 and summary["status"] == "finished", r.stdout + r.stderr
    sent = [json.loads(ln) for ln in log.read_text().splitlines()]
    assert sent[0] == {"status": "critical intake", "items": ["errors-e1"]} and sent[-1] == summary
    assert "LEAKED" not in log.read_text() and len(_calls(fake)) == 1
    _wrapper(fx, repo)
    assert len([ln for ln in log.read_text().splitlines() if "critical intake" in ln]) == 1


def test_a_runner_keeps_what_it_collected_when_there_is_nothing_to_run(fx):
    repo, fake = _setup(fx, pr=True)
    _empty_backlog(fx, repo)
    _intake(fx, repo, [{"key": "e1", "title": "a crash"}])
    fx.git(repo, "push", "-q", "origin", "main")
    plugin = fx.root / "plugin"
    plugin.mkdir()
    r, summary = _wrapper(fx, repo, "run", "--plugin-dir", str(plugin), CI="true", CLAUDE_CODE_OAUTH_TOKEN="t")
    assert r.returncode == 0 and summary["status"] == "nothing to do", r.stdout + r.stderr
    assert _calls(fake) == [] and "not_saved" not in summary, r.stderr
    origin = fx.root / "origin.git"
    assert "errors-e1" in fx.git(origin, "show", "main:factory/intake/index.json")


def _stop_the_wrapper(fx, repo, sig, ready):
    """Signal a running wrapper once `ready` exists; (exit code, output, summary)."""
    p = subprocess.Popen([sys.executable, str(repo / "factory" / "unattended.py"), "run"], cwd=repo, env=fx.env,
                         stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True, start_new_session=True,
                         preexec_fn=lambda: signal.signal(sig, signal.SIG_DFL))
    try:
        end = time.time() + 60
        while not (ready.exists() and ready.read_text().strip()):
            assert p.poll() is None and time.time() < end, "the wrapper never got that far"
            time.sleep(0.1)
        p.send_signal(sig)
        out, err = p.communicate(timeout=60)
    finally:
        if p.poll() is None:
            p.kill()
    lines = out.strip().splitlines()
    return p.returncode, out + err, json.loads(lines[-1]) if lines and lines[-1].startswith("{") else None


def _gone(pid):
    try:
        os.kill(pid, 0)
        return False
    except ProcessLookupError:
        return True


def _stopped_mid_job(fx, sig):
    repo, fake = _setup(fx, {"steps": ["midjob", "sleep"]})
    code, output, summary = _stop_the_wrapper(fx, repo, sig, fake / "pid")
    assert code == 1 and summary, (code, output)
    assert summary["status"] == "failed" and summary["reason"] == "interrupted", summary
    assert json.loads((fx.root / "notified.json").read_text()) == summary
    assert _gone(int((fake / "pid").read_text())), "claude outlived the wrapper"


def test_a_terminated_run_still_reports(fx):
    _stopped_mid_job(fx, signal.SIGTERM)


def test_a_run_stopped_with_ctrl_c_still_reports(fx):
    _stopped_mid_job(fx, signal.SIGINT)


def test_a_stop_before_claude_starts_still_reports(fx):
    marker = fx.root / "pulling"
    repo, fake = _setup(fx)
    path = repo / "factory" / "config.json"
    cfg = read_json(path)
    cfg["intake"]["sources"] = [{"name": "slow", "command": f"echo 1 > '{marker}'; exec sleep 20"}]
    write_json(path, cfg)
    fx.git(repo, "commit", "-qam", "factory: slow source")
    code, output, summary = _stop_the_wrapper(fx, repo, signal.SIGTERM, marker)
    assert code == 1 and summary == {"status": "failed", "reason": "interrupted"}, (code, output)
    assert json.loads((fx.root / "notified.json").read_text()) == summary and not _calls(fake)


def _wait_for(p, ready):
    end = time.time() + 60
    while not (ready.exists() and ready.read_text().strip()):
        assert p.poll() is None and time.time() < end, "the wrapper never got that far"
        time.sleep(0.1)


def _start(fx, repo, **options):
    return subprocess.Popen([sys.executable, str(repo / "factory" / "unattended.py"), "run"], cwd=repo, env=fx.env,
                            stdout=subprocess.PIPE, stderr=subprocess.PIPE, start_new_session=True, **options)


def test_a_closed_terminal_stops_claude_and_still_notifies(fx):
    repo, fake = _setup(fx, {"steps": ["midjob", "sleep"]})
    p = _start(fx, repo)
    try:
        _wait_for(p, fake / "pid")
        p.stdout.close()  # as when the terminal goes: nothing written from here on arrives
        p.stderr.close()
        p.send_signal(signal.SIGHUP)
        code = p.wait(timeout=60)
    finally:
        if p.poll() is None:
            p.kill()
    assert code == 1, code
    assert json.loads((fx.root / "notified.json").read_text())["reason"] == "interrupted"
    assert _gone(int((fake / "pid").read_text())), "claude outlived the wrapper"


def _ignored_signal_stays_ignored(fx, sig):
    repo, fake = _setup(fx, {"steps": ["midjob", "sleep"]})
    p = _start(fx, repo, preexec_fn=lambda: signal.signal(sig, signal.SIG_IGN))
    try:
        _wait_for(p, fake / "pid")
        p.send_signal(sig)
        time.sleep(1)
        assert p.poll() is None and not _gone(int((fake / "pid").read_text())), "an ignored signal stopped the run"
        p.send_signal(signal.SIGTERM)
        p.communicate(timeout=60)
    finally:
        if p.poll() is None:
            p.kill()
    assert p.returncode == 1


def test_nohup_still_protects_a_run(fx):
    _ignored_signal_stays_ignored(fx, signal.SIGHUP)


def test_a_run_started_in_the_background_of_a_script_ignores_ctrl_c(fx):
    _ignored_signal_stays_ignored(fx, signal.SIGINT)


def test_closing_a_real_terminal_reports_the_run(fx):
    import fcntl
    import pty
    import termios
    repo, fake = _setup(fx, {"steps": ["midjob", "sleep"]})
    master, slave = pty.openpty()

    def own_terminal():
        signal.signal(signal.SIGHUP, signal.SIG_DFL)
        os.setsid()
        fcntl.ioctl(0, termios.TIOCSCTTY, 0)

    p = subprocess.Popen([sys.executable, str(repo / "factory" / "unattended.py"), "run"], cwd=repo, env=fx.env,
                         stdin=slave, stdout=slave, stderr=slave, preexec_fn=own_terminal)
    os.close(slave)
    try:
        _wait_for(p, fake / "pid")
        os.close(master)  # the window is closed: the kernel sends the hangup
        code = p.wait(timeout=60)
    finally:
        if p.poll() is None:
            p.kill()
    assert code == 1, code
    assert json.loads((fx.root / "notified.json").read_text())["reason"] == "interrupted"
    assert _gone(int((fake / "pid").read_text())), "claude outlived the wrapper"
