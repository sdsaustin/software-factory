"""Release (FR-5): changelog, verification, merge and tag. Nothing here deploys anything."""
import json
import re

from helpers import read_json, write_json
from helpers.fixture import REPO
from helpers.jobs import JOB, board, job, refused, to_verified
from helpers.projects import TEST_COMMAND, toy_project
from scenarios.test_delivery import _approved, _calls, _setup

PREPARE = ("release", "prepare", "1.0.0", "--test", TEST_COMMAND)


def _enable(repo, **release):
    path = repo / "factory" / "config.json"
    cfg = read_json(path)
    cfg["release"] = dict({"enabled": True, "version_command": None}, **release)
    write_json(path, cfg)


def _save(fx, repo, message):
    fx.git(repo, "add", "factory")
    fx.git(repo, "commit", "-qm", message)


def _done(fx, **release):
    """A project in local mode with one merged job and releases on."""
    repo = toy_project(fx)
    _enable(repo, **release)
    _save(fx, repo, "factory: releases on")
    _approved(fx, repo)
    fx.git(repo, "merge", "-q", "--no-ff", "-m", "merge", f"factory/{JOB}")
    fx.ctl(repo, "transition", JOB, "done", "--reason", "merged")
    _save(fx, repo, "factory: record job")
    return repo


def _next(fx, repo):
    return fx.ctl(repo, "release", "deliver").stdout.strip().splitlines()[-1]


def _nothing_left(fx, repo):
    assert fx.git(repo, "tag", "--list") == ""
    assert fx.git(repo, "branch", "--list", "factory/release-*") == ""
    assert not (repo / "factory" / "release.json").exists() and not job(repo).get("release")


def test_off_by_default_and_bad_versions(fx):
    repo = toy_project(fx)
    assert "releases are off" in refused(fx, repo, *PREPARE)
    _enable(repo)
    for bad in ("v1.0.0", "1.0", "1.0.0; rm -rf ~", "01.0.0", "--x"):
        assert fx.ctl(repo, "release", "prepare", bad, "--test", "true", check=False).returncode != 0, bad
    assert "nothing to release" in refused(fx, repo, *PREPARE)
    assert "no release yet" in fx.ctl(repo, "release", "status").stdout


def test_a_release_is_verified_merged_and_tagged_after_a_yes(fx):
    repo = _done(fx)
    assert "test command" in refused(fx, repo, "release", "prepare", "1.0.0")
    out = fx.ctl(repo, *PREPARE).stdout
    assert out.startswith("PREPARED 1.0.0 ") and f"({JOB})" in out
    commit = out.split()[2]
    assert not (repo / "CHANGELOG.md").exists(), "nothing lands before deliver"
    assert "unfinished" in refused(fx, repo, "release", "prepare", "1.0.1", "--test", "true")
    assert "no merged release" in refused(fx, repo, "release", "tag", "--confirmed")
    assert _next(fx, repo) == "NEXT: tag"
    assert _next(fx, repo) == "NEXT: tag", "a second call merges nothing more"
    assert "ask the human" in refused(fx, repo, "release", "tag")
    assert fx.git(repo, "tag", "--list") == ""
    assert "(not pushed)" in fx.ctl(repo, "release", "tag", "--confirmed").stdout
    assert fx.git(repo, "cat-file", "-t", "v1.0.0") == "tag"
    assert fx.git(repo, "diff", "--name-only", commit, "v1.0.0^{}", "--", ".", ":!factory") == ""
    log = (repo / "CHANGELOG.md").read_text()
    section = fx.ctl(repo, "release", "changelog", "1.0.0").stdout
    assert log == "# Changelog\n\n" + section and log.count("## 1.0.0") == 1
    copy = fx.root / "copy"
    copy.mkdir()
    (copy / "board.json").write_bytes((repo / "factory" / "board.json").read_bytes())
    again = fx.ctl(repo, "--dir", str(copy), "release", "changelog", "1.0.0").stdout
    assert again == section, "the entry comes from board.json alone"
    assert "nothing to release" in refused(fx, repo, "release", "prepare", "1.0.1", "--test", "true")


def test_a_failed_verification_leaves_nothing(fx):
    repo = _done(fx)
    out = refused(fx, repo, "release", "prepare", "1.0.0", "--test", "exit 1")
    assert "verification failed" in out
    _nothing_left(fx, repo)


def test_version_command_gets_the_version_and_may_not_touch_state(fx):
    repo = _done(fx, version_command='echo "$FACTORY_VERSION ${ANTHROPIC_API_KEY:-none}" > VERSION')
    fx.env["ANTHROPIC_API_KEY"] = "sk-not-for-this"
    fx.ctl(repo, *PREPARE)
    assert _next(fx, repo) == "NEXT: tag"
    assert (repo / "VERSION").read_text() == "1.0.0 none\n"
    fx.ctl(repo, "release", "tag", "--confirmed")
    _enable(repo, version_command="echo x > factory/learnings.md")
    data = board(repo)
    del data["jobs"][0]["release"]
    write_json(repo / "factory" / "board.json", data)
    _save(fx, repo, "factory: again")
    assert "may not" in refused(fx, repo, "release", "prepare", "1.0.1", "--test", "true")
    assert fx.git(repo, "branch", "--list", "factory/release-1.0.1") == ""


def test_code_that_lands_in_between_is_never_tagged(fx):
    repo = _done(fx)
    fx.ctl(repo, *PREPARE)
    (repo / "textkit.py").write_text((repo / "textkit.py").read_text() + "\n# new\n")
    fx.git(repo, "commit", "-qm", "code", "textkit.py")
    assert _next(fx, repo).startswith("NEXT: stop: main gained code")
    assert "aborted release 1.0.0" in fx.ctl(repo, "release", "abort").stdout
    _nothing_left(fx, repo)


def test_state_commits_in_between_are_fine(fx):
    repo = _done(fx)
    fx.ctl(repo, *PREPARE)
    _save(fx, repo, "factory: release 1.0.0")
    assert _next(fx, repo) == "NEXT: tag"
    assert "entry stays" in fx.ctl(repo, "release", "abort").stdout
    assert not job(repo).get("release"), "no tag was made, so the job is still to be released"


def test_a_tag_is_never_moved(fx):
    repo = _done(fx)
    fx.ctl(repo, *PREPARE)
    _next(fx, repo)
    fx.git(repo, "tag", "v1.0.0", "HEAD~1")
    assert "never moved" in refused(fx, repo, "release", "tag", "--confirmed")


def test_a_hostile_title_stays_text(fx):
    repo = _done(fx)
    data = board(repo)
    data["jobs"][0]["title"] = "[x](http://e) <img> closes #3 @all `id`"
    write_json(repo / "factory" / "board.json", data)
    _save(fx, repo, "factory: title")
    out = fx.ctl(repo, *PREPARE).stdout
    assert not re.search(r"(?<!\\)[\[\]<>`]|[#@]\w", out.split("- ", 2)[2]), out


def test_release_by_pull_request_pushes_the_tag(fx):
    repo, origin, fake = _setup(fx, {"merge": "squash"})
    _enable(repo)
    _save(fx, repo, "factory: releases on")
    _approved(fx, repo)
    fx.ctl(repo, "deliver", JOB)
    fx.ctl(repo, "deliver", JOB)
    fx.ctl(repo, "transition", JOB, "done", "--reason", "merged")
    _save(fx, repo, "factory: record job")
    fx.ctl(repo, *PREPARE)
    before = fx.git(origin, "rev-parse", "main")
    assert _next(fx, repo) == "NEXT: wait"
    assert fx.git(origin, "rev-parse", "main") == before, "nothing merges before the checks"
    assert fx.git(origin, "diff", "--name-only", "main...factory/release-1.0.0") == "CHANGELOG.md", \
        "no local state travels with the release"
    write_json(fake / "plan.json", {"checks": "fail", "merge": "squash"})
    assert _next(fx, repo).startswith("NEXT: stop: checks on ")
    write_json(fake / "plan.json", {"merge": "squash"})
    assert _next(fx, repo) == "NEXT: tag"
    assert "pushed to origin" in fx.ctl(repo, "release", "tag", "--confirmed").stdout
    assert fx.git(origin, "rev-parse", "v1.0.0^{}") == fx.git(repo, "rev-parse", "v1.0.0^{}")
    assert fx.git(origin, "merge-base", "--is-ancestor", "v1.0.0^{}", "main") == ""
    assert fx.git(repo, "branch", "--list", "factory/release-*") == ""
    assert "## 1.0.0" in fx.git(origin, "show", "v1.0.0:CHANGELOG.md")
    body = json.loads((fake / "state.json").read_text())["prs"][-1]["body"]
    assert "slugify" not in body.lower(), "job titles stay out of the pull request"


def test_release_settings_and_migration(fx):
    repo = toy_project(fx)
    path = repo / "factory" / "config.json"
    good = read_json(path)
    for bad, field in (({"enabled": "yes"}, "release.enabled"), ({"version_command": " "}, "release.version_command")):
        write_json(path, dict(good, release=dict(good["release"], **bad)))
        assert field in refused(fx, repo, "check"), bad
    old = dict(good)
    del old["release"]
    write_json(path, old)
    fx.ctl(repo, "migrate", "--apply")
    assert read_json(path)["release"] == {"enabled": False, "version_command": None}


def test_the_deploy_template_has_no_claude_and_no_automatic_production(fx):
    text = (REPO / "templates" / "github" / "factory-deploy-staging.yml").read_text()
    live = "\n".join(ln for ln in text.splitlines() if not ln.lstrip().startswith("#")).lower()
    assert "claude" not in live and "factory_github_token" not in live and "production" not in live
    assert "__deploy_command__" in live and "persist-credentials: false" in live


def test_failed_checks_are_aborted_and_the_next_version_prepares(fx):
    repo, origin, fake = _setup(fx, {"checks": "fail"})
    _enable(repo)
    _save(fx, repo, "factory: releases on")
    _approved(fx, repo)
    write_json(fake / "plan.json", {})
    fx.ctl(repo, "deliver", JOB)
    fx.ctl(repo, "deliver", JOB)
    fx.ctl(repo, "transition", JOB, "done", "--reason", "merged")
    _save(fx, repo, "factory: record job")
    write_json(fake / "plan.json", {"checks": "fail"})
    fx.ctl(repo, *PREPARE)
    _next(fx, repo)
    assert _next(fx, repo).startswith("NEXT: stop: checks on ")
    fx.ctl(repo, "release", "abort")
    assert any(c.startswith("pr close") for c in _calls(fake))
    assert fx.git(origin, "branch", "--list", "factory/release-*") == ""
    _nothing_left(fx, repo)
    assert "PREPARED 1.0.1" in fx.ctl(repo, "release", "prepare", "1.0.1", "--test", TEST_COMMAND).stdout


def test_an_untagged_release_never_strands_its_jobs(fx):
    repo = _done(fx)
    fx.ctl(repo, *PREPARE)
    fx.git(repo, "merge", "-q", "--no-ff", "-m", "by hand", "factory/release-1.0.0")
    (repo / "textkit.py").write_text((repo / "textkit.py").read_text() + "\n# new\n")
    fx.git(repo, "commit", "-qm", "code", "textkit.py")
    assert _next(fx, repo).startswith("NEXT: stop: ")
    assert "entry stays" in fx.ctl(repo, "release", "abort").stdout
    assert "PREPARED 1.0.1" in fx.ctl(repo, "release", "prepare", "1.0.1", "--test", TEST_COMMAND).stdout


def test_no_release_step_happens_during_a_run(fx):
    repo = _done(fx)
    path = repo / "factory" / "board.json"

    def running(status):
        data = board(repo)
        data["run"] = dict(data.get("run") or {}, status=status) if status else None
        write_json(path, data)

    running("running")
    assert "a run is active" in refused(fx, repo, *PREPARE)
    running(None)
    fx.ctl(repo, *PREPARE)
    running("running")
    assert "a run is active" in refused(fx, repo, "release", "deliver")
    running(None)
    _next(fx, repo)
    running("running")
    assert "a run is active" in refused(fx, repo, "release", "tag", "--confirmed")


def test_the_guides_deploy_failure_source_works(fx):
    import html
    from helpers import FACTORY_TEMPLATES
    from helpers.server import load_module
    guide = (REPO / "templates" / "factory" / "userguide.html").read_text()
    entry = json.loads(html.unescape(re.search(r'<pre><code>(\{"name": "staging".*?)</code></pre>', guide).group(1)))
    assert load_module(FACTORY_TEMPLATES, "factoryctl.py").source_errors([entry]) == []
    repo = toy_project(fx)
    shim = fx.root / "bin" / "gh"
    shim.parent.mkdir()
    line = json.dumps({"key": "deploy-51704212936", "title": "Staging deploy failed for v1.0.0", "severity": "critical"})
    shim.write_text(f"#!/bin/sh\ncat <<'END'\n{line}\nEND\n")
    shim.chmod(0o755)
    fx.env["PATH"] = f"{shim.parent}:{fx.env['PATH']}"
    path = repo / "factory" / "config.json"
    cfg = read_json(path)
    cfg["intake"]["sources"] = [entry]
    write_json(path, cfg)
    assert "NEW staging-deploy-51704212936" in fx.ctl(repo, "intake", "pull").stdout



def _land_and_abort(fx, repo, version):
    fx.ctl(repo, "release", "prepare", version, "--test", TEST_COMMAND)
    assert _next(fx, repo) == "NEXT: tag"
    out = fx.ctl(repo, "release", "abort").stdout
    assert "entry stays" in out and "next release replaces it" in out
    _save(fx, repo, f"factory: aborted {version}")


def _release(fx, repo, version):
    fx.ctl(repo, "release", "prepare", version, "--test", TEST_COMMAND)
    assert _next(fx, repo) == "NEXT: tag"
    log = (repo / "CHANGELOG.md").read_text()
    return log, fx.ctl(repo, "release", "changelog", version).stdout


def test_an_aborted_entry_is_replaced_by_the_next_release(fx):
    repo = _done(fx, version_command='echo "$FACTORY_VERSION" > VERSION')
    _land_and_abort(fx, repo, "1.0.0")
    _land_and_abort(fx, repo, "1.0.1")
    log, section = _release(fx, repo, "1.0.2")
    assert log == "# Changelog\n\n" + section and log.count(f"({JOB})") == 1
    assert (repo / "VERSION").read_text() == "1.0.2\n"


def test_the_same_version_can_be_prepared_again_after_an_abort(fx):
    repo = _done(fx)
    _land_and_abort(fx, repo, "1.0.0")
    log, section = _release(fx, repo, "1.0.0")
    assert log == "# Changelog\n\n" + section
    assert "TAGGED v1.0.0" in fx.ctl(repo, "release", "tag", "--confirmed").stdout


def test_only_untagged_generated_entries_are_replaced(fx):
    repo = _done(fx)
    kept = (f"## 0.9.0 - 2026-01-01\n\nWritten by hand.\n\n- also mentions ({JOB})\n\n"
            f"## 0.8.0 - 2026-01-01\n\n- tagged already ({JOB})\n\n"
            "## 0.7.0 - 2026-01-01\n\n- another job (J-999)\n")
    (repo / "CHANGELOG.md").write_text("# Changelog\n\n" + kept)
    fx.git(repo, "add", "CHANGELOG.md")
    fx.git(repo, "commit", "-qm", "changelog")
    fx.git(repo, "tag", "v0.8.0")
    log, section = _release(fx, repo, "1.0.0")
    assert log == "# Changelog\n\n" + section + "\n" + kept


def _by_pr_after_an_abort(fx, second):
    repo, origin, fake = _setup(fx, {"merge": "squash"})
    _enable(repo)
    _save(fx, repo, "factory: releases on")
    _approved(fx, repo)
    fx.ctl(repo, "deliver", JOB)
    fx.ctl(repo, "deliver", JOB)
    fx.ctl(repo, "transition", JOB, "done", "--reason", "merged")
    _save(fx, repo, "factory: record job")
    for version in ("1.0.0", second):
        fx.ctl(repo, "release", "prepare", version, "--test", TEST_COMMAND)
        assert _next(fx, repo) == "NEXT: wait"
        assert _next(fx, repo) == "NEXT: tag"
        if version != second:
            assert "entry stays" in fx.ctl(repo, "release", "abort").stdout
            _save(fx, repo, "factory: aborted")
    log = fx.git(origin, "show", "main:CHANGELOG.md")
    assert log.count("## ") == 1 and f"## {second} " in log and log.count(f"({JOB})") == 1, log
    assert "TAGGED" in fx.ctl(repo, "release", "tag", "--confirmed").stdout


def test_an_aborted_entry_is_replaced_by_pull_request(fx):
    _by_pr_after_an_abort(fx, "1.0.1")


def test_an_unchanged_release_is_not_opened_as_a_pull_request(fx):
    repo, origin, fake = _setup(fx, {"merge": "squash"})
    _enable(repo)
    _save(fx, repo, "factory: releases on")
    _approved(fx, repo)
    fx.ctl(repo, "deliver", JOB)
    fx.ctl(repo, "deliver", JOB)
    fx.ctl(repo, "transition", JOB, "done", "--reason", "merged")
    _save(fx, repo, "factory: record job")
    fx.ctl(repo, *PREPARE)
    _next(fx, repo)
    _next(fx, repo)
    fx.ctl(repo, "release", "abort")
    _save(fx, repo, "factory: aborted")
    assert "choose the next version" in refused(fx, repo, *PREPARE)
    _nothing_left(fx, repo)


def test_the_deploy_template_rolls_back_a_hung_or_cancelled_deploy(fx):
    """Seen on GitHub: at the job's time limit a `failure()` step is skipped and a `cancelled()` one runs."""
    text = (REPO / "templates" / "github" / "factory-deploy-staging.yml").read_text()
    staging = text.split("\n  # production:")[0]
    steps = {s.split("\n")[0]: s for s in staging.split("\n      - name: ")[1:]}
    assert "if: ${{ (failure() || cancelled()) && steps.deploy.outcome != 'skipped' }}" in steps["Roll back"]
    limit = lambda block, indent: int(re.search(rf"^{indent}timeout-minutes: (\d+)", block, re.M).group(1))
    spent = limit(steps["Deploy"], " " * 8) + limit(steps["Smoke test"], " " * 8)
    assert limit(staging, " " * 4) - spent >= 5, "no time left to roll back inside the job's limit"
