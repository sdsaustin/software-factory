"""Live: one run with two jobs side by side; the second is refreshed, approved again and merged (FR-6)."""
from helpers import read_json, write_json
from helpers.live import Live, role_of
from helpers.projects import TOY_ITEM, toy_project

ITEMS = (  # different files, so the two cannot conflict
    "- [ ] B1 Add slugify(text) in a new module slug.py, with tests in test_slug.py: lowercase words joined by "
    "single hyphens, punctuation dropped\n"
    "- [ ] B2 Add initials(name) in a new module names.py, with tests in test_names.py: the first letter of each "
    "word, upper case\n")


def test_two_jobs_run_side_by_side_and_both_merge(fx):
    repo = toy_project(fx)
    backlog = repo / "factory" / "backlog.md"
    backlog.write_text(backlog.read_text().replace(TOY_ITEM, ITEMS))
    path = repo / "factory" / "config.json"
    cfg = read_json(path)
    cfg["run"]["parallel_jobs"] = 2
    write_json(path, cfg)
    fx.git(repo, "commit", "-qam", "fixture: two items, two at a time")
    with Live(fx, repo) as live:
        live.claude("/software-factory:factory run --max-jobs 2", timeout=5400)
    board = read_json(repo / "factory" / "board.json")
    assert [j["stage"] for j in board["jobs"]] == ["done", "done"], \
        [(j["id"], j["stage"], j.get("parked_reason")) for j in board["jobs"]]
    assert not board["run"].get("active"), board["run"]
    assert sorted(j.get("refreshes", 0) for j in board["jobs"]) == [0, 1], "one landed first, the other was refreshed"
    events = (repo / "factory" / "events.jsonl").read_text()
    assert '"violation"' not in events, [ln for ln in events.splitlines() if '"violation"' in ln]
    fx.run(["python3", "-m", "unittest", "-q"], cwd=repo)
    spawned = [role_of(e) for e in live.tool_events() if e["tool"] in ("Agent", "Task")]
    assert spawned.count("approver") >= 3, spawned
