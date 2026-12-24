#!/usr/bin/env python3
"""A stand-in for `claude -p` in the offline tests of factory/unattended.py.

It logs its argv and environment to $FAKE_CLAUDE/calls.jsonl, does to the project (the working directory)
what $FAKE_CLAUDE/plan.json lists under "steps", and prints the result object the CLI prints.
"""
import json
import os
import subprocess
import sys
import time
from pathlib import Path

HOME = Path(os.environ["FAKE_CLAUDE"])
JOB = "001-slugify"


def ctl(*args):
    subprocess.run([sys.executable, "factory/factoryctl.py", *args], check=True, capture_output=True)


def git(*args, cwd=None):
    subprocess.run(["git", *args], cwd=cwd, check=True, capture_output=True)


def run_state(status):
    started = f"2026-01-01T00:00:{len((HOME / 'calls.jsonl').read_text().splitlines()):02d}+00:00"
    ctl("set", 'run={"status":"%s","started":"%s","max_jobs":null,"budget_minutes":null,"until":null,'
               '"jobs_done":0,"consecutive_failures":0,"stop_reason":null,"current":null}' % (status, started))


plan = json.loads((HOME / "plan.json").read_text())
with open(HOME / "calls.jsonl", "a") as log:
    log.write(json.dumps({"argv": sys.argv[1:], "env": {k: v for k, v in os.environ.items()
                          if k.startswith(("ANTHROPIC", "CLAUDE_CODE"))}}) + "\n")
for step in plan.get("steps", []):
    if step == "finish":
        run_state("done")
    elif step == "park":
        ctl("job-new", JOB, "--title", "Add slugify", "--item", "B1")
        ctl("transition", JOB, "needs-human", "--reason", "DECISION: LEAKED log text boom")
    elif step == "midjob":  # killed while building: a commit on the job branch, state not committed
        run_state("running")
        ctl("set", "run.current=B1")
        ctl("job-new", JOB, "--title", "Add slugify", "--item", "B1")
        ctl("set", f"jobs.{JOB}.track=quick")
        ctl("transition", JOB, "build", "--reason", "spec ready")
        ctl("worktree", "create", JOB)
        board = json.loads(Path("factory/board.json").read_text())
        tree = board["jobs"][0]["workspace"]["path"]
        Path(tree, "textkit.py").write_text("half = 'built'\n")
        git("commit", "-qam", "half built", cwd=tree)
    elif step == "sleep":
        (HOME / "pid").write_text(str(os.getpid()))
        time.sleep(60)
print(json.dumps(dict({"type": "result", "subtype": "success", "is_error": False, "result": "LEAKED model text",
                       "total_cost_usd": 1.25,
                       "permission_denials": [{"tool_name": "Bash", "tool_input": {"command": "LEAKED"}}]},
                      **plan.get("result", {}))))
sys.exit(plan.get("exit", 0))
