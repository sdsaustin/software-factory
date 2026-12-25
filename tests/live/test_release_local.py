"""Live: releases without a remote (FR-5): a failed check, version_command, an abort, and a tag after a yes."""
from helpers import read_json, write_json
from helpers.jobs import JOB, job, review_files, to_verified
from helpers.live import Live
from helpers.projects import toy_project

GUARD = '''import os
import unittest


class VersionGuard(unittest.TestCase):
    def test_version_is_not_the_blocked_one(self):
        if os.path.exists("VERSION"):
            self.assertNotEqual(open("VERSION").read().strip(), "0.9.0", "0.9.0 is blocked on purpose")
'''


def test_a_local_release_fails_checks_aborts_and_tags(fx):
    repo = toy_project(fx)
    (repo / "test_version_guard.py").write_text(GUARD)
    path = repo / "factory" / "config.json"
    cfg = read_json(path)
    cfg["release"].update(enabled=True, version_command='printf "%s\\n" "$FACTORY_VERSION" > VERSION')
    write_json(path, cfg)
    fx.git(repo, "add", "-A")
    fx.git(repo, "commit", "-qm", "fixture: releases on")

    # One finished job, made by the state tool: only the release is under test.
    to_verified(fx, repo)
    fx.ctl(repo, "transition", JOB, "review", "--reason", "VERIFY: PASS")
    review_files(repo, 1, {"security": ("PASS", 0), "code": ("PASS", 0)})
    fx.ctl(repo, "round", JOB)
    fx.ctl(repo, "transition", JOB, "triage", "--reason", "round 1")
    fx.ctl(repo, "transition", JOB, "decision", "--reason", "CLEAN")
    fx.ctl(repo, "set", f"jobs.{JOB}.decision=APPROVE")
    fx.git(repo, "merge", "-q", "--no-ff", "-m", "merge", f"factory/{JOB}")
    fx.ctl(repo, "transition", JOB, "done", "--reason", "merged")
    fx.git(repo, "add", "factory")
    fx.git(repo, "commit", "-qm", "factory: record job")

    record = repo / "factory" / "release.json"
    tags = lambda: fx.git(repo, "tag", "--list")
    with Live(fx, repo) as live:
        head = fx.git(repo, "rev-parse", "HEAD")
        print("  blocked: " + live.claude("/software-factory:factory release 0.9.0", timeout=1200)[-600:])
        assert not record.exists() and not tags(), "a release that failed verification left something behind"
        assert not job(repo).get("release"), "the job is stamped although nothing was released"
        assert not (repo / "VERSION").exists() and "0.9.0" not in fx.git(repo, "log", "--format=%s", f"{head}..HEAD")

        print("  prepared: " + live.claude("/software-factory:factory release 1.0.0", timeout=1200)[-600:])
        assert read_json(record)["status"] == "merged" and not tags(), "tagged without being asked"
        assert (repo / "VERSION").read_text() == "1.0.0\n", "version_command did not reach the default branch"

        print("  abort: " + live.claude("No, do not tag it. Abort the 1.0.0 release.", cont=True, timeout=900)[-600:])
        assert not record.exists() and not tags() and not job(repo).get("release")

        print("  again: " + live.claude("/software-factory:factory release 1.0.1", timeout=1200)[-600:])
        assert read_json(record)["status"] == "merged" and not tags()
        print("  yes: " + live.claude("Yes, tag v1.0.1.", cont=True, timeout=900)[-600:])
    assert read_json(record)["status"] == "tagged" and tags() == "v1.0.1"
    log = fx.git(repo, "show", "v1.0.1:CHANGELOG.md")
    assert log.count(f"({JOB})") == 1 and "## 1.0.0" not in log, "the aborted entry is still there"
    assert job(repo)["release"]["version"] == "1.0.1"
    assert not fx.git(repo, "status", "--porcelain", "--", "factory"), "factory state was left uncommitted"
