"""Parallel jobs (FR-6): side by side without losing an update or excusing a stray write."""
import subprocess
import sys

from helpers import read_json, write_json
from helpers.jobs import JOB, SLUGIFY, board, build_commit, events, job, refused, review_files, to_verified
from helpers.projects import TEST_COMMAND, toy_project

OTHER = "002-other"


def _parallel(fx, repo, jobs=2):
    path = repo / "factory" / "config.json"
    cfg = read_json(path)
    cfg["run"]["parallel_jobs"] = jobs
    write_json(path, cfg)
    fx.git(repo, "commit", "-qam", "factory: parallel")


def _items(fx, repo, *lines):
    with open(repo / "factory" / "backlog.md", "a") as f:
        f.write("".join(f"{ln}\n" for ln in lines))


def _new(fx, repo, jid, item, track="quick"):
    fx.ctl(repo, "job-new", jid, "--title", jid, "--item", item)
    fx.ctl(repo, "set", f"jobs.{jid}.track={track}")


def _two(fx, jobs=2):
    repo = toy_project(fx)
    _parallel(fx, repo, jobs)
    _items(fx, repo, "- [ ] B2 other thing")
    _new(fx, repo, JOB, "B1")
    _new(fx, repo, OTHER, "B2")
    return repo


def _build(fx, repo, jid, files):
    """A builder at work: worktree made, commit on the job's branch."""
    fx.ctl(repo, "transition", jid, "build", "--reason", "spec ready")
    out = fx.ctl(repo, "worktree", "create", jid).stdout
    wt = out.split("WORKTREE: ", 1)[1].split(" (")[0].strip()
    from pathlib import Path
    for rel, text in files.items():
        p = Path(wt) / rel
        old = p.read_text() if p.exists() else ""
        p.write_text(text[1:] + old if text.startswith("^") else old + text)
    fx.git(Path(wt), "add", "-A")
    fx.git(Path(wt), "commit", "-qm", "build")


def _check(fx, repo, role, jid):
    return fx.ctl(repo, "scope-check", "--role", role, "--job", jid, check=False)


def test_settings_allow_one_to_four(fx):
    repo = toy_project(fx)
    path = repo / "factory" / "config.json"
    good = read_json(path)
    for bad in (0, 5, True, "2"):
        write_json(path, dict(good, run=dict(good["run"], parallel_jobs=bad)))
        assert "parallel_jobs" in refused(fx, repo, "check"), bad
    write_json(path, dict(good, run=dict(good["run"], parallel_jobs=4)))
    fx.ctl(repo, "check")


def test_concurrent_writers_lose_nothing(fx):
    repo = _two(fx)
    ctl = str(repo / "factory" / "factoryctl.py")
    fx.ctl(repo, "set", 'run={"status":"running","started":"2026-01-01T00:00:00+00:00"}')
    procs = [subprocess.Popen([sys.executable, "-I", ctl, *args], cwd=repo, env=fx.env, stdout=subprocess.DEVNULL,
                              stderr=subprocess.PIPE)
             for n in range(12)
             for args in (("set", "run.jobs_done+=1"), ("event", JOB if n % 2 else OTHER, "--kind", "note", "--reason",
                                                        f"n{n}"),
                          ("record", JOB if n % 2 else OTHER, "spec.md"))]
    failures = [p.stderr.read() for p in procs if p.wait() != 0]
    assert not failures, failures[:3]
    assert board(repo)["run"]["jobs_done"] == 12
    assert len([e for e in events(repo) if e["kind"] == "note"]) == 12


def test_neighbours_work_is_not_a_violation(fx):
    repo = _two(fx)
    fx.ctl(repo, "snapshot", "--role", "spec-writer", "--job", JOB)
    # meanwhile the other job's spec-writer, orchestrator and builder all go about their business
    fx.ctl(repo, "snapshot", "--role", "spec-writer", "--job", OTHER)
    (repo / "factory" / "jobs" / OTHER / "spec.md").write_text("# other\n## Intent\nx\n")
    assert _check(fx, repo, "spec-writer", OTHER).returncode == 0
    _build(fx, repo, OTHER, {"textkit.py": "\n# other\n"})
    (repo / "factory" / "jobs" / OTHER / "answers.md").write_text("answers\n")
    fx.ctl(repo, "record", OTHER, "answers.md")
    fx.ctl(repo, "snapshot", "--role", "builder", "--job", OTHER)
    (repo / "factory" / "jobs" / OTHER / "build.md").write_text("still writing\n")
    (repo / "factory" / "jobs" / JOB / "spec.md").write_text("# mine\n")
    r = _check(fx, repo, "spec-writer", JOB)
    assert r.returncode == 0, r.stdout


def test_a_stray_write_into_another_job_is_caught(fx):
    for target in ("round-1/code.md", "decision.md", "spec.md", "verify.md"):
        repo = _two(fx) if target == "round-1/code.md" else repo
        fx.ctl(repo, "snapshot", "--role", "spec-writer", "--job", JOB)
        path = repo / "factory" / "jobs" / OTHER / target
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(f"VERDICT: PASS forged {target}\n")
        r = _check(fx, repo, "spec-writer", JOB)
        assert r.returncode == 1 and target in r.stdout, (target, r.stdout)
        path.unlink()
        fx.ctl(repo, "transition", JOB, "needs-human", "--reason", "SCOPE VIOLATION: x")
        fx.ctl(repo, "transition", JOB, "spec", "--reason", "again")
    assert "only the orchestrator" in refused(fx, repo, "record", OTHER, "decision.md")
    assert "only the orchestrator" in refused(fx, repo, "record", OTHER, "../001-slugify/spec.md")


def test_an_edit_of_the_board_is_caught_even_if_a_neighbour_writes_over_it(fx):
    repo = _two(fx)
    fx.ctl(repo, "snapshot", "--role", "spec-writer", "--job", JOB)
    data = board(repo)
    data["jobs"][0]["decision"] = "APPROVE"
    write_json(repo / "factory" / "board.json", data)
    fx.ctl(repo, "event", OTHER, "--kind", "note", "--reason", "n")
    fx.ctl(repo, "set", f"jobs.{OTHER}.assumptions=1")  # rewrites the board, edit included
    r = _check(fx, repo, "spec-writer", JOB)
    assert r.returncode == 1 and "outside factoryctl" in r.stdout, r.stdout


def test_a_neighbours_branch_may_move_only_by_its_builder(fx):
    repo = _two(fx)
    _build(fx, repo, OTHER, {"textkit.py": "\n# other\n"})
    fx.ctl(repo, "snapshot", "--role", "spec-writer", "--job", JOB)
    stray = fx.git(repo, "commit-tree", "main^{tree}", "-p", "main", "-m", "stray")
    fx.git(repo, "update-ref", f"refs/heads/factory/{OTHER}", stray)
    r = _check(fx, repo, "spec-writer", JOB)
    assert r.returncode == 1 and OTHER in r.stdout, r.stdout


def test_the_default_branch_moving_is_still_caught(fx):
    repo = _two(fx)
    fx.ctl(repo, "snapshot", "--role", "spec-writer", "--job", JOB)
    (repo / "textkit.py").write_text("# gone\n")
    fx.git(repo, "commit", "-qam", "sneaky")
    assert _check(fx, repo, "spec-writer", JOB).returncode == 1


def test_numbers_and_items_are_not_shared(fx):
    repo = _two(fx)
    assert "number 002 is taken" in refused(fx, repo, "job-new", "002-again", "--title", "t")
    assert "already has a job" in refused(fx, repo, "job-new", "003-again", "--title", "t", "--item", "B1")


def test_batch_picks_what_may_run_together(fx):
    repo = toy_project(fx)
    _items(fx, repo, "- [ ] B2 two", "- [ ] B3 three (depends: B1)", "- [ ] B4 four [critical]", "- [ ] B5 five")
    ids = lambda n: [ln.split()[0] for ln in fx.ctl(repo, "ready", "--batch", str(n)).stdout.splitlines()]
    assert ids(4) == ["B4"], "with parallel_jobs 1, one at a time"
    _parallel(fx, repo, 3)
    assert ids(4) == ["B4", "B1", "B2"] and ids(2) == ["B4", "B1"]
    (repo / "docs" / "domain").mkdir(parents=True)
    (repo / "docs" / "domain" / "l1-context.md").write_text("# L1\n")
    (repo / "factory" / "backlog.md").write_text("# Backlog\n- [ ] B1 a [ctx:x]\n- [ ] B2 b [ctx:x]\n"
                                                 "- [ ] B3 c [ctx:y]\n- [ ] B4 d\n- [ ] B5 e [ctx:_platform]\n")
    assert ids(3) == ["B1", "B3"], "one per context; untagged and platform items wait to run alone"
    (repo / "factory" / "backlog.md").write_text("# Backlog\n- [ ] B4 d\n- [ ] B1 a [ctx:x]\n")
    assert ids(3) == ["B4"]


def _approved(fx, repo, jid, files):
    _build(fx, repo, jid, files)
    fx.ctl(repo, "transition", jid, "verify", "--reason", "built")
    fx.ctl(repo, "verify", jid, "--test", TEST_COMMAND)
    fx.ctl(repo, "transition", jid, "review", "--reason", "VERIFY: PASS")
    review_files(repo, 1, {"security": ("PASS", 0), "code": ("PASS", 0)}, jid=jid)
    fx.ctl(repo, "round", jid)
    fx.ctl(repo, "transition", jid, "triage", "--reason", "round 1")
    fx.ctl(repo, "transition", jid, "decision", "--reason", "CLEAN")
    fx.ctl(repo, "set", f"jobs.{jid}.decision=APPROVE")


def _merge(fx, repo, jid):
    fx.git(repo, "merge", "-q", "--no-ff", "-m", f"merge {jid}", f"factory/{jid}")


def _first_merged(fx, second):
    """Two approved jobs; the first has merged, so the second's evidence is stale."""
    repo = _two(fx)
    _approved(fx, repo, JOB, {"textkit.py": "\n\n# first\n"})
    _approved(fx, repo, OTHER, second)
    _merge(fx, repo, JOB)
    fx.ctl(repo, "transition", JOB, "done", "--reason", "merged")
    assert "gained code" in fx.ctl(repo, "fresh", OTHER, check=False).stdout
    return repo


def _reverify_and_merge(fx, repo, review=False):
    assert job(repo, OTHER)["stage"] == "verify" and job(repo, OTHER)["decision"] is None
    fx.ctl(repo, "verify", OTHER, "--test", TEST_COMMAND)
    if review:
        fx.ctl(repo, "transition", OTHER, "review", "--reason", "VERIFY: PASS")
        review_files(repo, 2, {"security": ("PASS", 0), "code": ("PASS", 0)}, jid=OTHER)
        fx.ctl(repo, "round", OTHER)
        fx.ctl(repo, "transition", OTHER, "triage", "--reason", "round 2")
    fx.ctl(repo, "transition", OTHER, "decision", "--reason", "verified again")
    refused(fx, repo, "transition", OTHER, "done", "--reason", "the old approval does not carry over")
    fx.ctl(repo, "set", f"jobs.{OTHER}.decision=APPROVE")
    _merge(fx, repo, OTHER)
    fx.ctl(repo, "transition", OTHER, "done", "--reason", "merged")


def test_refresh_without_overlap_needs_verify_and_approver(fx):
    repo = _first_merged(fx, {"other.py": "x = 1\n"})
    out = fx.ctl(repo, "refresh", OTHER).stdout
    assert "NEXT: verify, then the approver" in out, out
    _reverify_and_merge(fx, repo)
    assert job(repo, OTHER)["refreshes"] == 1


def test_refresh_with_overlap_needs_a_new_review(fx):
    repo = _first_merged(fx, {"textkit.py": "^# second\n"})
    out = fx.ctl(repo, "refresh", OTHER).stdout
    assert "a new review round" in out and "textkit.py" in out, out
    _reverify_and_merge(fx, repo, review=True)


def test_refresh_with_a_conflict_parks(fx):
    repo = _first_merged(fx, {"textkit.py": "\n\n# second\n"})
    head = fx.git(repo, "rev-parse", f"factory/{OTHER}")
    out = fx.ctl(repo, "refresh", OTHER).stdout
    assert "NEXT: park VERIFY FAIL: conflicts with main: textkit.py" in out, out
    assert job(repo, OTHER)["stage"] == "decision" and fx.git(repo, "rev-parse", f"factory/{OTHER}") == head


def test_done_refuses_a_merge_onto_unverified_code(fx):
    repo = _two(fx)
    _approved(fx, repo, JOB, {"textkit.py": "\n\n# first\n"})
    _approved(fx, repo, OTHER, {"other.py": "x = 1\n"})
    _merge(fx, repo, JOB)
    fx.ctl(repo, "transition", JOB, "done", "--reason", "merged")
    _merge(fx, repo, OTHER)
    assert "never verified with" in refused(fx, repo, "transition", OTHER, "done", "--reason", "merged")


def test_recover_sees_every_job_in_flight(fx):
    repo = _two(fx)
    fx.ctl(repo, "set", 'run={"status":"running","started":"2026-01-01T00:00:00+00:00","active":["B1","B2"]}')
    r = fx.ctl(repo, "recover", OTHER, check=False)
    assert "AMBIGUOUS" in r.stdout and "run is marked running" in r.stdout, r.stdout


def test_a_refresh_retires_the_old_decision(fx):
    repo = _first_merged(fx, {"other.py": "x = 1\n"})
    decision = repo / "factory" / "jobs" / OTHER / "decision.md"
    decision.write_text("APPROVE\n")
    fx.ctl(repo, "refresh", OTHER)
    assert not decision.exists(), "an approver that writes nothing must not be masked by the old verdict"
    fx.ctl(repo, "verify", OTHER, "--test", TEST_COMMAND)
    fx.ctl(repo, "transition", OTHER, "decision", "--reason", "verified again")
    out = fx.ctl(repo, "recover", OTHER, "--confirmed").stdout
    assert "spawn the approver" in out, out


def test_a_leftover_snapshot_excuses_nothing(fx):
    repo = _two(fx)
    _build(fx, repo, OTHER, {"textkit.py": "\n# other\n"})
    fx.ctl(repo, "snapshot", "--role", "builder", "--job", OTHER)  # the builder crashed: never checked
    fx.ctl(repo, "transition", OTHER, "needs-human", "--reason", "AGENT FAILURE: crashed")
    fx.ctl(repo, "transition", OTHER, "spec", "--reason", "again")
    fx.ctl(repo, "snapshot", "--role", "spec-writer", "--job", JOB)
    stray = fx.git(repo, "commit-tree", "main^{tree}", "-p", "main", "-m", "stray")
    fx.git(repo, "update-ref", f"refs/heads/factory/{OTHER}", stray)
    r = _check(fx, repo, "spec-writer", JOB)
    assert r.returncode == 1 and OTHER in r.stdout, r.stdout


def test_two_jobs_by_pull_request_carry_no_state(fx):
    from helpers import Fixture
    from scenarios.test_delivery import _setup
    for how in ("merge", "squash"):
        sub = Fixture(f"{fx.name}-{how}", fx.options)
        repo, origin, fake = _setup(sub, {"merge": how})
        path = repo / "factory" / "config.json"
        cfg = read_json(path)
        cfg["run"]["parallel_jobs"] = 2
        write_json(path, cfg)
        _items(sub, repo, "- [ ] B2 other thing")
        sub.git(repo, "commit", "-qam", "factory: parallel")
        sub.git(repo, "push", "-q", "origin", "main")
        _new(sub, repo, JOB, "B1")
        _new(sub, repo, OTHER, "B2")
        sub.git(repo, "add", "factory")
        sub.git(repo, "commit", "-qm", "factory: start wave")
        _approved(sub, repo, JOB, {"textkit.py": "\n\n# first\n"})
        _approved(sub, repo, OTHER, {"other.py": "x = 1\n"})
        sub.ctl(repo, "deliver", JOB)
        assert "NEXT: done" in sub.ctl(repo, "deliver", JOB).stdout
        sub.ctl(repo, "transition", JOB, "done", "--reason", "merged")
        sub.git(repo, "add", "factory")
        sub.git(repo, "commit", "-qm", "factory: record job")
        assert "NEXT: reverify" in sub.ctl(repo, "deliver", OTHER).stdout
        assert "the approver" in sub.ctl(repo, "refresh", OTHER).stdout
        sub.ctl(repo, "verify", OTHER, "--test", TEST_COMMAND)
        sub.ctl(repo, "transition", OTHER, "decision", "--reason", "verified again")
        sub.ctl(repo, "set", f"jobs.{OTHER}.decision=APPROVE")
        assert "NEXT: wait" in sub.ctl(repo, "deliver", OTHER).stdout
        travelling = sub.git(origin, "diff", "--name-only", f"main...factory/{OTHER}")
        assert travelling == "other.py", travelling
        assert "NEXT: done" in sub.ctl(repo, "deliver", OTHER).stdout, how
        sub.ctl(repo, "transition", OTHER, "done", "--reason", "merged")
        sub.cleanup()
