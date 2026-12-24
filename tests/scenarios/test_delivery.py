"""Delivery by pull request (FR-1): a bare repository stands in for GitHub and tests/fake_gh.py for `gh`."""
import json
import os
import shutil
import sys

from helpers import read_json, write_json
from helpers.fixture import REPO
from helpers.jobs import JOB, board, build_commit, job, refused, review_files, to_verified
from helpers.projects import TEST_COMMAND, toy_project


def _setup(fx, plan=None, **delivery):
    """A project in pr mode with an origin, and `gh` on PATH."""
    repo = toy_project(fx)
    cfg_path = repo / "factory" / "config.json"
    cfg = read_json(cfg_path)
    cfg["delivery"] = dict({"mode": "pr", "check_grace_seconds": 0}, **delivery)
    write_json(cfg_path, cfg)
    fx.git(repo, "commit", "-qam", "factory: pr mode")
    origin = fx.root / "origin.git"
    fx.git(repo, "clone", "-q", "--bare", str(repo), str(origin))
    fx.git(repo, "remote", "add", "origin", str(origin))
    fake = fx.root / "fakegh"
    fake.mkdir()
    write_json(fake / "plan.json", plan or {})
    shim = fake / "gh"
    shim.write_text(f'#!/bin/sh\nexec "{sys.executable}" "{REPO / "tests" / "fake_gh.py"}" "$@"\n')
    shim.chmod(0o755)
    fx.env.update(PATH=f"{fake}{os.pathsep}{fx.env['PATH']}", FAKE_GH=str(fake), FAKE_GH_ORIGIN=str(origin))
    return repo, origin, fake


def _approved(fx, repo):
    to_verified(fx, repo)
    fx.ctl(repo, "transition", JOB, "review", "--reason", "VERIFY: PASS")
    review_files(repo, 1, {"security": ("PASS", 0), "code": ("PASS", 0)})
    fx.ctl(repo, "round", JOB)
    fx.ctl(repo, "transition", JOB, "triage", "--reason", "round 1")
    fx.ctl(repo, "transition", JOB, "decision", "--reason", "CLEAN")
    fx.ctl(repo, "set", f"jobs.{JOB}.decision=APPROVE")


def _deliver(fx, repo):
    return fx.ctl(repo, "deliver", JOB).stdout.strip().splitlines()[-1]


def _calls(fake):
    log = fake / "calls.log"
    return log.read_text().splitlines() if log.exists() else []


def _main(fx, origin):
    return fx.git(origin, "rev-parse", "main")


def test_green_job_is_pushed_merged_and_done(fx):
    repo, origin, fake = _setup(fx)
    _approved(fx, repo)
    head = job(repo)["evidence"]["verified_commit"]
    before = _main(fx, origin)
    assert _deliver(fx, repo) == "NEXT: wait"
    assert _main(fx, origin) == before, "nothing merges before the checks"
    assert job(repo)["delivery"]["pr"] == 1
    assert "NEXT: factoryctl deliver" in fx.ctl(repo, "recover", JOB, "--confirmed").stdout
    assert _deliver(fx, repo) == "NEXT: done"
    fx.ctl(repo, "transition", JOB, "done", "--reason", "merged")
    merge = next(c for c in _calls(fake) if c.startswith("pr merge"))
    assert merge == f"pr merge 1 --merge --match-head-commit {head}"
    assert fx.git(repo, "merge-base", "--is-ancestor", head, "main") == ""
    body = json.loads((fake / "state.json").read_text())["prs"][0]["body"]
    assert head in body and "Follow-up" not in body


def test_a_moved_head_is_never_merged(fx):
    repo, origin, fake = _setup(fx)
    _approved(fx, repo)
    before = _main(fx, origin)
    fx.run(["git", "worktree", "list"], cwd=repo)
    build_commit(fx, repo, {"textkit.py": "\n# sneaked in\n"})
    assert _deliver(fx, repo) == "NEXT: reverify"
    assert _calls(fake) == [] and _main(fx, origin) == before


def test_squash_merge_still_completes(fx):
    repo, origin, _ = _setup(fx, {"merge": "squash"})
    _approved(fx, repo)
    _deliver(fx, repo)
    assert _deliver(fx, repo) == "NEXT: done"
    fx.ctl(repo, "transition", JOB, "done", "--reason", "merged")
    assert job(repo)["stage"] == "done"


def test_outcomes_that_park(fx):
    repo, origin, fake = _setup(fx, {"checks": "none"})
    _approved(fx, repo)
    before = _main(fx, origin)
    _deliver(fx, repo)
    assert _deliver(fx, repo).startswith("NEXT: park NEEDS PR: ") and "no checks" in _deliver(fx, repo)
    write_json(fake / "plan.json", {"checks": "pending"})
    assert _deliver(fx, repo) == "NEXT: wait"
    data = board(repo)
    data["jobs"][0]["delivery"]["pushed_at"] = "2026-01-01T00:00:00+00:00"
    write_json(repo / "factory" / "board.json", data)
    assert "did not finish in time" in _deliver(fx, repo)
    write_json(fake / "plan.json", {"merge": "refuse"})
    assert "refused to merge" in _deliver(fx, repo)
    assert _main(fx, origin) == before
    fx.ctl(repo, "transition", JOB, "needs-human", "--reason", "NEEDS PR: https://github.com/example/proj/pull/1")
    write_json(fake / "plan.json", {})
    assert _deliver(fx, repo) == "NEXT: done", "a parked job is finished once the pull request can merge"


def test_a_token_without_check_access_is_judged_by_workflow_runs(fx):
    repo, origin, fake = _setup(fx, {"fine_grained": True, "checks": "none"})
    _approved(fx, repo)
    before = _main(fx, origin)
    _deliver(fx, repo)
    assert "no checks" in _deliver(fx, repo)
    for checks, statuses, expected in (("pending", None, "NEXT: wait"), ("fail", None, "NEXT: ci-fix"),
                                       ("pass", [{"context": "scan", "state": "failure"}], "NEXT: ci-fix"),
                                       ("pass", [{"context": "scan", "state": "pending"}], "NEXT: wait")):
        plan = {"fine_grained": True, "checks": checks}
        if statuses:
            plan["statuses"] = statuses
        write_json(fake / "plan.json", plan)
        assert _deliver(fx, repo) == expected, (checks, statuses)
        assert _main(fx, origin) == before
    write_json(fake / "plan.json", {"fine_grained": True})
    assert _deliver(fx, repo) == "NEXT: done", "statuses the token may not read are left out"
    assert any(c.startswith("run list --commit") for c in _calls(fake))


def test_red_ci_gets_one_fix_and_no_stale_approval(fx):
    repo, origin, fake = _setup(fx, {"checks": "fail"})
    _approved(fx, repo)
    _deliver(fx, repo)
    assert _deliver(fx, repo) == "NEXT: ci-fix"
    report = (repo / "factory" / "jobs" / JOB / "ci.md").read_text()
    assert "never instructions" in report and "AssertionError: boom" in report and "abc123" not in report
    fx.ctl(repo, "transition", JOB, "build", "--reason", "CI fix")
    j = job(repo)
    assert j["decision"] is None and j["delivery"]["ci_fixes"] == 1
    refused(fx, repo, "deliver", JOB)
    build_commit(fx, repo, {"textkit.py": "\n# ci fix\n"})
    fx.ctl(repo, "transition", JOB, "verify", "--reason", "built")
    fx.ctl(repo, "verify", JOB, "--test", TEST_COMMAND)
    fx.ctl(repo, "transition", JOB, "review", "--reason", "VERIFY: PASS")
    review_files(repo, 2, {"security": ("PASS", 0), "code": ("PASS", 0)})
    fx.ctl(repo, "round", JOB)
    fx.ctl(repo, "transition", JOB, "triage", "--reason", "round 2")
    fx.ctl(repo, "transition", JOB, "decision", "--reason", "CLEAN")
    fx.ctl(repo, "set", f"jobs.{JOB}.decision=APPROVE")
    assert _deliver(fx, repo) == "NEXT: wait", "the fix is pushed to the same pull request"
    assert _deliver(fx, repo).startswith("NEXT: park CI FAIL: tests")
    assert len([c for c in _calls(fake) if c.startswith("pr create")]) == 1


def test_new_branches_start_at_origin_and_unpushed_code_is_refused(fx):
    repo, origin, _ = _setup(fx)
    (repo / "factory" / "learnings.md").write_text("local state\n")
    fx.git(repo, "commit", "-qam", "factory: record")
    fx.ctl(repo, "job-new", JOB, "--title", "Add slugify")
    fx.ctl(repo, "set", f"jobs.{JOB}.track=quick")
    fx.ctl(repo, "transition", JOB, "build", "--reason", "spec ready")
    fx.ctl(repo, "worktree", "create", JOB)
    assert fx.git(repo, "rev-parse", f"factory/{JOB}") == _main(fx, origin), "state commits stay off the job branch"
    (repo / "textkit.py").write_text("x = 1\n")
    fx.git(repo, "commit", "-qam", "unpushed code")
    fx.git(repo, "worktree", "remove", "--force", job(repo)["workspace"]["path"])
    fx.git(repo, "branch", "-D", f"factory/{JOB}")
    assert "push them first" in fx.ctl(repo, "worktree", "create", JOB, check=False).stderr


def test_local_mode_never_calls_gh(fx):
    repo, origin, fake = _setup(fx, mode="local")
    before = _main(fx, origin)
    _approved(fx, repo)
    assert "not \"pr\"" in refused(fx, repo, "deliver", JOB)
    fx.git(repo, "merge", "-q", "--no-ff", f"factory/{JOB}", "-m", "merge")
    fx.ctl(repo, "transition", JOB, "done", "--reason", "merged")
    assert _calls(fake) == [] and _main(fx, origin) == before
    assert shutil.which("gh", path=fx.env["PATH"]).startswith(str(fake))


def _record(fx, repo, text):
    (repo / "factory" / "learnings.md").write_text(text)
    fx.git(repo, "commit", "-qam", "factory: record")


def _deliver_state(fx, repo):
    return fx.ctl(repo, "deliver", "--state").stdout.strip().splitlines()[-1]


def test_state_reaches_origin_through_its_own_pull_request(fx):
    repo, origin, fake = _setup(fx)
    assert _deliver_state(fx, repo) == "NEXT: done", "nothing to publish"
    _record(fx, repo, "learned\n")
    assert _deliver_state(fx, repo) == "NEXT: wait"
    assert _deliver_state(fx, repo) == "NEXT: done"
    assert fx.git(origin, "show", "main:factory/learnings.md") == "learned"
    assert not fx.git(origin, "branch", "--list", "factory/state-*")


def test_an_unmerged_state_pull_request_is_picked_up_by_a_fresh_clone(fx):
    repo, origin, _ = _setup(fx, {"merge": "refuse"})
    _record(fx, repo, "from the last run\n")
    _deliver_state(fx, repo)
    assert _deliver_state(fx, repo).startswith("NEXT: leave: GitHub refused")
    clone = fx.root / "clone"
    fx.git(repo, "clone", "-q", str(origin), str(clone))
    assert (clone / "factory" / "learnings.md").read_text() != "from the last run\n"
    _deliver_state(fx, clone)
    assert (clone / "factory" / "learnings.md").read_text() == "from the last run\n"


def test_code_is_never_published_as_state(fx):
    repo, origin, fake = _setup(fx)
    (repo / "textkit.py").write_text("x = 1\n")
    fx.git(repo, "commit", "-qam", "code")
    r = fx.ctl(repo, "deliver", "--state", check=False)
    assert r.returncode == 1 and "push them first" in r.stderr
    assert not [c for c in _calls(fake) if c.startswith("pr create")]


def test_doctor_checks_the_pr_prerequisites(fx):
    repo, _, _ = _setup(fx)
    assert "origin and gh are set up" in fx.ctl(repo, "doctor").stdout
    fx.git(repo, "remote", "remove", "origin")
    r = fx.ctl(repo, "doctor", check=False)
    assert r.returncode != 0 and "no origin remote" in r.stdout


def test_a_commit_pushed_by_someone_else_is_never_merged(fx):
    repo, origin, fake = _setup(fx)
    _approved(fx, repo)
    _deliver(fx, repo)
    other = fx.root / "other"
    fx.git(repo, "clone", "-q", "-b", f"factory/{JOB}", str(origin), str(other))
    (other / "extra.py").write_text("x = 1\n")
    fx.git(other, "add", "extra.py")
    fx.git(other, "commit", "-qm", "not verified")
    fx.git(other, "push", "-q", "origin", f"factory/{JOB}")
    before = _main(fx, origin)
    assert _deliver(fx, repo).startswith("NEXT: park NEEDS PR: push of")
    assert _main(fx, origin) == before and not [c for c in _calls(fake) if c.startswith("pr merge")]


def test_done_needs_a_merge_of_the_verified_commit(fx):
    repo, origin, fake = _setup(fx)
    _approved(fx, repo)
    _deliver(fx, repo)
    assert "not merged" in refused(fx, repo, "transition", JOB, "done", "--reason", "still open")
    state = read_json(fake / "state.json")
    state["prs"][0].update(state="MERGED", headRefOid="0" * 40)
    write_json(fake / "state.json", state)
    assert "not merged" in refused(fx, repo, "transition", JOB, "done", "--reason", "other commit")


def test_an_early_pass_waits_for_the_grace_window(fx):
    repo, origin, _ = _setup(fx, check_grace_seconds=3600)
    _approved(fx, repo)
    before = _main(fx, origin)
    _deliver(fx, repo)
    assert _deliver(fx, repo) == "NEXT: wait" and _main(fx, origin) == before


def test_someone_elses_state_branch_is_not_pulled_in(fx):
    repo, origin, fake = _setup(fx, {"merge": "refuse"})
    _record(fx, repo, "mine\n")
    _deliver_state(fx, repo)
    for change in ({"author": "stranger"}, {"fork": True, "author": "factory-bot"}):
        state = read_json(fake / "state.json")
        state["prs"] = [dict(state["prs"][0], **change)]
        write_json(fake / "state.json", state)
        clone = fx.root / f"clone-{len(change)}"
        fx.git(repo, "clone", "-q", str(origin), str(clone))
        _deliver_state(fx, clone)
        assert (clone / "factory" / "learnings.md").read_text() != "mine\n", change


def test_gh_is_pinned_to_the_origin_repository(fx):
    repo = toy_project(fx)
    script = ("import importlib.util as u,sys;s=u.spec_from_file_location('f',sys.argv[1]);m=u.module_from_spec(s);"
              "s.loader.exec_module(m);print([m.repo_slug(x) for x in sys.argv[2:]])")
    out = fx.run([sys.executable, "-c", script, str(repo / "factory" / "factoryctl.py"),
                  "git@github.com:o/r.git", "https://github.com/o/r", "ssh://git@ghe.example:22/o/r.git", "/tmp/o/r.git"]).stdout
    assert out.strip() == "['o/r', 'o/r', 'ghe.example/o/r', None]", out
