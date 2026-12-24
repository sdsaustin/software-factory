"""Live: one job delivered through a real pull request (FR-1).

Needs FACTORY_LIVE_PR_REPO=<owner>/<name>: an empty private GitHub repository made for this test, which the
test fills with a toy project and a one-step workflow. Skipped without it.
"""
import json
import os

from helpers import Skip, read_json, write_json
from helpers.live import Live
from helpers.projects import TEST_COMMAND, toy_project

WORKFLOW = f"""name: tests
on: pull_request
permissions:
  contents: read
jobs:
  test:
    runs-on: ubuntu-latest
    steps:
      - uses: actions/checkout@v4
      - run: {TEST_COMMAND}
"""


def test_a_job_is_merged_through_a_pull_request(fx):
    slug = os.environ.get("FACTORY_LIVE_PR_REPO")
    if not slug:
        raise Skip("set FACTORY_LIVE_PR_REPO to an empty private scratch repository")
    repo = toy_project(fx)
    cfg = read_json(repo / "factory" / "config.json")
    cfg["delivery"]["mode"] = "pr"
    write_json(repo / "factory" / "config.json", cfg)
    workflow = repo / ".github" / "workflows" / "test.yml"
    workflow.parent.mkdir(parents=True)
    workflow.write_text(WORKFLOW)
    fx.git(repo, "add", "-A")
    fx.git(repo, "commit", "-qm", "fixture: pull request delivery")
    # The fixture hides the user's git config, and with it the credential helper.
    fx.git(repo, "config", "credential.helper", "!gh auth git-credential")
    fx.git(repo, "remote", "add", "origin", f"https://github.com/{slug}.git")

    with Live(fx, repo) as live:
        fx.run(["git", "push", "-q", "-u", "origin", "main"], cwd=repo, env=live.env, timeout=120)
        live.claude("/software-factory:factory run --max-jobs 1", timeout=3600)

    job = read_json(repo / "factory" / "board.json")["jobs"][0]
    assert job["stage"] == "done", f"{job['stage']}: {job.get('parked_reason')}"
    number = str(job["delivery"]["pr"])
    pr = json.loads(fx.run(["gh", "pr", "view", number, "--repo", slug, "--json", "state,headRefOid"],
                           env=live.env, timeout=120).stdout)
    assert pr == {"state": "MERGED", "headRefOid": job["evidence"]["verified_commit"]}, pr
    fx.run(["git", "fetch", "-q", "origin", "main"], cwd=repo, env=live.env, timeout=120)
    published = fx.git(repo, "show", "origin/main:factory/board.json")
    assert json.loads(published)["jobs"][0]["stage"] == "done", "the run's state never reached origin"
