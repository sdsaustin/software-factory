"""Live: the outer `run` loop (FR-0, limitation L15): dependency and epic, kill and resume, two parks in a row."""
import json

from helpers import read_json
from helpers.live import Live, role_of
from helpers.projects import toy_project

RUN = "/software-factory:factory run"


def _project(fx, items):
    repo = toy_project(fx)
    backlog = repo / "factory" / "backlog.md"
    head = [ln for ln in backlog.read_text().splitlines() if not ln.startswith("- [")]
    backlog.write_text("\n".join(head + [f"- [ ] {i}" for i in items]) + "\n")
    fx.git(repo, "commit", "-qam", "fixture: backlog")
    return repo


def _board(repo):
    return read_json(repo / "factory" / "board.json")


def _events(repo):
    text = (repo / "factory" / "events.jsonl").read_text()
    return [json.loads(line) for line in text.splitlines() if line.strip()]


def _ticked(repo):
    return [ln.split()[2] for ln in (repo / "factory" / "backlog.md").read_text().splitlines()
            if ln.startswith("- [x] ")]


def test_dependency_order_and_epic_retro(fx):
    repo = _project(fx, ["B1 [E1] Add slugify(text) to textkit.py: lowercase ASCII words joined by single hyphens",
                         "B2 [E1] Add char_count(text) to textkit.py: the number of characters that are not "
                         "whitespace (depends: B1)",
                         "B3 [E1] Add shout(text) to textkit.py: the text in upper case with one ! appended"])
    with Live(fx, repo) as live:
        live.claude(RUN, timeout=5400)
    board, events = _board(repo), _events(repo)
    jobs = {j["item"]: j for j in board["jobs"]}
    print(f"  run: {board['run']['status']}, {board['run']['stop_reason']}; "
          + ", ".join(f"{k} {v['stage']}" for k, v in sorted(jobs.items())))
    assert jobs["B1"]["stage"] == "done", jobs["B1"].get("parked_reason")
    order = [(e["kind"], e["job"], e.get("to")) for e in events]
    assert order.index(("transition", jobs["B1"]["id"], "done")) < order.index(("created", jobs["B2"]["id"], "spec")), \
        "B2 started before the item it depends on was done"
    assert board["run"]["jobs_done"] == sum(j["stage"] == "done" for j in jobs.values())
    assert _ticked(repo) == sorted(k for k, j in jobs.items() if j["stage"] == "done")
    spawned = [(e["file"], role_of(e)) for e in live.tool_events() if e["tool"] in ("Agent", "Task")]
    in_main = [role for f, role in spawned if not f.startswith("agent-")]
    assert not [r for r in in_main if r], f"job steps ran in the outer session: {in_main}"
    assert all(j["stage"] == "done" for j in jobs.values()), "a job parked, so the epic never completed"
    assert any(str(e["input"].get("subagent_type")).endswith(":retro") for e in live.tool_events()), \
        "the epic finished without a retro"
    assert not fx.git(repo, "status", "--porcelain", "--untracked-files=no"), "factory state left uncommitted"


def test_killed_run_resumes_the_same_job(fx):
    repo = _project(fx, ["B1 Add slugify(text) to textkit.py: lowercase ASCII words joined by single hyphens"])

    def building():
        try:
            return any(j["stage"] in ("build", "verify", "review") for j in _board(repo)["jobs"])
        except (OSError, ValueError):
            return False

    with Live(fx, repo) as live:
        live.claude_until(RUN, building, timeout=1800)
        before = _board(repo)["jobs"][0]
        print(f"  killed with {before['id']} in {before['stage']}")
        live.claude(RUN + " resume", timeout=3600)
    board, events = _board(repo), _events(repo)
    assert [j["id"] for j in board["jobs"]] == [before["id"]], "resume started a second job for the item"
    job = board["jobs"][0]
    assert any(e["kind"] == "recover" for e in events), "resume did not go through factoryctl recover"
    assert job["stage"] == "done", f"{job['stage']}: {job.get('parked_reason')}"
    assert _ticked(repo) == ["B1"] and board["run"]["jobs_done"] == 1 and board["run"]["status"] == "done"
    assert fx.git(repo, "branch", "--show-current") == "main"


def test_two_parked_jobs_stop_the_run(fx):
    undecided = ("The product owner has not decided between CSV and XML, and neither may be assumed: add "
                 "{0}(text) to textkit.py returning the text's {1} in that format")
    repo = _project(fx, ["B1 " + undecided.format("export_words", "words"),
                         "B2 " + undecided.format("export_lines", "lines"),
                         "B3 Add shout(text) to textkit.py: the text in upper case with one ! appended"])
    with Live(fx, repo) as live:
        live.claude(RUN, timeout=3600)
    board = _board(repo)
    run, jobs = board["run"], board["jobs"]
    print(f"  run: {run['status']}, {run['stop_reason']}")
    assert [(j["item"], j["stage"]) for j in jobs] == [("B1", "needs-human"), ("B2", "needs-human")], \
        "the run should park two jobs and never start the third"
    assert run["status"] == "stopped" and run["consecutive_failures"] == 2, run
