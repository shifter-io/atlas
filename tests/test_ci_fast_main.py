"""FAST-MAIN-1: a build-only check on each pull request, full testing after the merge.

build.yml is the pull request's and the merge queue's compile check; full-testing.yml runs tier1,
api and the public jobs on every push to main and nightly, one round at a time, and each of their
test jobs names the commits of its push as suspects when it fails (Maestro's docs/ci-split.md).
"""

from __future__ import annotations

import os
import subprocess
from pathlib import Path

import yaml
from test_ci_affected import BASH, _env, _repo, _step
from test_ci_gates import git

ROOT = Path(__file__).resolve().parents[1]
WORKFLOWS = ROOT / ".github" / "workflows"
SUSPECTS = ROOT / "scripts" / "ci" / "suspects.sh"
CALLED = ("ci.yml", "api.yml", "public.yml")


def _load(name: str) -> dict:
    return yaml.safe_load((WORKFLOWS / name).read_text())


def test_build_reports_on_every_pull_request_and_queue_test():
    flow = _load("build.yml")
    on = flow[True]  # PyYAML reads the `on:` key as True.
    assert set(on) == {"pull_request", "merge_group"}
    assert "paths" not in on["pull_request"] and "paths-ignore" not in on["pull_request"]
    # Drafts too: the types GitHub sends for a draft's pushes are listed, and no job-level if.
    assert {"opened", "synchronize"} <= set(on["pull_request"]["types"])
    assert list(flow["jobs"]) == ["build"]
    build = flow["jobs"]["build"]
    assert build["name"] == "build" and "if" not in build


def test_build_only_compiles_with_tier1s_and_the_apis_pins():
    flow = _load("build.yml")
    pins = {**_load("ci.yml")["env"], **_load("api.yml")["env"]}
    for name, value in flow["env"].items():
        assert pins[name] == value, name
    runs = "\n".join(s.get("run", "") for s in flow["jobs"]["build"]["steps"])
    assert "python -m compileall -q src tests scripts" in runs
    assert "uv lock --check" in runs
    assert "go build ./... && go test -count=1 -run '^$' ./..." in runs
    for word in ("pytest", "ruff", "diff-cover", "go vet"):
        assert word not in runs, word


def test_full_testing_runs_tier1_api_and_public_on_main_one_round_at_a_time():
    flow = _load("full-testing.yml")
    on = flow[True]
    assert set(on) == {"push", "schedule", "workflow_dispatch"}
    assert on["push"] == {"branches": ["main"]}
    assert flow["concurrency"] == {"group": "full-testing-atlas", "cancel-in-progress": False}
    calls = {job["uses"] for job in flow["jobs"].values()}
    assert calls == {f"./.github/workflows/{name}" for name in CALLED}
    for job in flow["jobs"].values():
        assert set(job) == {"uses"}, "never skipped: no if, no filter"
    for name in CALLED:
        called = _load(name)[True]
        assert "workflow_call" in called, name
        # The nightly runs only as full testing, so it is not run twice.
        assert "schedule" not in called, name


def test_every_full_testing_test_job_names_its_suspects_on_a_failed_push():
    jobs = [("ci.yml", "tier1"), ("api.yml", "api")]
    jobs += [("public.yml", job) for job in ("checks", "python", "go")]
    for name, job in jobs:
        steps = _load(name)["jobs"][job]["steps"]
        step = next(s for s in steps if "scripts/ci/suspects.sh" in s.get("run", ""))
        assert step["if"] == "failure() && github.event_name == 'push'", (name, job)
        assert step["env"]["BEFORE"] == "${{ github.event.before }}"
        assert step.get("working-directory", ".") == "."


def _suspects(repo: Path, before: str, head: str) -> str:
    env = {**os.environ, "GITHUB_SHA": head}
    result = subprocess.run(
        ["bash", str(SUSPECTS), before], cwd=repo, env=env, capture_output=True, text=True
    )
    assert result.returncode == 0
    return result.stdout.strip()


def _history(tmp_path: Path, count: int) -> tuple[Path, list[str]]:
    repo = tmp_path / "repo"
    repo.mkdir()
    git(repo, "init", "-q")
    shas = []
    for i in range(count):
        git(repo, "commit", "-q", "--allow-empty", "-m", f"c{i}")
        shas.append(subprocess.check_output(["git", "-C", repo, "rev-parse", "HEAD"], text=True))
    return repo, [s.strip() for s in shas]


def test_suspects_are_the_commits_of_the_push_earliest_first(tmp_path):
    repo, (base, first, second) = _history(tmp_path, 3)
    assert _suspects(repo, base, second) == f"::error::suspects: {first} {second}"
    assert _suspects(repo, first, second) == f"::error::suspects: {second}"


def test_suspects_without_a_usable_before_name_the_tested_commit(tmp_path):
    repo, (_, head) = _history(tmp_path, 2)
    for before in ("", "0" * 40, "f" * 40):
        assert _suspects(repo, before, head) == f"::error::suspects: {head}", before


def _coverage_base(tmp_path: Path, event: str, last_known_good: bool) -> str:
    repo = _repo(tmp_path, ["src/atlas/runner.py"])
    if last_known_good:
        git(repo, "update-ref", "refs/remotes/origin/last-known-good", "base")
    env = _env(tmp_path, BASE="base", GITHUB_EVENT_NAME=event)
    run = _step("ci.yml", "tier1", "What changed")["run"]
    subprocess.run([*BASH, run], cwd=repo, env=env, check=True, capture_output=True)
    lines = Path(env["GITHUB_ENV"]).read_text().splitlines()
    value = next(line.split("=", 1)[1] for line in lines if line.startswith("COV_BASE="))
    if value.startswith("HEAD") or value == "base":
        return value
    tag = subprocess.check_output(["git", "-C", repo, "rev-parse", "base"], text=True).strip()
    return "last-known-good" if value == tag else value


def test_changed_line_coverage_after_the_merge_is_since_last_known_good(tmp_path):
    assert _coverage_base(tmp_path / "a", "push", last_known_good=True) == "last-known-good"
    # The branch does not exist yet: the parent commit.
    assert _coverage_base(tmp_path / "b", "push", last_known_good=False) == "HEAD~1"
    assert _coverage_base(tmp_path / "c", "schedule", last_known_good=False) == "HEAD~1"
    # A pull request and a queue entry: their own change, as before.
    assert _coverage_base(tmp_path / "d", "pull_request", last_known_good=True) == "base"
    assert _coverage_base(tmp_path / "e", "merge_group", last_known_good=True) == "base"
    covered = _step("ci.yml", "tier1", "Changed lines covered (at least 85%)")["run"]
    assert '--compare-branch="$COV_BASE"' in covered
