"""Autopilot: focus policies, the deputy's limits and the driver. tests/fake_claude.py stands in for `claude`."""
import json
import os
import sys

from helpers import read_json, write_json
from helpers.fixture import FACTORY_TEMPLATES, REPO, Fixture
from helpers.jobs import JOB, board, build_commit, events, job, refused, review_files, to_verified
from helpers.projects import TEST_COMMAND, toy_project
from helpers.server import load_module

FOCUSES = ("demo", "mvp", "hardened-mvp", "production")


def configure(repo, focus=None, autopilot=False):
    path = repo / "factory" / "config.json"
    cfg = read_json(path)
    cfg["focus"] = focus
    cfg["autopilot"] = {"enabled": autopilot}
    write_json(path, cfg)


def mandate(repo, budget="50", extra=""):
    (repo / "docs").mkdir(exist_ok=True)
    (repo / "docs" / "mandate.md").write_text(f"# Mandate\nBudget (USD): {budget}\n\n## Goal\nA slug library.\n{extra}")


def test_focus_is_unset_by_default_and_validated(fx):
    repo = toy_project(fx)
    fc = load_module(FACTORY_TEMPLATES, "factoryctl.py")
    assert fc.DEFAULT_CONFIG["focus"] is None and fc.DEFAULT_CONFIG["autopilot"] == {"enabled": False}
    for focus in FOCUSES:
        configure(repo, focus)
        fx.ctl(repo, "check")
    configure(repo, "prod")
    r = fx.ctl(repo, "check", check=False)
    assert r.returncode == 1 and "focus: must be null or one of" in r.stderr


def test_migrate_adds_the_new_settings(fx):
    repo = toy_project(fx)
    path = repo / "factory" / "config.json"
    cfg = read_json(path)
    del cfg["focus"], cfg["autopilot"]
    write_json(path, cfg)
    fx.ctl(repo, "migrate", "--apply")
    assert read_json(path)["focus"] is None and read_json(path)["autopilot"] == {"enabled": False}


def test_doctor_says_why_autopilot_cannot_start(fx):
    repo = toy_project(fx)
    assert "autopilot" not in fx.ctl(repo, "doctor").stdout
    configure(repo, None, autopilot=True)
    out = fx.ctl(repo, "doctor", check=False).stdout
    assert "no focus is set" in out and "docs/mandate.md is missing" in out
    configure(repo, "mvp", autopilot=True)
    for budget in ("<50>", "0", "lots"):
        mandate(repo, budget)
        assert "Budget (USD)" in fx.ctl(repo, "doctor", check=False).stdout, budget
    mandate(repo)
    (repo / "factory" / "autopilot.py").write_text("")
    assert "autopilot: focus mvp" in fx.ctl(repo, "doctor").stdout


# ---------------------------------------------------------------- the deputy's limits

def test_policy_by_focus_and_reason(fx):
    fc = load_module(FACTORY_TEMPLATES, "factoryctl.py")
    may = lambda focus, reason, action, blockers=(): fc.deputy_refusal(focus, reason, action, blockers) is None
    for focus in ("demo", "mvp", "hardened-mvp"):
        for action in ("approve", "rework"):
            assert may(focus, "ESCALATE: two readings of AC2", action), (focus, action)
        for code in ("VERIFY FAIL", "CI FAIL", "AGENT FAILURE"):
            assert may(focus, f"{code}: x", "rework") and not may(focus, f"{code}: x", "approve")
    criterion = "DECISION: criterion change proposed: AC1"
    assert may("demo", criterion, "rework") and may("mvp", criterion, "rework")
    assert not may("hardened-mvp", criterion, "rework")
    # always the human's
    for focus in FOCUSES:
        for code in ("SIGN-OFF", "SCOPE VIOLATION", "MERGE BLOCKED", "NEEDS PR", "NO TEST COMMAND", "NOISE"):
            assert not may(focus, f"{code}: x", "approve") and not may(focus, f"{code}: x", "rework"), (focus, code)
        assert not may(focus, "ESCALATE: Sign-off needed: AC1", "approve")
        assert not may(focus, "ESCALATE: x", "approve", ["destructive data change in db.py"])
        for action in ("signoff", "promote", "release", "deploy", "cancel"):
            assert not may(focus, "ESCALATE: x", action), (focus, action)
    assert not may("production", "ESCALATE: x", "rework") and not may(None, "ESCALATE: x", "rework")


def parked_job(fx, focus="mvp", reason="ESCALATE: two readings of AC2", spec="# T\n## Acceptance criteria\nAC1: x\n",
               files=None, reviewed=True):
    """A built, verified and (unless told not to) reviewed job, parked, in an autopilot project."""
    repo = toy_project(fx)
    configure(repo, focus, autopilot=True)
    mandate(repo)
    fx.git(repo, "add", "-A")
    fx.git(repo, "commit", "-qm", "factory: autopilot")
    write_spec = lambda r: (r / "factory" / "jobs" / JOB / "spec.md").write_text(spec)
    to_verified(fx, repo, spec=write_spec)
    (repo / "factory" / "jobs" / JOB / "build.md").write_text("AC1: tests pass\n")
    if files:
        build_commit(fx, repo, files)
        fx.ctl(repo, "verify", JOB, "--test", TEST_COMMAND)
    if reviewed:
        fx.ctl(repo, "transition", JOB, "review", "--reason", "verified")
        pending = [r for r, v in job(repo)["reviews"]["1"].items() if v == "pending" and r != "triage"]
        review_files(repo, 1, {r: ("PASS", 0) for r in pending})
        fx.ctl(repo, "round", JOB)
    fx.ctl(repo, "transition", JOB, "needs-human", "--reason", reason)
    return repo


def queue(repo, kind="approve", by="deputy", aid="d1"):
    rec = {"id": aid, "at": "2026-01-01T00:00:00+00:00", "type": kind, "job": JOB, "answers": {}, "note": "n"}
    if by:
        rec["by"] = by
    with open(repo / "factory" / "actions.jsonl", "a") as f:
        f.write(json.dumps(rec) + "\n")


def approve_as(who):
    return ("set", f"jobs.{JOB}.decision=APPROVE ({who})")


def test_a_deputy_decision_is_never_logged_as_the_humans(fx):
    repo = parked_job(fx)
    assert "queued no approval" in refused(fx, repo, *approve_as("deputy"))
    queue(repo)
    assert "record APPROVE (deputy)" in refused(fx, repo, *approve_as("human"))
    refused(fx, repo, "transition", JOB, "build", "--reason", "x", "--actor", "deputy")
    fx.ctl(repo, *approve_as("deputy"))
    fx.git(repo, "merge", "-q", "--no-ff", "--no-edit", f"factory/{JOB}")
    # the orchestrator passes --actor human, as apply.md did before: the record wins
    fx.ctl(repo, "transition", JOB, "done", "--reason", "applied", "--action-id", "d1", "--actor", "human")
    assert events(repo)[-1]["actor"] == "deputy"


def test_the_must_reach_list_holds_against_the_deputy_and_the_approver(fx):
    for spec, files in (("## Acceptance criteria\nAC1: legal agrees [sign-off]\n", None),
                        ("Needs human: spending\n## Acceptance criteria\nAC1: x\n", None),
                        ("## Acceptance criteria\nAC1: x\n", {"db.py": 'SQL = "DROP TABLE users"\n'}),
                        ("## Acceptance criteria\nAC1: x\n", {"conf.py": 'KEY = "AKIA' + "A" * 16 + '"\n'})):
        fx2 = Fixture("autopilot-reach", fx.options)
        repo = parked_job(fx2, focus="demo", spec="# T\n" + spec, files=files)
        queue(repo)
        assert "may not approve" in refused(fx2, repo, *approve_as("deputy")), spec
        assert "only the human may approve" in refused(fx2, repo, "set", f"jobs.{JOB}.decision=APPROVE"), spec
        fx2.cleanup()


def test_production_and_autopilot_off_apply_no_deputy_action(fx):
    repo = parked_job(fx, focus="production")
    queue(repo)
    assert "only recommends" in refused(fx, repo, *approve_as("deputy"))
    refused(fx, repo, "transition", JOB, "build", "--reason", "x", "--action-id", "d1")
    configure(repo, "demo", autopilot=False)
    assert "autopilot" in refused(fx, repo, "transition", JOB, "build", "--reason", "x", "--action-id", "d1")


def test_an_unattended_session_cannot_speak_for_the_human(fx):
    repo = parked_job(fx)
    fx.env["FACTORY_UNATTENDED"] = "1"
    assert "nobody is at the keyboard" in refused(fx, repo, *approve_as("human"))
    refused(fx, repo, "transition", JOB, "build", "--reason", "x", "--actor", "human")
    queue(repo, by=None, aid="h1")  # a dashboard click
    fx.ctl(repo, *approve_as("human"))


# ---------------------------------------------------------------- focus

def reviewers_for(fx, focus, track="full", files=None, extra=None):
    repo = toy_project(fx)
    configure(repo, focus)
    fx.git(repo, "add", "-A")
    fx.git(repo, "commit", "-qm", "factory: focus", "--allow-empty")
    to_verified(fx, repo, track=track, extra=extra)
    if files:
        build_commit(fx, repo, files)
        fx.ctl(repo, "verify", JOB, "--test", TEST_COMMAND)
    fx.ctl(repo, "transition", JOB, "review", "--reason", "verified")
    return {r for r, v in job(repo)["reviews"]["1"].items() if v == "pending" and r != "triage"}


def test_the_focus_picks_the_reviewers(fx):
    api = {"api.py": "def handle(request):\n    return request.params\n"}
    for focus, track, files, extra, expected in (
            (None, "full", None, None, {"security", "ux", "ui", "code"}),
            (None, "quick", None, None, {"security", "code"}),
            ("demo", "full", api, None, {"code"}),
            ("mvp", "quick", None, None, {"code"}),
            ("mvp", "quick", api, None, {"security", "code"}),
            ("mvp", "full", None, None, {"ux", "code"}),
            ("hardened-mvp", "quick", None, None, {"security", "code"}),
            ("hardened-mvp", "full", None, None, {"security", "ux", "ui", "code"}),
            ("production", "quick", None, None, {"security", "ux", "ui", "code"}),
            ("production", "full", None, [f'jobs.{JOB}.skip_reviewers=["ui"]'], {"security", "ux", "ui", "code"})):
        fx2 = Fixture("autopilot-reviewers", fx.options)
        got = reviewers_for(fx2, focus, track, files, extra)
        assert got == expected, (focus, track, files and list(files), got)
        fx2.cleanup()


def test_focus_rules_reach_agents_only_when_set(fx):
    repo = toy_project(fx)
    say = lambda role: fx.ctl(repo, "focus", "--role", role).stdout
    assert say("spec-writer") == "FOCUS: none\n"
    for focus in FOCUSES:
        configure(repo, focus)
        for role in ("planner", "spec-writer", "triager", "approver", "reviewers"):
            assert say(role).startswith(f"FOCUS: {focus}."), (focus, role)
        assert "Needs human:" in say("spec-writer")
    configure(repo, "demo")
    assert "Do not turn hardening" in say("spec-writer") and "mandate" not in say("spec-writer")
    mandate(repo)
    assert "docs/mandate.md" in say("approver")


def test_what_focus_left_out_is_listed_for_hardening(fx):
    repo = toy_project(fx)
    folder = repo / "factory" / "jobs" / JOB
    to_verified(fx, repo, spec=lambda r: (folder / "spec.md").write_text(
        "# T\n## Acceptance criteria\nAC1: x\n## Deferred by focus\n- rate limit on slugify\n"))
    (folder / "round-1").mkdir()
    (folder / "round-1" / "triage.md").write_text(
        "TRIAGE: CLEAN\n| reviewer | file:line | severity | route | reason |\n"
        "| code | textkit.py:3 | low | defer | focus: not seen in the demo |\n"
        "| code | textkit.py:9 | low | defer | predates this change |\n")
    out = fx.ctl(repo, "followups", JOB).stdout
    assert "HARDEN spec.md: rate limit on slugify" in out and "textkit.py:3" in out and "textkit.py:9" not in out


# ---------------------------------------------------------------- the driver

def answer(choice="approve", **over):
    return dict({"choice": choice, "reason": "it meets the goal", "note": "", "confidence": "high",
                 "reversibility": "reversible", "mandate_line": "A slug library.", "must_reach_human": False}, **over)


def autopilot(fx, focus="mvp", deputy=(None,), steps=("apply", "finish"), budget="50", **kw):
    repo = parked_job(fx, focus=focus, **kw)
    mandate(repo, budget)
    fx.git(repo, "add", "-A")
    fx.git(repo, "commit", "-qm", "factory: parked", "--allow-empty")
    fake = fx.root / "fake"
    fake.mkdir()
    write_json(fake / "plan.json", {"steps": list(steps)})
    write_json(fake / "deputy.json", list(deputy))
    shim = fake / "claude"
    shim.write_text(f'#!/bin/sh\nexec "{sys.executable}" "{REPO / "tests" / "fake_claude.py"}" "$@"\n')
    shim.chmod(0o755)
    for name in ("CI", "GITHUB_ACTIONS", "ANTHROPIC_AUTH_TOKEN", "CLAUDE_CODE_OAUTH_TOKEN"):
        fx.env.pop(name, None)
    fx.env.update(PATH=f"{fake}{os.pathsep}{fx.env['PATH']}", FAKE_CLAUDE=str(fake), ANTHROPIC_API_KEY="shell-key",
                  FACTORY_AUTOPILOT_BUSY_SECONDS="0")
    return repo, fake


def drive(fx, repo):
    r = fx.run([sys.executable, str(repo / "factory" / "autopilot.py"), "--plugin-dir", str(REPO)], cwd=repo,
               check=False, timeout=200)
    lines = r.stdout.strip().splitlines()
    assert lines and lines[-1].startswith("{"), r.stdout + r.stderr
    return r.returncode, json.loads(lines[-1])


def calls(fake, name="deputy-calls.jsonl"):
    path = fake / name
    return [json.loads(ln) for ln in path.read_text().splitlines()] if path.exists() else []


def queued(repo):
    path = repo / "factory" / "actions.jsonl"
    return [json.loads(ln) for ln in path.read_text().splitlines()] if path.exists() else []


def test_the_deputy_decides_and_the_job_ends(fx):
    repo, fake = autopilot(fx, deputy=[answer()])
    code, report = drive(fx, repo)
    assert code == 0 and report["done"] == [JOB] and report["waiting_for_you"] == {}, report
    assert queued(repo)[0]["by"] == "deputy" and events(repo)[-1].get("actor") in ("deputy", None)
    assert any(e.get("actor") == "deputy" and e.get("to") == "done" for e in events(repo))
    assert not any(e.get("actor") == "human" for e in events(repo))
    call = calls(fake)[0]
    argv = call["argv"]
    assert argv[argv.index("--tools") + 1] == "Read,Grep,Glob" and "--strict-mcp-config" in argv
    assert "bypassPermissions" not in argv and call["env"] == [], "no key reaches the deputy on a subscription"
    assert report["spent_usd"] == 1.75, report  # one call at 0.5 and one run at 1.25


def test_what_the_deputy_may_not_decide_stays_yours(fx):
    cases = (("mvp", [answer("escalate")], {}),
             ("mvp", [answer(must_reach_human=True)], {}),
             ("mvp", [answer(mandate_line="")], {}),
             ("mvp", [answer(mandate_line="something it made up")], {}),
             ("mvp", [answer(confidence="low")], {}),
             ("mvp", [answer(reversibility="irreversible")], {}),
             ("hardened-mvp", [answer(reversibility="hard")], {}),
             ("demo", [answer()], {"reason": "MERGE BLOCKED: refused"}),
             ("demo", [answer()], {"reason": "ESCALATE: Sign-off needed: AC1"}))
    for focus, deputy, kw in cases:
        fx2 = Fixture("autopilot-yours", fx.options)
        repo, fake = autopilot(fx2, focus=focus, deputy=deputy, **kw)
        code, report = drive(fx2, repo)
        assert code == 0 and JOB in report["waiting_for_you"] and not queued(repo), (focus, deputy, kw, report)
        assert len(calls(fake)) == (0 if kw else 1), (deputy, kw)
        drive(fx2, repo)
        assert len(calls(fake)) == (0 if kw else 1), "it is not paid to look at the same thing again"
        fx2.cleanup()


def test_without_a_mandate_line_the_deputy_may_only_send_it_back(fx):
    repo, _ = autopilot(fx, deputy=[answer("rework", mandate_line="", note="use one reading")], steps=["finish"])
    drive(fx, repo)
    assert [r["type"] for r in queued(repo)] == ["rework"]


def test_production_recommends_and_applies_nothing(fx):
    repo, fake = autopilot(fx, focus="production", deputy=[answer()])
    code, report = drive(fx, repo)
    assert code == 0 and JOB in report["waiting_for_you"] and not queued(repo), report
    assert "approve:" in (repo / "factory" / "autopilot-advice.md").read_text()
    assert not calls(fake, "calls.jsonl"), "no run: nothing can move without you"


def test_malformed_answers_get_two_attempts(fx):
    repo, fake = autopilot(fx, deputy=[None, {"choice": "merge it"}, answer()])
    code, report = drive(fx, repo)
    assert len(calls(fake)) == 2 and "unreadable" in report["waiting_for_you"][JOB] and not queued(repo), report


def test_two_attempts_per_job_then_it_is_yours(fx):
    repo, fake = autopilot(fx, deputy=[answer("rework", note="again")])
    code, report = drive(fx, repo)  # every rework parks again with a new reason
    assert len(calls(fake)) == 2 and JOB in report["waiting_for_you"], report


def test_a_cycle_that_changes_nothing_stops(fx):
    repo, _ = autopilot(fx, deputy=[answer()], steps=["finish"])  # the run never applies the action
    code, report = drive(fx, repo)
    assert code == 1 and report["reason"] == "a whole cycle changed nothing" and report["runs"] == 1, report


def test_the_budget_is_a_total(fx):
    repo, fake = autopilot(fx, deputy=[answer()], budget="2", steps=["finish"])
    code, report = drive(fx, repo)
    argv = calls(fake, "calls.jsonl")[0]["argv"]
    assert argv[argv.index("--max-budget-usd") + 1] == "1.5", "a run gets no more than what is left"
    assert report["spent_usd"] <= 2 + 0.75
    code, report = drive(fx, repo)
    assert len(calls(fake, "calls.jsonl")) == 1 and "budget is spent" in report["reason"], report


def test_autopilot_does_not_start_unless_it_is_set_up(fx):
    repo, fake = autopilot(fx, deputy=[answer()])
    configure(repo, None, autopilot=True)
    assert drive(fx, repo)[0] == 2
    configure(repo, "mvp", autopilot=False)
    code, report = drive(fx, repo)
    assert code == 2 and "autopilot.enabled is off" in report["reason"] and not calls(fake)


def test_a_plan_gate_is_the_deputys_outside_production(fx):
    for focus, moved in (("mvp", True), ("production", False)):
        fx2 = Fixture("autopilot-gate", fx.options)
        repo, fake = autopilot(fx2, focus=focus, deputy=[answer()])
        fx2.ctl(repo, "transition", JOB, "cancelled", "--reason", "only the plan")
        fx2.ctl(repo, "set", 'plan={"mode":"product","pass":3,"status":"awaiting-approval"}')
        code, report = drive(fx2, repo)
        plan = board(repo)["plan"]
        assert (plan["status"] == "done") is moved, (focus, report)
        assert bool(queued(repo)) is moved and ("plan" in report["waiting_for_you"]) is not moved
        if moved:
            assert "plan --unattended" in calls(fake, "calls.jsonl")[0]["argv"][1]
        fx2.cleanup()


def test_nobody_at_the_keyboard_moves_a_plan_without_an_approval(fx):
    repo = parked_job(fx)
    fx.ctl(repo, "set", 'plan={"mode":"product","pass":1,"status":"awaiting-approval"}')
    fx.env["FACTORY_UNATTENDED"] = "1"
    for move in ("plan.pass=2", "plan.status=done", "plan.status=approved"):
        assert "not approved" in refused(fx, repo, "set", move), move
    with open(repo / "factory" / "actions.jsonl", "a") as f:
        f.write(json.dumps({"id": "p1", "type": "plan", "job": None, "pass": 1, "choice": "approve", "by": "deputy"}) + "\n")
    fx.ctl(repo, "set", "plan.pass=2")


def test_the_instructions_keep_the_deputy_apart(fx):
    skill = REPO / "skills" / "factory"
    apply_md, plan_md = (skill / "apply.md").read_text(), (skill / "plan.md").read_text()
    for needle in ("APPROVE (deputy)", "## Deputy amendments", "## Deputy rework", "--actor deputy"):
        assert needle in apply_md, needle
    assert "plan --unattended" in plan_md and "awaiting-approval" in plan_md
    assert "tools: Read, Glob, Grep\n" in (REPO / "agents" / "deputy.md").read_text()


def test_leaving_the_human_queue_unattended_takes_a_queued_decision(fx):
    repo = parked_job(fx, focus="production")
    fx.env["FACTORY_UNATTENDED"] = "1"
    for stage in ("build", "verify", "decision"):
        assert "no queued action" in refused(fx, repo, "transition", JOB, stage, "--reason", "x"), stage
    assert "stage decision only" in refused(fx, repo, "set", f"jobs.{JOB}.decision=APPROVE")
    refused(fx, repo, "cancel", JOB, "--reason", "x")
    queue(repo, kind="rework")  # the deputy's, which production never applies
    assert "only recommends" in refused(fx, repo, "transition", JOB, "build", "--reason", "x")
    queue(repo, kind="rework", by=None, aid="h1")
    fx.ctl(repo, "transition", JOB, "build", "--reason", "the human said so", "--action-id", "h1", "--actor", "human")


def test_without_autopilot_a_bad_action_line_changes_nothing(fx):
    repo = parked_job(fx)
    configure(repo, None, autopilot=False)
    (repo / "factory" / "actions.jsonl").write_text("not json\n")
    fx.ctl(repo, *approve_as("human"))
    fx.ctl(repo, "transition", JOB, "build", "--reason", "x", "--action-id", "z", "--actor", "human")


def test_an_unattended_session_never_tags_a_release(fx):
    repo = toy_project(fx)
    configure(repo, "demo", autopilot=True)
    path = repo / "factory" / "config.json"
    write_json(path, dict(read_json(path), release={"enabled": True, "version_command": None}))
    fx.env["FACTORY_UNATTENDED"] = "1"
    r = fx.ctl(repo, "release", "tag", "--confirmed", check=False)
    assert r.returncode == 1 and "always the human's" in r.stderr, r.stderr


def test_only_a_recorded_sign_off_counts(fx):
    fc = load_module(FACTORY_TEMPLATES, "factoryctl.py")
    spec = "# T\n## Acceptance criteria\nAC1: legal agrees [sign-off]\n## Human amendments (x)\n"
    for text, clear in (("rework AC1 again\n", False), ("AC1 is met: signed off on 2027-01-01\n", True)):
        fx2 = Fixture("autopilot-signoff", fx.options)
        repo = parked_job(fx2, spec=spec + text)
        blockers = fc.job_blockers(fc.Factory(repo / "factory"), board(repo), job(repo))
        assert (not blockers) is clear, (text, blockers)
        fx2.cleanup()


QUESTIONS = [{"id": 1, "text": "Which form?", "options": [{"key": "a", "label": "lower", "then": "rework"},
                                                        {"key": "b", "label": "as is", "then": "approve"}]}]


def test_the_deputy_answers_open_questions(fx):
    for reply, queued_types in ((answer("answer", answers={"1": "a"}), ["rework"]),
                                (answer("answer", answers={"1": "b"}), ["approve"]),
                                (answer("answer", answers={"1": "a"}, mandate_line=""), []),
                                (answer("answer", answers="a"), []),
                                (answer("answer"), [])):
        fx2 = Fixture("autopilot-questions", fx.options)
        repo, _ = autopilot(fx2, deputy=[reply], reason="DECISION: which form", steps=["finish"])
        write_json(repo / "factory" / "inbox.json", {"entries": [{"job": JOB, "reason": "DECISION", "questions": QUESTIONS}]})
        drive(fx2, repo)
        assert [r["type"] for r in queued(repo)] == queued_types, (reply, queued_types)
        fx2.cleanup()


def test_a_plan_sent_back_twice_is_yours(fx):
    repo, fake = autopilot(fx, deputy=[answer("rework", note="fewer epics")])
    fx.ctl(repo, "transition", JOB, "cancelled", "--reason", "only the plan")
    fx.ctl(repo, "set", 'plan={"mode":"product","pass":3,"status":"awaiting-approval"}')
    code, report = drive(fx, repo)
    assert code == 0 and len(calls(fake)) == 2 and "plan" in report["waiting_for_you"], report


def test_the_deputy_never_merges_unreviewed_work(fx):
    repo, fake = autopilot(fx, deputy=[answer("rework", note="have it reviewed")], reviewed=False, steps=["finish"])
    queue(repo)
    assert "no completed review round" in refused(fx, repo, *approve_as("deputy"))
    (repo / "factory" / "actions.jsonl").unlink()
    drive(fx, repo)
    assert [r["type"] for r in queued(repo)] == ["rework"], "sending it back is still open to the deputy"
    argv = calls(fake)[0]["argv"]
    assert json.loads(argv[argv.index("--json-schema") + 1])["properties"]["choice"]["enum"] == ["rework", "escalate"]
