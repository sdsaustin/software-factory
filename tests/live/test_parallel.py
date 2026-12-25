"""Live: one run with two jobs side by side; the second is refreshed, approved again and merged (FR-6)."""
from helpers import read_json, write_json
from helpers.live import Live, role_of
from helpers.projects import TOY_ITEM, toy_project

ITEMS = (  # different files, so no conflict; plain integers, so nothing is left for a human to decide
    "- [ ] B1 Add clamp(value, low, high) for integers in a new module clamp.py, with tests in test_clamp.py: "
    "returns low if value < low, high if value > high, else value; callers always pass int with low <= high\n"
    "- [ ] B2 Add is_even(n) for integers in a new module parity.py, with tests in test_parity.py: True when n is "
    "divisible by 2; callers always pass int\n")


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
