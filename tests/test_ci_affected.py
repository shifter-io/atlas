"""CI-SPLIT-1: scripts/ci/affected.py, what a pull request's run tests, and the steps that use it.

A pull request runs the tests its change can affect; anything the script cannot place runs
everything, and a scope it cannot work out fails the step instead of testing nothing.
"""

from __future__ import annotations

import importlib.util
import os
import re
import shutil
import subprocess
import sys
from pathlib import Path

import pytest
import yaml
from test_ci_gates import git

ROOT = Path(__file__).resolve().parents[1]
SCRIPT = ROOT / "scripts" / "ci" / "affected.py"
PUBLIC_SCOPE = ROOT / "scripts" / "ci" / "public_scope.sh"
WORKFLOWS = ROOT / ".github" / "workflows"
BASH = ("bash", "--noprofile", "--norc", "-eo", "pipefail", "-c")
_spec = importlib.util.spec_from_file_location("affected", SCRIPT)
affected = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(affected)


def _flow(name: str) -> dict:
    return yaml.safe_load((WORKFLOWS / name).read_text())


def _step(flow: str, job: str, name: str) -> dict:
    return next(s for s in _flow(flow)["jobs"][job]["steps"] if s.get("name") == name)


def _areas(*files: str) -> list[str]:
    return affected.scope("areas", list(files))


@pytest.mark.parametrize(
    ("files", "python", "go"),
    [
        (["docs/x.md", "README.md", "LICENSE"], False, False),
        (["api/README.md", "api/internal/server/NOTES.md"], False, False),
        # tier1's tests read api/ files too (its SQL, fixtures, Go sources): not its Markdown.
        (["api/internal/server/x.go"], True, True),
        (["api/fixtures/answer.md"], True, True),
        (["api/go.sum"], True, True),
        (["src/atlas/runner.py"], True, False),
        (["src/atlas/calculated/schema.sql"], True, True),
        (["configs/pricing/catalog.toml"], True, True),
        (["formulas/x.json"], True, True),
        (["docs/onboarding.html"], True, False),
        (["tests/fixtures/campaign-data/x.md"], True, False),
        (["uv.lock"], True, False),
        (["pyproject.toml"], True, False),
        ([".github/workflows/ci.yml"], True, True),
        (["scripts/ci/timing.py"], True, True),
        # Nothing to compare: everything.
        ([], True, True),
    ],
)
def test_the_areas_follow_tier1s_and_the_apis_rules(files, python, go):
    assert _areas(*files) == [f"python={str(python).lower()}", f"go={str(go).lower()}"]


def _tree(root: Path, files: dict[str, str]) -> Path:
    for name, text in files.items():
        (root / name).parent.mkdir(parents=True, exist_ok=True)
        (root / name).write_text(text)
    return root


TREE = {
    "src/atlas/__init__.py": "",
    "src/atlas/a.py": "def f():\n    return 1\n",
    "src/atlas/b.py": "from . import a\n",
    "src/atlas/c.py": "",
    "src/atlas/d.py": "",
    "src/atlas/sub/__init__.py": "",
    "src/atlas/sub/e.py": "from ..d import x\n",
    "src/atlas/campaign/__init__.py": "",
    "src/atlas/campaign/scope.py": "",
    "src/atlas/campaign/do_api.py": "",
    "tests/conftest.py": "import helpers\n",
    "tests/helpers.py": "from atlas import c\n",
    "tests/test_b.py": "import atlas.b\n",
    "tests/test_e.py": "def test():\n    from atlas.sub import e\n",
    "tests/test_patched.py": "PATCH = 'atlas.a.f'\n",
    "tests/test_alone.py": "def test():\n    pass\n",
    "tests/test_runs.py": "import subprocess\n",
    "tests/test_campaign_scope.py": "from atlas.campaign import scope\n",
    "tests/test_do_api.py": "import atlas.campaign.do_api\n",
    "tests/test_reads_api.py": "SQL = ROOT / 'api' / 'sql' / 'x.sql'\n",
    "tests/test_reads_fixture.py": "from api_cases import CASES\n",
    "tests/api_cases.py": "CASES = 'api/fixtures/cases.json'\n",
    "tests/test_routes.py": "URL = '/admin/api/health'\n",
}


def _scope(tmp_path: Path, *files: str) -> list[str] | str:
    return affected.python_scope(list(files), _tree(tmp_path, TREE))


def test_a_module_runs_the_tests_that_import_it_directly_or_not(tmp_path):
    # test_b imports b, which imports a; test_patched names a in a string.
    expected = ["tests/test_b.py", "tests/test_patched.py", "tests/test_runs.py"]
    assert _scope(tmp_path, "src/atlas/a.py") == sorted(expected)
    # A function-level import, and a relative import from a subpackage.
    assert "tests/test_e.py" in _scope(tmp_path, "src/atlas/d.py")


def test_an_api_file_runs_the_tests_that_read_api_files_and_the_always_set(tmp_path):
    readers = ["tests/test_reads_api.py", "tests/test_reads_fixture.py", "tests/test_runs.py"]
    for changed in ("api/fixtures/cases.json", "api/internal/store/migrations/1.sql", "api/x.go"):
        assert _scope(tmp_path, changed) == readers, changed
    # With a module: both; the API's Markdown alone reads nothing, and a URL is no api/ path.
    both = sorted([*readers, "tests/test_b.py", "tests/test_patched.py"])
    assert _scope(tmp_path, "api/x.go", "src/atlas/a.py") == both
    only_a = ["tests/test_b.py", "tests/test_patched.py", "tests/test_runs.py"]
    assert _scope(tmp_path, "api/README.md", "src/atlas/a.py") == only_a


def test_the_repositorys_api_readers_run_on_an_api_change():
    scope = affected.python_scope(["api/fixtures/measured/head-v4-browser-scores.json"], ROOT)
    for name in ("test_calc_network_target_scores", "test_dbserver", "test_calc_api_head"):
        assert f"tests/{name}.py" in scope, name


def test_a_test_file_alone_runs_itself_and_the_always_set(tmp_path):
    expected = ["tests/test_alone.py", "tests/test_runs.py"]
    assert _scope(tmp_path, "tests/test_alone.py", "docs/x.md") == sorted(expected)


@pytest.mark.parametrize(
    "changed",
    [
        "src/atlas/c.py",  # conftest reaches it through helpers
        "src/atlas/__init__.py",  # every atlas module's parent
        "tests/helpers.py",
        "tests/conftest.py",
        "tests/fixtures/data.json",
        "src/atlas/schema.sql",
        "scripts/benchmark.py",
        "configs/x.toml",
        "uv.lock",
        ".github/workflows/ci.yml",
        "docs/onboarding.html",
    ],
)
def test_anything_tests_can_read_that_is_not_a_reachable_module_runs_everything(tmp_path, changed):
    assert _scope(tmp_path, "src/atlas/a.py", changed) == affected.ALL


def test_the_whole_file_coverage_gate_runs_in_every_full_testing_round():
    gate = _step(
        "ci.yml", "coverage", "Delete and project paths fully covered (lines and branches)"
    )
    # Never on a pull request (none reaches full testing), whose scope may be narrowed.
    assert gate["if"] == "github.event_name != 'pull_request'"
    # Why that is safe: a change to a file it measures tests everything, so runs the gate too.
    targets = re.findall(r"src/atlas/[\w/]+\.py", gate["run"])
    assert targets
    for path in targets:
        assert affected.python_scope([path], ROOT) == affected.ALL, path


def test_every_test_file_of_the_repository_parses():
    mods = affected.py_modules(ROOT)
    graph = {name: affected.imports(name, path, mods) for name, path in mods.items()}
    assert "atlas.campaign.scope" in graph["test_campaign_scope"]
    # Every test loads conftest, and conftest imports atlas.
    assert affected.python_scope(["src/atlas/__init__.py"], ROOT) == affected.ALL


PACKAGES = {
    "cmd/siteapi": ("m/cmd/siteapi", {"m/internal/server", "fmt"}),
    "internal/server": ("m/internal/server", {"m/internal/jsnum"}),
    "internal/jsnum": ("m/internal/jsnum", set()),
    "internal/model": ("m/internal/model", {"m/internal/jsnum"}),
    "internal/pyjson": ("m/internal/pyjson", set()),
}


@pytest.mark.parametrize(
    ("files", "expected"),
    [
        (["api/cmd/siteapi/main.go"], ["./cmd/siteapi"]),
        (
            ["api/internal/jsnum/num_test.go"],
            ["./cmd/siteapi", "./internal/jsnum", "./internal/model", "./internal/server"],
        ),
        (
            ["api/internal/pyjson/x.go", "api/README.md", "src/atlas/runner.py"],
            ["./internal/pyjson"],
        ),
        (["api/go.mod"], affected.ALL),
        (["api/internal/server/testdata/answer.json"], affected.ALL),
        (["api/internal/gone/x.go"], affected.ALL),
        (["api/internal/pyjson/x.go", "src/atlas/calculated/schema.sql"], affected.ALL),
        (["api/internal/pyjson/x.go", ".github/workflows/api.yml"], affected.ALL),
    ],
)
def test_a_go_package_runs_with_every_package_importing_it(files, expected):
    assert affected.go_scope(files, PACKAGES) == expected


def test_go_list_lines_become_packages_by_directory(tmp_path, monkeypatch):
    out = (
        f"{tmp_path}/cmd/x\tm/cmd/x\tm/internal/y fmt  m/internal/z\n"
        f"{tmp_path}/internal/y\tm/internal/y\t  \n"
    )
    calls = []

    def run(cmd, **kwargs):
        calls.append(cmd)
        return subprocess.CompletedProcess(cmd, 0, stdout=out)

    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(affected.subprocess, "run", run)
    assert affected.go_packages() == {
        "cmd/x": ("m/cmd/x", {"m/internal/y", "fmt", "m/internal/z"}),
        "internal/y": ("m/internal/y", set()),
    }
    assert calls[0][:3] == ["go", "list", "-f"]
    # An empty change tests everything, without asking Go.
    assert affected.scope("go", []) == affected.ALL and len(calls) == 1


def _repo(tmp_path: Path, files: list[str]) -> Path:
    repo = tmp_path / "repo"
    repo.mkdir(parents=True)
    git(repo, "init", "-q")
    (repo / "README.md").write_text("base\n")
    git(repo, "add", ".")
    git(repo, "commit", "-qm", "base")
    git(repo, "tag", "base")
    _tree(repo, {name: "head\n" for name in files})
    git(repo, "add", ".")
    git(repo, "commit", "-qm", "head")
    (repo / "scripts" / "ci").mkdir(parents=True, exist_ok=True)
    shutil.copy(SCRIPT, repo / "scripts" / "ci" / "affected.py")
    shutil.copy(PUBLIC_SCOPE, repo / "scripts" / "ci" / "public_scope.sh")
    return repo


def test_the_script_prints_the_areas_and_fails_when_the_change_cannot_be_listed(tmp_path):
    repo = _repo(tmp_path, ["api/internal/server/x.go"])
    run = [sys.executable, "scripts/ci/affected.py"]
    ok = subprocess.run([*run, "areas", "base"], cwd=repo, capture_output=True, text=True)
    assert ok.returncode == 0 and ok.stdout == "python=true\ngo=true\n"
    bad = subprocess.run([*run, "areas", "no-such-base"], cwd=repo, capture_output=True, text=True)
    assert bad.returncode != 0 and bad.stdout == ""
    usage = subprocess.run([*run, "everything", "base"], cwd=repo, capture_output=True, text=True)
    assert usage.returncode == 2


def _env(tmp_path: Path, **extra: str) -> dict[str, str]:
    tmp_path.mkdir(parents=True, exist_ok=True)
    files = {
        name: tmp_path / name.lower()
        for name in ("GITHUB_ENV", "GITHUB_STEP_SUMMARY", "GITHUB_OUTPUT")
    }
    for path in files.values():
        path.touch()
    return {
        # Not the CI job's own shard: public_scope.sh writes its summary only as shard 1.
        **{k: v for k, v in os.environ.items() if k != "SHARD"},
        **{k: str(v) for k, v in files.items()},
        "RUNNER_TEMP": str(tmp_path),
        **extra,
    }


def test_tier1_tests_a_pull_request_only_when_its_change_can_touch_them(tmp_path):
    run = _step("ci.yml", "tier1", "What changed")["run"]
    for i, (files, event, code) in enumerate(
        [
            (["docs/x.md", "api/internal/server/NOTES.md"], "pull_request", "false"),
            (["src/atlas/runner.py"], "pull_request", "true"),
            (["docs/x.md"], "merge_group", "true"),
            (["docs/x.md"], "workflow_dispatch", "true"),
        ]
    ):
        repo = _repo(tmp_path / str(i), files)
        env = _env(tmp_path / str(i), BASE="base", GITHUB_EVENT_NAME=event)
        subprocess.run([*BASH, run], cwd=repo, env=env, check=True, capture_output=True)
        assert f"CODE={code}" in Path(env["GITHUB_ENV"]).read_text(), (files, event)
    repo = _repo(tmp_path / "bad", ["src/atlas/runner.py"])
    env = _env(tmp_path / "bad", BASE="no-such-base", GITHUB_EVENT_NAME="pull_request")
    assert subprocess.run([*BASH, run], cwd=repo, env=env, capture_output=True).returncode != 0
    assert "CODE=" not in Path(env["GITHUB_ENV"]).read_text()


def _stubbed(tmp_path: Path, output: str, status: int = 0) -> Path:
    """A checkout whose affected.py prints output and exits with status, with the real
    shard.py and three test files; `uv run` runs python3."""
    stub = f"import sys\nsys.stdout.write({output!r})\nsys.exit({status})\n"
    tests = {f"tests/test_{name}.py": "" for name in "abc"}
    _tree(tmp_path, {"scripts/ci/affected.py": stub, "api/.keep": "", **tests})
    shutil.copy(SCRIPT.parent / "shard.py", tmp_path / "scripts" / "ci" / "shard.py")
    uv = tmp_path / "bin" / "uv"
    uv.parent.mkdir()
    uv.write_text('#!/bin/sh\nshift 3\nexec python3 "$@"\n')
    uv.chmod(0o755)
    return tmp_path


@pytest.mark.parametrize(
    ("output", "narrow"),
    [
        ("ALL\n", False),
        ("", False),
        ("tests/test_a.py\ntests/test_b.py\n", True),
    ],
)
def test_tier1_runs_a_listed_scope_and_every_test_otherwise(tmp_path, output, narrow):
    root = _stubbed(tmp_path, output)
    run = _step("ci.yml", "tier1", "What this run tests")["run"]
    shards = []
    for shard in ("1", "2"):
        env = _env(
            tmp_path / shard, BASE="base", GITHUB_EVENT_NAME="pull_request", EV=str(tmp_path)
        )
        env.update(SHARD=shard, SHARDS="2", PATH=f"{root / 'bin'}{os.pathsep}{env['PATH']}")
        subprocess.run([*BASH, run], cwd=root, env=env, check=True, capture_output=True)
        assert ("PY_NARROW=true" in Path(env["GITHUB_ENV"]).read_text()) is narrow
        assert "tier1 tests:" in Path(env["GITHUB_STEP_SUMMARY"]).read_text()
        shards.append((tmp_path / "tests.txt").read_text().split())
    if narrow:
        # Each shard runs the listed files it holds, or, holding none, its whole share.
        listed = {"tests/test_a.py", "tests/test_b.py"}
        assert all(files for files in shards)
        assert listed <= set(shards[0] + shards[1])
    else:
        # TIER1-TIME-2: every test file in exactly one shard.
        assert sorted(shards[0] + shards[1]) == [f"tests/test_{name}.py" for name in "abc"]


def test_tier1_fails_when_its_scope_fails_and_runs_the_list_in_both_pytest_runs(tmp_path):
    root = _stubbed(tmp_path, "tests/test_a.py\n", status=1)
    env = _env(tmp_path, BASE="base", GITHUB_EVENT_NAME="pull_request", EV=str(tmp_path))
    env.update(SHARD="1", SHARDS="2", PATH=f"{root / 'bin'}{os.pathsep}{env['PATH']}")
    run = _step("ci.yml", "tier1", "What this run tests")["run"]
    assert subprocess.run([*BASH, run], cwd=root, env=env, capture_output=True).returncode != 0
    assert "PY_NARROW" not in Path(env["GITHUB_ENV"]).read_text()
    # A failed shard script fails the step too, never an empty list (every test).
    good = _stubbed(tmp_path / "good", "ALL\n")
    (good / "scripts" / "ci" / "shard.py").write_text("import sys\nsys.exit(2)\n")
    env["PATH"] = f"{good / 'bin'}{os.pathsep}{env['PATH']}"
    assert subprocess.run([*BASH, run], cwd=good, env=env, capture_output=True).returncode != 0
    tests = _step("ci.yml", "tier1", "Checks in the background, tests in parallel")["run"]
    # The parallel run and the serial collection leave out the other shards' files; the
    # serial set runs the files that hold serial tests, or else the shard's.
    assert tests.count('"${ignored[@]}"') == 2
    assert 'serial_files=("${selected[@]}")' in tests
    assert 'mapfile -t selected < "$EV/tests.txt"' in tests


def _shard_args(tmp_path: Path, listed: str) -> subprocess.CompletedProcess[str]:
    """The tests step's shard selection on a checkout of tests a to c, then its --ignore list."""
    block = _step("ci.yml", "tier1", "Checks in the background, tests in parallel")["run"]
    start = block.index("mapfile -t selected")
    check = block[start : block.index("\ndone\n", start) + len("\ndone\n")]
    _tree(tmp_path, {f"tests/test_{name}.py": "" for name in "abc"})
    (tmp_path / "tests.txt").write_text(listed)
    env = {**os.environ, "EV": str(tmp_path), "SHARD": "2"}
    script = check + 'printf "%s\\n" "${ignored[@]}"\n'
    return subprocess.run([*BASH, script], cwd=tmp_path, env=env, capture_output=True, text=True)


def test_tier1_never_runs_an_empty_shard_as_every_test(tmp_path):
    for i, listed in enumerate(("", "\n")):
        done = _shard_args(tmp_path / str(i), listed)
        assert done.returncode == 1 and "no test files in shard 2" in done.stdout


def test_tier1_leaves_out_every_test_file_of_the_other_shard(tmp_path):
    done = _shard_args(tmp_path, "tests/test_b.py\n")
    assert done.returncode == 0, done.stderr
    assert done.stdout.split() == ["--ignore=tests/test_a.py", "--ignore=tests/test_c.py"]


@pytest.mark.parametrize(
    ("output", "narrow"),
    [
        ("ALL\n", False),
        ("", False),
        ("./cmd/siteapi\n./internal/server\n", False),
        ("./internal/build\n", False),
        ("./cmd/siteapi\n./internal/pyjson\n", True),
    ],
)
def test_api_narrows_only_without_the_packages_of_the_measurement_tests(tmp_path, output, narrow):
    root = _stubbed(tmp_path, output)
    env = _env(tmp_path, BASE="base", GITHUB_EVENT_NAME="pull_request")
    run = _step("api.yml", "api", "What this run tests")["run"]
    subprocess.run([*BASH, run], cwd=root / "api", env=env, check=True, capture_output=True)
    written = Path(env["GITHUB_ENV"]).read_text()
    assert ("GO_NARROW=true" in written) is narrow
    if narrow:
        assert "GO_PKGS=./cmd/siteapi ./internal/pyjson" in written
    assert "api Go tests:" in Path(env["GITHUB_STEP_SUMMARY"]).read_text()


def test_api_fails_when_its_scope_fails_and_the_queue_tests_everything(tmp_path):
    root = _stubbed(tmp_path, "./cmd/siteapi\n", status=1)
    run = _step("api.yml", "api", "What this run tests")["run"]
    env = _env(tmp_path, BASE="base", GITHUB_EVENT_NAME="pull_request")
    assert (
        subprocess.run([*BASH, run], cwd=root / "api", env=env, capture_output=True).returncode != 0
    )
    for event in ("merge_group", "schedule", "workflow_dispatch"):
        env = _env(tmp_path / event, BASE="base", GITHUB_EVENT_NAME=event)
        subprocess.run([*BASH, run], cwd=root / "api", env=env, check=True, capture_output=True)
        assert "GO_NARROW" not in Path(env["GITHUB_ENV"]).read_text()


def test_the_measurement_steps_skip_only_on_a_narrowed_scope():
    api = _flow("api.yml")["jobs"]["api"]
    for name in (
        "go test, the latency test alone (database)",
        "go test, the page latency test alone (database)",
    ):
        step = next(s for s in api["steps"] if s.get("name") == name)
        assert step["if"].endswith("&& env.GO_NARROW != 'true'")
    tests = next(s for s in api["steps"] if s.get("id") == "tests")["run"]
    assert (
        'if [ "${GO_NARROW:-}" = true ]; then full=false; read -ra pkgs <<< "$GO_PKGS"; fi' in tests
    )


@pytest.mark.parametrize(
    ("files", "event", "skip_python", "skip_go"),
    [
        (["docs/x.md"], "pull_request", True, True),
        (["api/internal/server/NOTES.md"], "pull_request", True, True),
        (["api/internal/server/x.go"], "pull_request", False, False),
        (["src/atlas/runner.py"], "pull_request", False, True),
        (["docs/x.md"], "schedule", False, False),
        (["docs/x.md"], "workflow_dispatch", False, False),
    ],
)
def test_public_skips_only_the_area_a_pull_request_cannot_touch(
    tmp_path, files, event, skip_python, skip_go
):
    repo = _repo(tmp_path, files)
    for area, skip in (("python", skip_python), ("go", skip_go)):
        env = _env(tmp_path / area, BASE="base", GITHUB_EVENT_NAME=event)
        subprocess.run(
            ["bash", "scripts/ci/public_scope.sh", area],
            cwd=repo,
            env=env,
            check=True,
            capture_output=True,
        )
        assert ("SKIP=true" in Path(env["GITHUB_ENV"]).read_text()) is skip, area
        assert f"public-{area}:" in Path(env["GITHUB_STEP_SUMMARY"]).read_text()


def test_public_fails_when_the_decision_fails_and_its_steps_follow_it(tmp_path):
    repo = _repo(tmp_path, ["src/atlas/runner.py"])
    env = _env(tmp_path, BASE="no-such-base", GITHUB_EVENT_NAME="pull_request")
    result = subprocess.run(
        ["bash", "scripts/ci/public_scope.sh", "python"], cwd=repo, env=env, capture_output=True
    )
    assert result.returncode != 0 and "SKIP" not in Path(env["GITHUB_ENV"]).read_text()
    public = _flow("public.yml")["jobs"]
    for job, area in (("python", "python"), ("go", "go")):
        steps = public[job]["steps"]
        scope = next(i for i, s in enumerate(steps) if s.get("name") == "What this run tests")
        assert steps[scope]["run"] == f"scripts/ci/public_scope.sh {area}"
        # Every step after the decision follows it: none runs a test on a skipped area. The
        # suspects step only annotates a failed push (FAST-MAIN-1), which never skips.
        after = [s for s in steps[scope + 1 :] if "suspects.sh" not in s.get("run", "")]
        assert all(s.get("if") == "env.SKIP != 'true'" for s in after), job
