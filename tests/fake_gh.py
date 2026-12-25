#!/usr/bin/env python3
"""A stand-in for `gh` in the offline tests. Shapes, messages and exit codes follow gh 2.90.0.

It keeps pull requests in $FAKE_GH/state.json, logs every call to $FAKE_GH/calls.log and merges in the bare
repository named by $FAKE_GH_ORIGIN. $FAKE_GH/plan.json sets the checks and how a merge behaves.
"""
import json
import os
import subprocess
import sys
import tempfile
from pathlib import Path

HOME = Path(os.environ["FAKE_GH"])
ORIGIN = os.environ["FAKE_GH_ORIGIN"]


def load(name, default):
    p = HOME / name
    return json.loads(p.read_text()) if p.exists() else default


def git(*args, cwd=ORIGIN):
    return subprocess.run(["git", *args], cwd=cwd, capture_output=True, text=True, check=True).stdout.strip()


def fail(msg, code=1):
    print(msg, file=sys.stderr)
    sys.exit(code)


def view(pr):
    if pr["state"] == "OPEN":
        pr["headRefOid"] = git("rev-parse", pr["headRefName"])
    return {k: pr[k] for k in ("number", "url", "state", "headRefOid", "baseRefName")}


def merge(pr, how):
    work = tempfile.mkdtemp()
    subprocess.run(["git", "clone", "-q", ORIGIN, work], check=True)
    git("switch", "-q", pr["baseRefName"], cwd=work)
    if how == "squash":
        git("merge", "--squash", "origin/" + pr["headRefName"], cwd=work)
        git("commit", "-qm", "squashed", cwd=work)
    else:
        git("merge", "-q", "--no-ff", "origin/" + pr["headRefName"], "-m", "Merge PR", cwd=work)
    git("push", "-q", "origin", pr["baseRefName"], cwd=work)
    pr["state"] = "MERGED"


args = sys.argv[1:]
with open(HOME / "calls.log", "a") as log:
    log.write(" ".join(args) + "\n")
if args[:1] == ["api"] and any(a.endswith("/events") for a in args):
    number = next(a for a in args if a.endswith("/events")).split("/")[-2]
    print(load("plan.json", {}).get("labelled", {}).get(number, "2026-01-01T00:00:00Z"))
    sys.exit(0)
if args[:2] == ["auth", "status"]:
    sys.exit(0)
if args[:1] == ["api"] and args[-1].endswith("/status"):
    plan_now = load("plan.json", {})
    if "statuses" not in plan_now:
        fail("gh: Resource not accessible by personal access token (HTTP 403)")
    print(json.dumps({"statuses": plan_now["statuses"]}))
    sys.exit(0)
if args[:2] == ["api", "user"]:
    print("factory-bot")
    sys.exit(0)
state, plan = load("state.json", {"prs": []}), load("plan.json", {})
opt = lambda name: args[args.index(name) + 1]
find = lambda n: next((p for p in state["prs"] if str(p["number"]) == n), None)
cmd = args[:2]
if cmd == ["pr", "list"]:
    listed = [p for p in state["prs"] if (p["headRefName"] == opt("--head") if "--head" in args else p["state"] == "OPEN")]
    print(json.dumps([dict(view(p), headRefName=p["headRefName"], isCrossRepository=p.get("fork", False),
                           author={"login": p.get("author", "factory-bot")}, updatedAt="2026-01-01T00:00:00Z")
                      for p in listed]))
elif cmd == ["pr", "create"]:
    n = len(state["prs"]) + 1
    state["prs"].append({"number": n, "url": f"https://github.com/example/proj/pull/{n}", "state": "OPEN",
                         "headRefName": opt("--head"), "baseRefName": opt("--base"),
                         "headRefOid": git("rev-parse", opt("--head")),
                         "body": Path(opt("--body-file")).read_text() if "--body-file" in args else opt("--body")})
    print(state["prs"][-1]["url"])
elif cmd in (["pr", "view"], ["pr", "checks"], ["pr", "merge"]):
    pr = find(args[2])
    if not pr:
        fail("GraphQL: Could not resolve to a PullRequest with the number of %s. (repository.pullRequest)" % args[2])
    if args[1] == "view":
        print(json.dumps(view(pr)))
    elif args[1] == "checks":
        if plan.get("fine_grained"):  # such a token may not read check runs at all
            fail("GraphQL: Resource not accessible by personal access token (node.statusCheckRollup.nodes.0)")
        bucket = plan.get("checks", "pass")
        if bucket == "none":
            fail("no checks reported on the '%s' branch" % pr["headRefName"])
        print(json.dumps([{"bucket": bucket, "name": "tests",
                           "link": "https://github.com/example/proj/actions/runs/77/job/88"}]))
        sys.exit({"pending": 8, "fail": 1}.get(bucket, 0))
    else:
        if plan.get("merge") == "refuse":
            fail("GraphQL: At least 1 approving review is required by reviewers with write access.")
        if opt("--match-head-commit") != view(pr)["headRefOid"]:
            fail("GraphQL: Head branch was modified. Review and try the merge again.")
        merge(pr, plan.get("merge", "merge"))
elif cmd == ["pr", "close"]:
    find(args[2])["state"] = "CLOSED"
elif cmd == ["issue", "list"]:
    print(json.dumps(plan.get("issues", [])))
elif cmd == ["issue", "comment"]:
    if plan.get("comment") == "refuse":
        fail("GraphQL: Resource not accessible by personal access token (addComment)")
elif cmd == ["run", "list"]:
    bucket = plan.get("checks", "pass")
    run = lambda event, status, conclusion: {"workflowName": "tests", "event": event, "status": status,
                                             "conclusion": conclusion, "url": "https://github.com/example/proj/actions/runs/77"}
    newest = run("pull_request", "queued" if bucket == "pending" else "completed",
                 {"pass": "success", "fail": "failure", "pending": ""}.get(bucket, ""))
    # An older failed attempt and a manual run on the same commit must not count.
    print(json.dumps([] if bucket == "none" else
                     [newest, run("pull_request", "completed", "failure"), run("workflow_dispatch", "completed", "failure")]))
elif cmd == ["run", "view"]:
    print("tests\tstep\tAssertionError: boom\ntests\tstep\ttoken=abc123")
else:
    fail("fake gh: unknown command " + " ".join(args))
(HOME / "state.json").write_text(json.dumps(state))
