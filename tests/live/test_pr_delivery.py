"""Live: one job delivered through a real pull request (FR-1).

Needs FACTORY_LIVE_PR_REPO=<owner>/<name>-scratch: a private GitHub repository made only for these tests.
Each test OVERWRITES its main branch with a toy project and deletes its factory/ branches. Skipped without it.
"""
import json
import os

from helpers import Skip, read_json, write_json
from helpers.live import Live, role_of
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


# A rule only CI knows: the line comes from a repository variable, so nothing in the checkout reveals it.
MARKER = "# SPDX-License-Identifier: MIT"
LINT = """      - env:
          MARKER: ${{ vars.REQUIRED_HEADER }}
        run: |
          test -z "$MARKER" || grep -qF "$MARKER" textkit.py || {
            echo "lint: textkit.py is missing the required header line '$MARKER'"; exit 1; }
"""


def _project(fx, workflow_text):
    """A toy project in pr mode whose origin is the scratch repository."""
    slug = os.environ.get("FACTORY_LIVE_PR_REPO")
    if not slug:
        raise Skip("set FACTORY_LIVE_PR_REPO to a private scratch repository")
    assert slug.endswith("-scratch"), "this test overwrites the repository: its name must end in -scratch"
    repo = toy_project(fx)
    cfg = read_json(repo / "factory" / "config.json")
    cfg["delivery"]["mode"] = "pr"
    write_json(repo / "factory" / "config.json", cfg)
    workflow = repo / ".github" / "workflows" / "test.yml"
    workflow.parent.mkdir(parents=True)
    workflow.write_text(workflow_text)
    fx.git(repo, "add", "-A")
    fx.git(repo, "commit", "-qm", "fixture: pull request delivery")
    # The fixture hides the user's git config, and with it the credential helper.
    fx.git(repo, "config", "credential.helper", "!gh auth git-credential")
    fx.git(repo, "remote", "add", "origin", f"https://github.com/{slug}.git")
    return slug, repo


def _publish(fx, repo, live):
    """Start the scratch repository over: earlier runs used the same job ids."""
    old = fx.run(["git", "ls-remote", "--heads", "origin", "factory/*"], cwd=repo, env=live.env, timeout=120).stdout
    for line in old.splitlines():
        fx.run(["git", "push", "-q", "origin", "--delete", line.split()[1]], cwd=repo, env=live.env, timeout=120)
    fx.run(["git", "push", "-q", "--force", "-u", "origin", "main"], cwd=repo, env=live.env, timeout=120)


def _merged(fx, repo, live, slug):
    job = read_json(repo / "factory" / "board.json")["jobs"][0]
    assert job["stage"] == "done", f"{job['stage']}: {job.get('parked_reason')}"
    pr = json.loads(fx.run(["gh", "pr", "view", str(job["delivery"]["pr"]), "--repo", slug, "--json",
                            "state,headRefOid"], env=live.env, timeout=120).stdout)
    assert pr == {"state": "MERGED", "headRefOid": job["evidence"]["verified_commit"]}, pr
    fx.run(["git", "fetch", "-q", "origin", "main"], cwd=repo, env=live.env, timeout=120)
    published = fx.git(repo, "show", "origin/main:factory/board.json")
    assert json.loads(published)["jobs"][0]["stage"] == "done", "the run's state never reached origin"
    return job


def test_a_job_is_merged_through_a_pull_request(fx):
    slug, repo = _project(fx, WORKFLOW)
    with Live(fx, repo) as live:
        _publish(fx, repo, live)
        live.claude("/software-factory:factory run --max-jobs 1", timeout=3600)
    _merged(fx, repo, live, slug)


def test_red_ci_gets_one_fix_and_is_merged(fx):
    slug, repo = _project(fx, WORKFLOW + LINT)
    with Live(fx, repo) as live:
        fx.run(["gh", "variable", "set", "REQUIRED_HEADER", "--repo", slug, "--body", MARKER], env=live.env, timeout=120)
        try:
            _publish(fx, repo, live)
            live.claude("/software-factory:factory run --max-jobs 1", timeout=3600)
        finally:
            fx.run(["gh", "variable", "delete", "REQUIRED_HEADER", "--repo", slug], env=live.env, check=False,
                   timeout=120)
    job = _merged(fx, repo, live, slug)
    assert job["delivery"]["ci_fixes"] == 1, job["delivery"]
    report = (repo / "factory" / "jobs" / job["id"] / "ci.md").read_text()
    assert "missing the required header line" in report, report
    assert MARKER in fx.git(repo, "show", "origin/main:textkit.py")
    assert "name: tests" in fx.git(repo, "show", "origin/main:.github/workflows/test.yml")
    assert fx.git(repo, "diff", "--stat", f"{job['workspace']['base_commit']}..origin/main", "--", ".github") == "", \
        "the fix must not touch the workflow"
    spawned = [e for e in live.tool_events() if e["tool"] in ("Agent", "Task")]
    assert [e["input"].get("effort") for e in spawned if role_of(e) == "builder"][-1] == "high"
    assert not [role_of(e) for e in spawned if role_of(e) and not e["file"].startswith("agent-")], \
        "the outer session ran job steps itself"
