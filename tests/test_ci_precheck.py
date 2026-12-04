"""PRECHECK-1: scripts/ci/precheck.py picks the checks a change needs and runs CI's own commands."""

from __future__ import annotations

import importlib.util
import re
import subprocess
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
_spec = importlib.util.spec_from_file_location("ci_precheck", ROOT / "scripts/ci/precheck.py")
pc = importlib.util.module_from_spec(_spec)
sys.modules["ci_precheck"] = pc  # dataclasses read their module's namespace
_spec.loader.exec_module(pc)

EVERY = {"all", "python", "api", "coverage"}

FAKE_CI = """
env:
  PYTHON_VERSION: 3.12.14
  FROM_EVENT: ${{ github.sha }}
jobs:
  tier1:
    steps:
      - uses: actions/checkout@v7
      - name: Privacy (fake)
        run: test -n "$BASE" && test -d "$EV" && test "$PYTHON_VERSION" = 3.12.14
      - name: No AI attribution in commit messages
        run: test -z "$FROM_EVENT"
      - name: Neutral wording
        run: "true"
      - name: Commit identities
        run: "true"
      - name: No secrets in the commits
        run: test -n "$GITLEAKS"
      - name: Checks in the background, tests in parallel
        run: |
          complexity() {
            echo complex
          }
          background ruff true
          background ruff-format true
          background complexity complexity
          background limits true
      - name: Changed lines covered (at least 85%)
        run: grep -q coverage "$EV/coverage.xml"
"""
FAKE_API = """
jobs:
  api:
    defaults:
      run:
        working-directory: api
    steps:
      - name: Checks in the background, tests in parallel (database)
        run: |
          gofmt_check() { pwd | grep -q '/api$'; }
          background gofmt gofmt_check
          background vet false
"""


def line(out: str, status: str, name: str) -> bool:
    """`out` has the summary line of check `name` with `status`."""
    return re.search(rf"^{status} +{name}(:|$)", out, re.M) is not None


def git(repo: Path, *args: str) -> str:
    ident = ["-c", "user.name=t", "-c", "user.email=t@users.noreply.github.com"]
    done = subprocess.run(
        ["git", "-C", str(repo), *ident, *args], check=True, capture_output=True, text=True
    )
    return done.stdout


def write(root: Path, name: str, text: str = "x\n") -> None:
    path = root / name
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")


@pytest.fixture
def repo(tmp_path: Path) -> Path:
    """A repository with fake workflows on main and a branch `task` checked out."""
    write(tmp_path, pc.CI, FAKE_CI)
    write(tmp_path, pc.API, FAKE_API)
    write(tmp_path, "api/go.mod", "module x\n")
    git(tmp_path, "init", "-q", "-b", "main")
    git(tmp_path, "add", "-A")
    git(tmp_path, "commit", "-qm", "base")
    git(tmp_path, "switch", "-qc", "task")
    return tmp_path


@pytest.mark.parametrize(
    ("files", "expected"),
    [
        (["docs/guide.html", "README.md", "LICENSE", "api/FIELDS.md"], {"all"}),
        (["src/atlas/storage.py"], {"all", "python", "coverage"}),
        (["tests/test_x.py", "scripts/x.sh", "pyproject.toml", "uv.lock"], {"all", "python"}),
        (["api/internal/build/x.go", "docs/x.md"], {"all", "api"}),
        (["configs/regions.yaml"], EVERY),
        ([".github/workflows/ci.yml", "src/atlas/x.py"], EVERY),
        ([], EVERY),
        (None, EVERY),
    ],
)
def test_areas_follow_the_changed_files(files, expected):
    assert pc.areas(files) == expected


def test_changed_files_are_the_commits_and_the_uncommitted_ones(repo):
    write(repo, "src/atlas/a.py")
    git(repo, "add", "-A")
    git(repo, "commit", "-qm", "a")
    write(repo, "docs/b.md")
    write(repo, "api/go.mod", "module y\n")
    assert pc.find_base(repo, "main") == "main"
    assert pc.changed_files(repo, "main") == ["api/go.mod", "docs/b.md", "src/atlas/a.py"]


def test_no_history_or_no_base_fails_open(repo, tmp_path_factory):
    plain = tmp_path_factory.mktemp("synced")
    assert pc.find_base(plain, "origin/main") is None
    assert pc.find_base(repo, "origin/main") is None
    assert pc.changed_files(repo, None) is None
    assert pc.changed_files(repo, "no-such-ref") is None
    assert pc.areas(pc.changed_files(plain, None)) == EVERY


@pytest.mark.parametrize("check", pc.CHECKS, ids=lambda c: c.name)
def test_every_check_is_a_command_of_the_real_workflows(check):
    script, _, cwd = pc.step_script(ROOT, check.workflow, check.step)
    if check.background:
        script = pc.background_script(script, check.background)
    subprocess.run(["bash", "-n", "-c", script], check=True)
    assert check.name in pc.HINTS
    assert cwd == (ROOT / "api" if check.area == "api" else ROOT)


def test_the_commands_are_read_not_copied():
    ci = pc.step_script(ROOT, pc.CI, pc.CI_CHECKS)[0]
    assert "ruff check --select C901" in pc.background_script(ci, "complexity")
    assert "complexity() {" in pc.background_script(ci, "complexity")
    assert "limits_check.py" in pc.background_script(ci, "limits")
    api = pc.step_script(ROOT, pc.API, pc.API_CHECKS)[0]
    assert "gofmt -l" in pc.background_script(api, "gofmt")
    assert pc.background_script(api, "vet") == "go vet ./..."
    assert "--fail-under=85" in pc.step_script(ROOT, pc.CI, pc.COVERAGE_STEP)[0]


def test_one_line_functions_and_missing_names():
    block = "f() { echo one; }\ng() {\n  echo two\n}\nbackground a f x\nbackground b g\n"
    assert pc.background_script(block, "a") == "f() { echo one; }\nf x"
    assert pc.background_script(block, "b") == "g() {\n  echo two\n}\ng"
    with pytest.raises(LookupError):
        pc.background_script(block, "c")
    with pytest.raises(LookupError):
        pc.step_script(ROOT, pc.CI, "No such step")


def test_the_precheck_line_names_the_script():
    agents = (ROOT / "AGENTS.md").read_text(encoding="utf-8")
    assert re.search(r"^Precheck: `scripts/precheck\.sh`$", agents, re.M)
    assert (ROOT / "scripts/precheck.sh").stat().st_mode & 0o111
    # precheck.sh reads tier1's Python from this line.
    ci = (ROOT / pc.CI).read_text(encoding="utf-8")
    assert re.search(r"^  PYTHON_VERSION: \S+$", ci, re.M)


def test_a_check_passes_fails_or_is_not_checked(repo, monkeypatch):
    monkeypatch.setenv("GITLEAKS", str(repo / pc.CI))
    by_name = {c.name: c for c in pc.CHECKS}
    assert pc.run_check(repo, by_name["privacy"], "main").status == "ok"
    assert pc.run_check(repo, by_name["attribution"], "main").status == "ok"
    assert pc.run_check(repo, by_name["secrets"], "main").status == "ok"
    assert pc.run_check(repo, by_name["complexity"], "main").status == "ok"
    monkeypatch.setattr(pc.shutil, "which", lambda name: "/bin/true")
    assert pc.run_check(repo, by_name["gofmt"], "main").status == "ok"
    vet = pc.run_check(repo, by_name["vet"], "main")
    assert (vet.status, vet.note) == ("FAIL", pc.HINTS["vet"])
    assert pc.run_check(repo, by_name["privacy"], None).status == "not checked"
    monkeypatch.setattr(pc.shutil, "which", lambda name: None)
    assert pc.run_check(repo, by_name["gofmt"], "main").note == "Go is not installed here"
    monkeypatch.delenv("GITLEAKS")
    assert "gitleaks" in pc.run_check(repo, by_name["secrets"], "main").note


def test_a_check_that_hangs_times_out(repo, monkeypatch):
    monkeypatch.setattr(pc, "TIMEOUT_S", 0.5)
    assert pc.run_bash("sleep 5", repo, {"PATH": "/usr/bin:/bin"}) == (124, "timed out after 0.5 s")


def test_tests_for_the_changed_modules(tmp_path):
    write(tmp_path, "src/atlas/pkg/__init__.py")
    write(tmp_path, "src/atlas/pkg/mod.py")
    write(tmp_path, "src/atlas/pkg/lone.py")
    write(tmp_path, "tests/test_a.py", "from atlas.pkg import (\n    other,\n    mod,\n)\n")
    write(tmp_path, "tests/test_b.py", "import atlas.pkg.modx\nfrom atlas.pkg.sub import y\n")
    write(tmp_path, "tests/test_c.py", "from atlas import pkg\n")
    write(tmp_path, "tests/helpers.py", "import atlas.pkg.lone\n")
    files = [
        "src/atlas/pkg/mod.py",
        "src/atlas/pkg/__init__.py",
        "src/atlas/gone.py",
        "tests/test_b.py",
    ]
    assert pc.tests_for(tmp_path, files) == (
        ["tests/test_a.py", "tests/test_b.py", "tests/test_c.py"],
        [],
    )
    assert pc.tests_for(tmp_path, ["src/atlas/pkg/lone.py"]) == ([], ["src/atlas/pkg/lone.py"])


def test_coverage_is_judged_only_where_it_can_be(repo, monkeypatch):
    write(repo, "src/atlas/m.py")
    write(repo, "tests/test_m.py", "import atlas.m\n")
    files = ["src/atlas/m.py"]
    assert pc.coverage(repo, files, None).status == "not checked"
    write(repo, "src/atlas/n.py")
    assert "src/atlas/n.py" in pc.coverage(repo, ["src/atlas/n.py"], "main").note
    # A deleted module alone: no test to run, never pytest with no paths (the whole suite).
    monkeypatch.setattr(pc, "run_bash", lambda *a: pytest.fail("ran a command"))
    gone = pc.coverage(repo, ["src/atlas/gone.py"], "main")
    assert (gone.status, gone.note) == ("not checked", "no test file to run for the change")
    monkeypatch.undo()
    monkeypatch.setattr(pc, "MAX_TEST_FILES", 0)
    assert pc.coverage(repo, files, "main").note == "1 test files name the change"
    monkeypatch.setattr(pc, "MAX_TEST_FILES", 40)
    runs: list[tuple[int, str]] = []
    monkeypatch.setattr(pc, "run_bash", lambda script, cwd, env: runs.pop(0))
    runs[:] = [(1, "E")]
    assert pc.coverage(repo, files, "main").note == "the tests of the changed code fail"
    runs[:] = [(0, "SKIPPED " + pc.DB_SKIP)]
    assert pc.coverage(repo, files, "main").note == "its tests need the database"
    runs[:] = [(0, ""), (1, "70%")]
    assert pc.coverage(repo, files, "main").status == "FAIL"
    runs[:] = [(0, ""), (0, "")]
    assert pc.coverage(repo, files, "main").status == "ok"


def test_coverage_runs_tier1s_floor_on_the_report(repo, monkeypatch):
    write(repo, "src/atlas/m.py")
    write(repo, "tests/test_m.py", "import atlas.m\n")
    seen = []

    def fake(script, cwd, env):
        seen.append(script)
        # tier1's step compares with COV_BASE (FAST-MAIN-1): the change's own base here.
        assert env["COV_BASE"] == env["BASE"] == "main"
        Path(env["EV"], "coverage.xml").write_text("coverage", encoding="utf-8")
        return 0, ""

    monkeypatch.setattr(pc, "run_bash", fake)
    assert pc.coverage(repo, ["src/atlas/m.py"], "main").status == "ok"
    assert seen[0].startswith(pc.PYTEST) and seen[0].endswith("tests/test_m.py")
    assert seen[1].endswith('grep -q coverage "$EV/coverage.xml"')


def test_report_lists_every_result(capsys):
    results = [
        pc.Result("ruff", "ok"),
        pc.Result("vet", "FAIL", "fix it", "vet: bad\n"),
        pc.Result("privacy", "not checked", "no git"),
    ]
    assert pc.report(results) == 1
    out = capsys.readouterr().out
    assert "----- vet -----\nvet: bad" in out
    assert line(out, "FAIL", "vet: fix it")
    assert "not checked here, CI runs them: privacy" in out
    assert pc.report(results[:1]) == 0
    assert "no failure in 1 checks" in capsys.readouterr().out


def test_main_on_a_docs_change_runs_the_checks_of_every_change(repo, monkeypatch, capsys):
    monkeypatch.setenv("GITLEAKS", str(repo / pc.CI))
    write(repo, "docs/x.md")
    git(repo, "add", "-A")
    git(repo, "commit", "-qm", "docs")
    assert pc.main(["--root", str(repo), "--base", "main"]) == 0
    out = capsys.readouterr().out
    assert "1 changed files; areas: all" in out
    assert line(out, "ok", "secrets") and "ruff" not in out


def test_main_without_history_runs_everything(repo, monkeypatch, capsys):
    monkeypatch.setattr(pc.shutil, "which", lambda name: None)
    synced = repo / "synced"
    synced.mkdir()
    for name in (pc.CI, pc.API, "api/go.mod"):
        write(synced, name, (repo / name).read_text(encoding="utf-8"))
    assert pc.main(["--root", str(synced)]) == 0
    out = capsys.readouterr().out
    assert "cannot list the changed files" in out
    assert line(out, "ok", "ruff") and line(out, "not checked", "limits")
    assert line(out, "not checked", "coverage") and line(out, "not checked", "vet")


def run_commit(repo: Path, name: str = "src/atlas/up.py") -> None:
    """The commit maestro-run makes of the uploaded working tree on top of HEAD."""
    write(repo, name)
    git(repo, "add", "-A")
    run_ident = ["-c", "user.name=maestro-run", "-c", "user.email=maestro-run@localhost"]
    git(repo, *run_ident, "commit", "-qm", "maestro-run: working tree")


def subject(repo: Path) -> str:
    return git(repo, "log", "-1", "--format=%s").strip()


def test_maestro_runs_commit_is_set_aside_and_its_files_kept(repo):
    write(repo, "docs/mine.md")
    git(repo, "add", "-A")
    git(repo, "commit", "-qm", "mine")
    run_commit(repo)
    assert pc.set_aside_run_commit(repo) is True
    assert subject(repo) == "mine"
    assert (repo / "src/atlas/up.py").exists()
    assert pc.changed_files(repo, "main") == ["docs/mine.md", "src/atlas/up.py"]
    assert pc.set_aside_run_commit(repo) is False  # only the one commit, never the worker's


def test_a_workers_own_commit_or_no_git_is_left_alone(repo, tmp_path_factory):
    write(repo, "docs/mine.md")
    git(repo, "add", "-A")
    git(repo, "commit", "-qm", "maestro-run: working tree")  # same subject, the worker's address
    assert pc.set_aside_run_commit(repo) is False
    assert subject(repo) == "maestro-run: working tree"
    assert pc.set_aside_run_commit(tmp_path_factory.mktemp("synced")) is False


def test_main_sets_the_commit_aside_before_the_checks(repo, monkeypatch, capsys):
    seen = []

    def fake_check(root, check, base):
        seen.append(subject(root))
        return pc.Result(check.name, "ok")

    monkeypatch.setattr(pc, "run_check", fake_check)
    run_commit(repo, "docs/up.md")
    assert pc.main(["--root", str(repo), "--base", "main"]) == 0
    out = capsys.readouterr().out
    assert "set maestro-run's working-tree commit aside" in out
    assert "1 changed files; areas: all" in out
    assert seen and set(seen) == {"base"}
