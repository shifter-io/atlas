#!/usr/bin/env python3
"""CI time across runs (CI-TIME-1), from the timing artifacts the workflows keep for 90 days.

Usage: timing_history.py [--workflow ci|api] [--source full-testing|own] [--runs 30]
                         [--branch BRANCH] [--event EVENT] [--repo OWNER/REPO]
Lists the latest completed runs with `gh run list`, downloads each run's timing artifacts
(`ci-timing-1` and `ci-timing-2` from ci.yml's two tier1 shards, `ci-timing` from the single
tier1 job before TIER1-TIME-2, `api-timing` from api.yml's api) with `gh run download` and
prints one line per run: date, commit, test step seconds, suite seconds (pytest, or the
slowest Go package), test count and the slowest test; a sharded round's line holds its slower
shard's step and suite seconds and all its shards' tests. Then the tests that appear most often
in the runs' 20 slowest. A run without the artifact (a round that stopped before the tests, a
run from before CI-TIME-1) is skipped and counted. Each run costs one `gh` call.

Since FAST-MAIN-2, ci.yml and api.yml run as full testing: full-testing.yml calls them on every
push to main, nightly and on dispatch, and a called workflow's artifacts belong to the caller's
run, so by default the runs listed are full-testing.yml's on `--branch main --event push`, the
rounds that tested what landed (`ci-timing-<shard>` comes from its `ci / tier1 (<shard>/2)`
jobs, `api-timing` from `api / api`; `--event schedule` shows the nightly rounds). A round
where that job was skipped or failed before its upload has no artifact. `--source own` lists
ci.yml's or api.yml's own runs, on any branch and event unless given: a dispatch of that
workflow alone, and the pull request and merge queue runs from before FAST-MAIN-2
(`--event merge_group` shows what landed then).
"""

import argparse
import json
import subprocess
import sys
import tempfile
from collections import Counter
from pathlib import Path

# Name patterns: tier1 keeps one artifact per shard (TIER1-TIME-2), `ci-timing` before.
ARTIFACTS = {"ci": "ci-timing*", "api": "api-timing*"}
MOST_OFTEN = 10
SLOWEST = 20
# The workflow whose runs hold the artifacts: full testing calls ci.yml and api.yml (FAST-MAIN-2).
FULL_TESTING = "full-testing.yml"


def gh(*args):
    return subprocess.run(["gh", *args], capture_output=True, text=True)


def list_runs(args):
    command = [
        "run",
        "list",
        "--workflow",
        FULL_TESTING if args.source == "full-testing" else f"{args.workflow}.yml",
        "--status",
        "completed",
        "--limit",
        str(args.runs),
        "--json",
        "databaseId,createdAt,headSha",
    ]
    for flag, value in (("--branch", args.branch), ("--event", args.event), ("-R", args.repo)):
        if value:
            command += [flag, value]
    listed = gh(*command)
    if listed.returncode != 0:
        raise SystemExit(f"gh run list failed: {listed.stderr.strip()}")
    return json.loads(listed.stdout or "[]")


def download(run, args, folder):
    """The run's timing record, or None when the run has no timing artifact."""
    target = Path(folder) / str(run["databaseId"])
    command = [
        "run",
        "download",
        str(run["databaseId"]),
        "--pattern",
        ARTIFACTS[args.workflow],
        "--dir",
        str(target),
    ]
    if args.repo:
        command += ["-R", args.repo]
    # With --pattern each artifact lands in a folder of its own name.
    found = sorted(target.glob("*/timing.json")) if gh(*command).returncode == 0 else []
    if not found:
        return None
    data = merged([json.loads(path.read_text()) for path in found])
    data.setdefault("date", run.get("createdAt", ""))
    data["sha"] = data.get("sha") or run.get("headSha", "")
    return data


def merged(shards):
    """One round's record from its shards' records: the slower shard's step and suite time,
    every shard's tests, the slowest of them all."""
    data = dict(shards[0])
    data["step_seconds"] = max(shard["step_seconds"] for shard in shards)
    data["suite_seconds"] = max(shard["suite_seconds"] for shard in shards)
    data["test_count"] = sum(shard["test_count"] for shard in shards)
    slowest = [test for shard in shards for test in shard.get("slowest", [])]
    data["slowest"] = sorted(slowest, key=lambda test: -test["seconds"])[:SLOWEST]
    return data


def line(data):
    slowest = data["slowest"][0] if data.get("slowest") else {"test": "-", "seconds": 0}
    return (
        f"{data['date'][:16]:16}  {data['sha'][:10]:10}  {data['step_seconds']:>6}"
        f"  {data['suite_seconds']:>7}  {data['test_count']:>6}  "
        f"{slowest['seconds']:>7.1f}  {slowest['test']}"
    )


def report(records, skipped):
    print(
        f"{'date':16}  {'commit':10}  {'step s':>6}  {'suite s':>7}  {'tests':>6}  "
        f"{'slowest':>7}  test"
    )
    for data in records:
        print(line(data))
    print(f"{len(records)} runs with timing, {skipped} without")
    seen = Counter(t["test"] for data in records for t in data.get("slowest", []))
    worst = {}
    for data in records:
        for test in data.get("slowest", []):
            worst[test["test"]] = max(worst.get(test["test"], 0), test["seconds"])
    if seen:
        print(f"\nMost often in the {len(records)} runs' 20 slowest (times, max seconds, test):")
    for name, count in seen.most_common(MOST_OFTEN):
        print(f"{count:>5}  {worst[name]:>7.1f}  {name}")


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--workflow", choices=sorted(ARTIFACTS), default="ci")
    parser.add_argument("--source", choices=("full-testing", "own"), default="full-testing")
    parser.add_argument("--runs", type=int, default=30)
    parser.add_argument("--branch")
    parser.add_argument("--event")
    parser.add_argument("--repo")
    args = parser.parse_args(argv)
    if args.source == "full-testing":
        args.branch = args.branch or "main"
        args.event = args.event or "push"
    records, skipped = [], 0
    with tempfile.TemporaryDirectory() as folder:
        for run in list_runs(args):
            data = download(run, args, folder)
            if data is None:
                skipped += 1
            else:
                records.append(data)
    report(records, skipped)
    return 0


if __name__ == "__main__":
    sys.exit(main())
