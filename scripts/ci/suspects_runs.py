"""FAST-MAIN-1: the head commits of earlier full-testing runs that tested something.

Usage: suspects_runs.py <runs.json> <this run's id>
Reads the Actions API's list of full-testing.yml runs and prints, newest first, the head sha of
each completed run older than this one that was not cancelled (a cancelled round tested nothing;
the next round tests its commits). scripts/ci/suspects.sh takes the first that is an ancestor.
"""

from __future__ import annotations

import json
import sys


def heads(runs: dict, current: int) -> list[str]:
    """Head shas of earlier, completed, not cancelled runs, newest first."""
    done = [
        run
        for run in runs.get("workflow_runs", [])
        if run.get("id", 0) < current
        and run.get("status") == "completed"
        and run.get("conclusion") != "cancelled"
    ]
    done.sort(key=lambda run: run["id"], reverse=True)
    return [run["head_sha"] for run in done if run.get("head_sha")]


def main(argv: list[str]) -> int:
    with open(argv[1], encoding="utf-8") as handle:
        runs = json.load(handle)
    for sha in heads(runs, int(argv[2])):
        print(sha)
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv))
