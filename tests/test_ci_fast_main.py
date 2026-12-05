"""FAST-MAIN-1: a build-only check on each pull request, full testing after the merge.

build.yml is the pull request's and the merge queue's compile check; full-testing.yml runs tier1,
api and the public jobs on every push to main and nightly, one round at a time, and each of their
test jobs names the commits of its push as suspects when it fails (Maestro's docs/ci-split.md).
"""

from __future__ import annotations

import importlib.util
import json
import os
import subprocess
import sys
import tempfile
from pathlib import Path

import coverage
import pytest
import yaml
from test_ci_affected import BASH, _env, _repo, _step
from test_ci_gates import git

ROOT = Path(__file__).resolve().parents[1]
WORKFLOWS = ROOT / ".github" / "workflows"
SUSPECTS = ROOT / "scripts" / "ci" / "suspects.sh"
CALLED = ("ci.yml", "api.yml", "public.yml")
RUNS = SUSPECTS.parent / "suspects_runs.py"
_spec = importlib.util.spec_from_file_location("suspects_runs", RUNS)
suspects_runs = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(suspects_runs)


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
        # FAST-MAIN-2: full testing and dispatches only. No pull request and no queue test: those
        # run build.yml alone. The nightly runs only as full testing, so it is not run twice.
        assert set(called) == {"workflow_call", "workflow_dispatch"}, name
        # A newer main never cuts a running round short (Rule 4).
        assert _load(name)["concurrency"]["cancel-in-progress"] is False, name


def test_every_full_testing_test_job_names_its_suspects_on_a_failed_push():
    jobs = [("ci.yml", "tier1"), ("ci.yml", "coverage"), ("api.yml", "api")]
    jobs += [("public.yml", job) for job in ("checks", "python", "go")]
    for name, job in jobs:
        steps = _load(name)["jobs"][job]["steps"]
        step = next(s for s in steps if "scripts/ci/suspects.sh" in s.get("run", ""))
        assert step["if"] == "failure() && github.event_name == 'push'", (name, job)
        assert step["env"]["BEFORE"] == "${{ github.event.before }}"
        # The earlier rounds come from the Actions API, with the job's own token.
        assert step["env"]["GH_TOKEN"] == "${{ github.token }}"
        assert _load(name)["permissions"]["actions"] == "read"
        assert step.get("working-directory", ".") == "."


def _fake_curl(tmp_path: Path, runs: dict | None) -> Path:
    """A `curl` that writes runs as the Actions API's answer to its -o file, or fails (None)."""
    bin_dir = Path(tempfile.mkdtemp(dir=tmp_path))
    curl = bin_dir / "curl"
    if runs is None:
        curl.write_text("#!/bin/sh\nexit 22\n")
    else:
        answer = bin_dir / "runs.json"
        answer.write_text(json.dumps(runs))
        loop = f'while [ $# -gt 0 ]; do [ "$1" = -o ] && cp "{answer}" "$2"; shift; done'
        curl.write_text(f"#!/bin/sh\n{loop}\n")
    curl.chmod(0o755)
    return bin_dir


def _suspects(repo: Path, before: str, head: str, runs: dict | None = None) -> str:
    env = {
        **os.environ,
        "PATH": f"{_fake_curl(repo.parent, runs)}:{os.environ['PATH']}",
        "GITHUB_SHA": head,
        "GITHUB_REPOSITORY": "o/atlas",
        "GITHUB_RUN_ID": "7",
    }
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


def _run(run_id: int, head: str, conclusion: str = "success") -> dict:
    return {"id": run_id, "head_sha": head, "status": "completed", "conclusion": conclusion}


def test_suspects_are_the_commits_of_the_push_earliest_first(tmp_path):
    repo, (base, first, second) = _history(tmp_path, 3)
    assert _suspects(repo, base, second) == f"::error::suspects: {first} {second}"
    assert _suspects(repo, first, second) == f"::error::suspects: {second}"


def test_suspects_include_the_commits_of_a_cancelled_waiting_round(tmp_path):
    repo, (c0, c1, c2, c3, c4) = _history(tmp_path, 5)
    # Run 5 tested c1. Run 6 (push of c2) waited and was replaced by this run (7), which tests
    # c4 after a push from c3: c2, c3 and c4 are all untested until now.
    runs = {
        "workflow_runs": [
            _run(9, "f" * 40),  # newer than this run: ignored
            _run(6, c2, "cancelled"),
            _run(5, c1, "failure"),
            _run(4, c0),
        ]
    }
    assert _suspects(repo, c3, c4, runs) == f"::error::suspects: {c2} {c3} {c4}"
    # A run whose head is not an ancestor (a branch, history rewritten) is passed over.
    runs["workflow_runs"].insert(1, _run(6, "e" * 40))
    assert _suspects(repo, c3, c4, runs) == f"::error::suspects: {c2} {c3} {c4}"


def test_suspects_fall_back_to_the_push_when_no_earlier_round_is_known(tmp_path):
    repo, (c0, c1, c2) = _history(tmp_path, 3)
    assert _suspects(repo, c1, c2, {"workflow_runs": []}) == f"::error::suspects: {c2}"
    assert _suspects(repo, c0, c2, None) == f"::error::suspects: {c1} {c2}"


def test_suspects_without_a_usable_before_name_the_tested_commit(tmp_path):
    repo, (_, head) = _history(tmp_path, 2)
    for before in ("", "0" * 40, "f" * 40):
        assert _suspects(repo, before, head) == f"::error::suspects: {head}", before


def test_earlier_rounds_are_completed_not_cancelled_and_older_newest_first():
    runs = {
        "workflow_runs": [
            _run(3, "a"),
            _run(8, "b"),
            _run(5, "c", "cancelled"),
            {"id": 6, "head_sha": "d", "status": "in_progress", "conclusion": None},
            _run(4, "e", "failure"),
            _run(7, "self"),
        ]
    }
    assert suspects_runs.heads(runs, 7) == ["e", "a"]
    assert suspects_runs.heads({}, 7) == []


def _coverage_base(tmp_path: Path, event: str, last_known_good: bool) -> str:
    repo = _repo(tmp_path, ["src/atlas/runner.py"])
    if last_known_good:
        git(repo, "update-ref", "refs/remotes/origin/last-known-good", "base")
    env = _env(tmp_path, BASE="base", GITHUB_EVENT_NAME=event)
    # TIER1-TIME-2: the coverage gates run in the tier1 coverage job, on both shards' data.
    run = _step("ci.yml", "coverage", "The base of the changed lines")["run"]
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
    covered = _step("ci.yml", "coverage", "Changed lines covered (at least 85%)")["run"]
    assert '--compare-branch="$COV_BASE"' in covered


def test_tier1_runs_in_two_shards_and_one_coverage_job_after_both():
    jobs = _load("ci.yml")["jobs"]
    tier1, combined = jobs["tier1"], jobs["coverage"]
    # TIER1-TIME-2: the post-merge list names `ci / tier1 (1/2)`, `(2/2)` and `ci / tier1 coverage`.
    assert tier1["name"] == "tier1 (${{ matrix.shard }}/2)"
    assert tier1["strategy"] == {"fail-fast": False, "matrix": {"shard": [1, 2]}}
    assert tier1["env"] == {"SHARD": "${{ matrix.shard }}", "SHARDS": 2}
    assert combined["name"] == "tier1 coverage" and combined["needs"] == "tier1"
    # It reports after a failed shard too (a missing shard's data fails it), never skipped.
    assert combined["if"].startswith("${{ !cancelled() && ")
    assert combined["runs-on"] == "ubuntu-latest"
    checkout = combined["steps"][0]
    assert checkout["uses"].startswith("actions/checkout@")
    assert checkout["with"]["fetch-depth"] == 0
    upload = next(s for s in tier1["steps"] if "tier1-coverage" in str(s.get("with")))
    assert upload["with"]["name"] == "tier1-coverage-${{ matrix.shard }}"
    assert upload["with"]["path"] == "${{ runner.temp }}/ev/.coverage"
    assert upload["with"]["include-hidden-files"] is True
    assert upload["if"] == "always() && steps.tests.outcome != 'skipped'"
    download = next(s for s in combined["steps"] if "download-artifact" in s.get("uses", ""))
    assert download["with"] == {"pattern": "tier1-coverage-*", "path": "${{ runner.temp }}/shards"}
    for name in ("Changed lines covered", "Critical campaign files", "Delete and project paths"):
        assert not any(s.get("name", "").startswith(name) for s in tier1["steps"]), name
        assert any(s.get("name", "").startswith(name) for s in combined["steps"]), name


def _shard_data(path: Path, measured: str, lines: list[int]) -> None:
    """A shard's coverage data: lines of the file `measured` on a CI server."""
    path.parent.mkdir(parents=True)
    data = coverage.CoverageData(basename=str(path))
    arcs = [(-1, lines[0]), *zip(lines, lines[1:], strict=False), (lines[-1], -1)]
    data.add_arcs({measured: arcs})
    data.write()


# Where a CI server measured atlas/x.py: its checkout (pytest's pythonpath) or a virtualenv.
MEASURED = {
    1: "/opt/runner/_work/atlas/atlas/src/atlas/x.py",
    2: "/srv/cache/venv/lib/python3.12/site-packages/atlas/x.py",
}


def _combine(tmp_path: Path, shards: dict[int, list[int]]) -> subprocess.CompletedProcess[str]:
    checkout = tmp_path / "checkout"
    (checkout / "src" / "atlas").mkdir(parents=True)
    (checkout / "src" / "atlas" / "x.py").write_text("a = 1\nb = 2\nc = 3\nd = 4\n")
    for shard, lines in shards.items():
        data = tmp_path / "shards" / f"tier1-coverage-{shard}" / ".coverage"
        _shard_data(data, MEASURED[shard], lines)
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    # `uv run --no-editable coverage ...` as this test's Python's coverage.
    (bin_dir / "uv").write_text(f'#!/bin/sh\nshift 2\nexec "{sys.executable}" -m "$@"\n')
    (bin_dir / "uv").chmod(0o755)
    (tmp_path / "ev").mkdir()
    env = {
        k: v for k, v in os.environ.items() if not k.startswith(("COV_CORE", "COVERAGE", "PYTEST"))
    }
    env.update(
        PATH=f"{bin_dir}{os.pathsep}{env['PATH']}",
        RUNNER_TEMP=str(tmp_path),
        EV=str(tmp_path / "ev"),
        COVERAGE_FILE=str(tmp_path / "combined.coverage"),
    )
    run = _step("ci.yml", "coverage", "Both shards' coverage, combined")["run"]
    return subprocess.run([*BASH, run], cwd=checkout, env=env, capture_output=True, text=True)


def test_tier1_coverage_combines_both_shards_as_this_checkout_s_files(tmp_path):
    done = _combine(tmp_path, {1: [1, 2], 2: [4]})
    assert done.returncode == 0, done.stdout + done.stderr
    files = json.loads((tmp_path / "ev" / "coverage.json").read_text())["files"]
    # Two servers' paths, one file of this checkout, both shards' lines.
    assert list(files) == ["src/atlas/x.py"]
    assert files["src/atlas/x.py"]["executed_lines"] == [1, 2, 4]
    assert 'filename="src/atlas/x.py"' in (tmp_path / "ev" / "coverage.xml").read_text()


@pytest.mark.parametrize("missing", [1, 2])
def test_tier1_coverage_fails_when_a_shard_s_data_is_missing(tmp_path, missing):
    done = _combine(tmp_path, {shard: [1] for shard in (1, 2) if shard != missing})
    assert done.returncode == 1
    assert f"tier1 coverage: shard {missing}'s data missing" in done.stdout
    assert not (tmp_path / "ev" / "coverage.json").exists()
