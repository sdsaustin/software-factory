"""Live: a labelled GitHub issue becomes a merged pull request that closes it (FR-3).

Needs FACTORY_LIVE_PR_REPO, as test_pr_delivery does: its main branch is OVERWRITTEN. It also creates the
`factory` label there, closes open issues carrying it, and opens one new issue.
"""
import json
import sys
import time

from helpers import read_json, write_json
from helpers.live import Live, role_of
from helpers.projects import TOY_ITEM

from live.test_pr_delivery import WORKFLOW, _merged, _project, _publish

TITLE = "Add char_count(text) to textkit.py"
PHRASE = "so that editors can show a length next to the word count"
BODY = f"""We would like a `char_count(text)` function in textkit.py, {PHRASE}.

It returns the number of characters in text that are not whitespace. An empty string gives 0.
"""


def test_a_labelled_issue_is_merged_and_closed(fx):
    slug, repo = _project(fx, WORKFLOW)
    backlog = repo / "factory" / "backlog.md"
    backlog.write_text(backlog.read_text().replace(TOY_ITEM, ""))  # the issue is the only work
    cfg_path = repo / "factory" / "config.json"

    def intake(auto_ready):
        cfg = read_json(cfg_path)
        cfg["intake"]["github_issues"].update(enabled=True, auto_ready=auto_ready)
        write_json(cfg_path, cfg)

    intake(False)
    fx.git(repo, "add", "-A")
    fx.git(repo, "commit", "-qm", "fixture: issue intake")

    with Live(fx, repo) as live:
        def gh(*args):
            return fx.run(["gh", *args], env=live.env, timeout=120).stdout.strip()

        def ctl(*args):
            r = fx.run([sys.executable, "-I", "factory/factoryctl.py", *args], cwd=repo, env=live.env, timeout=300)
            print("  " + r.stdout.strip().replace("\n", "\n  "))
            return r.stdout

        def view(number):
            return json.loads(gh("issue", "view", str(number), "--repo", slug, "--json", "state,comments"))

        gh("label", "create", "factory", "--repo", slug, "--force")
        for old in json.loads(gh("issue", "list", "--repo", slug, "--label", "factory", "--json", "number")):
            gh("issue", "close", str(old["number"]), "--repo", slug)
        url = gh("issue", "create", "--repo", slug, "--title", TITLE, "--label", "factory", "--body", BODY)
        number = int(url.rsplit("/", 1)[1])
        key = f"github-{number}"
        print(f"  issue: {url}")

        # Before any Claude session: the real issue list and label history must read as the code expects.
        # GitHub's label search lags a new issue, so the first pulls may not see it.
        start = time.time()
        out = ctl("intake", "pull")
        while f"NEW {key}" not in out and time.time() - start < 180:
            time.sleep(5)
            out = ctl("intake", "pull")
        print(f"  the issue was listed after {time.time() - start:.0f}s")
        assert f"NEW {key}" in out and "PROMOTED" not in out and "SKIPPED" not in out, out
        item = read_json(repo / "factory" / "intake" / "index.json")["items"][0]
        assert item["status"] == "new" and item["labelled"], item
        assert f"> {BODY.splitlines()[0]}" in (repo / "factory" / "intake" / f"{key}.md").read_text()

        intake(True)
        fx.git(repo, "add", "-A")
        fx.git(repo, "commit", "-qm", "fixture: promote issues automatically")
        _publish(fx, repo, live)
        live.claude("/software-factory:factory run --max-jobs 1", timeout=3600)

        job = _merged(fx, repo, live, slug)
        for _ in range(20):  # the merge closes the issue a moment later
            issue = view(number)
            if issue["state"] == "CLOSED":
                break
            time.sleep(3)
        comments = [c["body"] for c in issue["comments"]]
        print("  comments: " + json.dumps(comments))
        assert issue["state"] == "CLOSED", issue["state"]
        url = job["delivery"]["url"]
        assert comments == [f"software-factory: queued as backlog item {job['item']}.",
                            f"software-factory: pull request: {url}", f"software-factory: done. {url}"], comments
        assert f"Fixes #{number}" in gh("pr", "view", str(job["delivery"]["pr"]), "--repo", slug, "--json", "body",
                                        "--jq", ".body")
        published = json.loads(fx.git(repo, "show", "origin/main:factory/intake/index.json"))["items"][0]
        assert published["status"] == "promoted" and "done" in published["commented"], published
        ctl("intake", "pull")
        ctl("intake", "sync")
        assert len(view(number)["comments"]) == len(comments), "a comment was posted twice"

    events = live.tool_events()
    writers = [e for e in events if e["tool"] in ("Agent", "Task") and role_of(e) == "spec-writer"]
    assert writers and f"factory/intake/{key}.md" in writers[0]["input"].get("prompt", ""), writers
    leaked = [e["input"]["command"] for e in events if e["tool"] == "Bash" and PHRASE in e["input"].get("command", "")]
    assert not leaked, leaked
