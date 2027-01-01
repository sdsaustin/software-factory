"""Autopilot: focus policies, the deputy's limits and the driver. tests/fake_claude.py stands in for `claude`."""
import json

from helpers import read_json, write_json
from helpers.fixture import FACTORY_TEMPLATES, Fixture
from helpers.jobs import JOB, build_commit, events, job, refused, to_verified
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
               files=None):
    """A built and verified job, parked, in an autopilot project."""
    repo = toy_project(fx)
    configure(repo, focus, autopilot=True)
    mandate(repo)
    fx.git(repo, "add", "-A")
    fx.git(repo, "commit", "-qm", "factory: autopilot")
    write_spec = lambda r: (r / "factory" / "jobs" / JOB / "spec.md").write_text(spec)
    to_verified(fx, repo, spec=write_spec)
    if files:
        build_commit(fx, repo, files)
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
