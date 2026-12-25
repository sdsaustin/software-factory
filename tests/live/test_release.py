"""Live: a finished job is released by pull request, tagged after a yes, and the tag deploys to "staging" (FR-5).

Needs FACTORY_LIVE_PR_REPO, as test_pr_delivery does: its main branch is OVERWRITTEN and its v1.0.0 tag deleted.
The deploy commands in the staging workflow only print.
"""
import json
import time

from helpers import read_json, write_json
from helpers.fixture import REPO
from helpers.jobs import JOB, to_verified, review_files
from helpers.live import Live

from live.test_pr_delivery import WORKFLOW, _project, _publish

WORKFLOW_NAME = "factory-deploy-staging.yml"
COMMANDS = {
    "__DEPLOY_COMMAND__": 'echo "deploying $RELEASE_TAG"',
    "__SMOKE_COMMAND__": 'grep -q "^## 1.0.0 " CHANGELOG.md',
    "__ROLLBACK_COMMAND__": 'echo "rolling back"',
}


def test_a_release_is_tagged_after_a_yes_and_deploys(fx):
    slug, repo = _project(fx, WORKFLOW)
    path = repo / "factory" / "config.json"
    cfg = read_json(path)
    cfg["release"]["enabled"] = True
    write_json(path, cfg)
    deploy = (REPO / "templates" / "github" / WORKFLOW_NAME).read_text()
    for placeholder, command in COMMANDS.items():
        deploy = deploy.replace(f"\n          {placeholder}", f"\n          {command}")
    (repo / ".github" / "workflows" / WORKFLOW_NAME).write_text(deploy)
    fx.git(repo, "add", "-A")
    fx.git(repo, "commit", "-qm", "fixture: releases on, staging workflow")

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

    with Live(fx, repo) as live:
        def run(*args, **kw):
            return fx.run(list(args), cwd=repo, env=live.env, timeout=120, **kw).stdout.strip()

        def remote_tag():
            return run("git", "ls-remote", "--tags", "origin", "refs/tags/v1.0.0*")

        run("git", "push", "-q", "origin", "--delete", "refs/tags/v1.0.0", check=False)
        _publish(fx, repo, live)

        print("  first answer: " + live.claude("/software-factory:factory release 1.0.0", timeout=2400)[-900:])
        record = read_json(repo / "factory" / "release.json")
        assert record["status"] == "merged", record
        assert not remote_tag() and not run("git", "tag", "--list"), "tagged without being asked"

        print("  second answer: " + live.claude("yes, tag v1.0.0 and push it", cont=True, timeout=1200)[-900:])
        assert read_json(repo / "factory" / "release.json")["status"] == "tagged"
        assert "refs/tags/v1.0.0^{}" in remote_tag(), "an annotated tag on origin"
        run("git", "fetch", "-q", "origin", "main")
        run("git", "merge-base", "--is-ancestor", "v1.0.0^{}", "origin/main")
        entry = run("git", "show", "v1.0.0:CHANGELOG.md")
        assert f"({JOB})" in entry, entry
        published = json.loads(run("git", "show", "origin/main:factory/board.json"))
        assert published["jobs"][0]["release"]["version"] == "1.0.0", "the run's state never reached origin"

        for _ in range(60):
            found = json.loads(run("gh", "run", "list", "--repo", slug, "--workflow", WORKFLOW_NAME, "--commit",
                                   run("git", "rev-parse", "v1.0.0^{}"), "--json", "status,conclusion,url"))
            if found and found[0]["status"] == "completed":
                break
            time.sleep(5)
        print(f"  staging run: {found}")
        assert found and found[0]["conclusion"] == "success", found
