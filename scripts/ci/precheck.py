#!/usr/bin/env python3
"""PRECHECK-1: the quick check before every push (AGENTS.md, the `Precheck:` line).

Usage: precheck.py [--root DIR] [--base REF]   (scripts/precheck.sh runs it; base: origin/main)

Runs the static checks CI runs first, only those the changed files need, with CI's own
commands: each check is a step's `run:` block, or one `background <name> ...` line of the
checks step, read from .github/workflows/ci.yml or api.yml at run time (no second copy).
- every change: privacy, AI attribution, neutral wording, commit identities, gitleaks;
- Python (src/, tests/, scripts/, pyproject.toml, uv.lock): ruff, ruff format, C901, the
  source limits, and the changed-line coverage floor of the tests that name the changed
  modules, without the database: not judged when any of them needs it, when a changed module
  has no such test or when more than MAX_TEST_FILES name them (tier1 judges the full suite);
- the API (api/, Markdown aside): gofmt and go vet.
A file outside these areas, or changed files that cannot be listed (no git history here, no
base), runs every check. A check that cannot run here (no git history, no gitleaks, no Go) is
listed as "not checked": CI runs it, it never counts as passed. Exit 1 when a check fails.
When HEAD is maestro-run's commit of the uploaded working tree, it is set aside first
(PRECHECK-2): the commit checks judge only the commits that will be pushed.
"""

from __future__ import annotations

import argparse
import os
import re
import shutil
import subprocess
import sys
import tempfile
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
from pathlib import Path

import yaml

CI = ".github/workflows/ci.yml"
API = ".github/workflows/api.yml"
CI_CHECKS = "Checks in the background, tests in parallel"
API_CHECKS = "Checks in the background, tests in parallel (database)"
COVERAGE_STEP = "Changed lines covered"
EVERY_AREA = frozenset({"all", "python", "api", "coverage"})
MAX_TEST_FILES = 40
DB_SKIP = "Set PG_TEST_ADMIN_FILE"
TIMEOUT_S = 600
# The parallel run of tier1's test step, on the chosen test files only.
PYTEST = (
    'uv run --no-editable pytest -p no:cacheprovider -rs -n auto -m "not serial" '
    "--cov=atlas --cov-branch --cov-report= "
)


@dataclass(frozen=True)
class Check:
    name: str
    area: str
    workflow: str
    step: str
    background: str = ""
    needs: tuple[str, ...] = ()


CHECKS = (
    Check("privacy", "all", CI, "Privacy", needs=("git",)),
    Check("attribution", "all", CI, "No AI attribution", needs=("git",)),
    Check("neutral-wording", "all", CI, "Neutral wording", needs=("git",)),
    Check("identity", "all", CI, "Commit identities", needs=("git",)),
    Check("secrets", "all", CI, "No secrets in the commits", needs=("git", "gitleaks")),
    Check("ruff", "python", CI, CI_CHECKS, "ruff"),
    Check("ruff-format", "python", CI, CI_CHECKS, "ruff-format"),
    Check("complexity", "python", CI, CI_CHECKS, "complexity", needs=("git",)),
    Check("limits", "python", CI, CI_CHECKS, "limits", needs=("git",)),
    Check("gofmt", "api", API, API_CHECKS, "gofmt", needs=("go",)),
    Check("vet", "api", API, API_CHECKS, "vet", needs=("go",)),
)
# The one-line fix printed next to a failed check.
HINTS = {
    "privacy": "remove the local path, e-mail, key, token or real IP at those diff lines",
    "attribution": "drop the AI attribution line from the commit message (git commit --amend)",
    "neutral-wording": "word it as a method change for every network (AGENTS.md, public rules)",
    "identity": "commit with your GitHub noreply address, then amend the commits",
    "secrets": "take the secret out of the unpushed commits and rotate it",
    "ruff": "uv run ruff check --fix src tests scripts",
    "ruff-format": "uv run ruff format src tests scripts",
    "complexity": "split the function: ruff C901 allows a complexity of 25",
    "limits": "split the file or function (scripts/ci/limits_check.py lists the limits)",
    "gofmt": "cd api && gofmt -w <the files listed>",
    "vet": "fix what go vet reports (cd api && go vet ./...)",
}
PYTHON_FILES = ("pyproject.toml", "uv.lock")
# The author address and subject of maestro-run's working-tree commit (Maestro's gitpack.py).
RUN_COMMIT = "maestro-run@localhost\nmaestro-run: working tree"


@dataclass(frozen=True)
class Result:
    name: str
    status: str  # "ok", "FAIL" or "not checked"
    note: str = ""
    log: str = ""


def git(root: Path, *args: str) -> str:
    return subprocess.run(
        ["git", "-C", str(root), *args], check=True, capture_output=True, text=True
    ).stdout


def set_aside_run_commit(root: Path) -> bool:
    """PRECHECK-2: when HEAD is the commit maestro-run makes of the uploaded working tree
    (never pushed), move HEAD to its parent and keep its files as uncommitted changes, so the
    commit checks judge only the commits that will be pushed. True when it did."""
    if not (root / ".git").exists():
        return False
    try:
        if git(root, "log", "-1", "--format=%ae%n%s", "HEAD").strip() != RUN_COMMIT:
            return False
        git(root, "reset", "-q", "--soft", "HEAD^")
    except (subprocess.CalledProcessError, OSError):
        return False
    return True


def find_base(root: Path, wanted: str) -> str | None:
    """`wanted` when this checkout has git history with it, else None."""
    if not (root / ".git").exists():
        return None
    try:
        git(root, "rev-parse", "--verify", "-q", f"{wanted}^{{commit}}")
    except (subprocess.CalledProcessError, OSError):
        return None
    return wanted


def changed_files(root: Path, base: str | None) -> list[str] | None:
    """The files the commits since `base` change, and those changed but not committed yet."""
    if base is None:
        return None
    try:
        committed = git(root, "diff", "--name-only", "--no-renames", f"{base}...HEAD")
        local = git(root, "status", "--porcelain", "--no-renames", "--untracked-files=all")
    except (subprocess.CalledProcessError, OSError):
        return None
    files = set(committed.splitlines()) | {line[3:] for line in local.splitlines() if line[3:]}
    return sorted(files)


def areas(files: list[str] | None) -> frozenset[str]:
    """Which checks the changed files need: every one for an unknown file or no list."""
    if not files:
        return EVERY_AREA
    found = {"all"}
    for name in files:
        if name.startswith("api/"):
            if not name.endswith(".md"):
                found.add("api")
        elif name.startswith(("src/", "tests/", "scripts/")) or name in PYTHON_FILES:
            found.add("python")
            if name.startswith("src/") and name.endswith(".py"):
                found.add("coverage")
        elif not (name.startswith("docs/") or name.endswith(".md") or name == "LICENSE"):
            return EVERY_AREA
    return frozenset(found)


def step_script(root: Path, workflow: str, step: str) -> tuple[str, dict[str, str], Path]:
    """The `run:` block of the first step whose name starts with `step`, the workflow's
    plain `env:` and the directory the step runs in."""
    doc = yaml.safe_load((root / workflow).read_text(encoding="utf-8"))
    env = {k: str(v) for k, v in (doc.get("env") or {}).items() if "${{" not in str(v)}
    for job in doc["jobs"].values():
        workdir = ((job.get("defaults") or {}).get("run") or {}).get("working-directory", ".")
        for item in job.get("steps", []):
            if item.get("name", "").startswith(step) and "run" in item:
                return item["run"], env, root / item.get("working-directory", workdir)
    raise LookupError(f"{workflow}: no step named {step!r}")


def background_script(block: str, name: str) -> str:
    """The command of the step's `background <name> ...` line, after the shell function it
    calls when the step defines one."""
    # Indented too: tier1 runs its build and lint checks inside `if` (shard 1 only).
    line = re.search(rf"^[ \t]*background {re.escape(name)} (.+)$", block, re.M)
    if line is None:
        raise LookupError(f"no `background {name}` line")
    command = line.group(1)
    func = re.escape(command.split()[0])
    body = re.search(rf"^{func}\(\) \{{.*\}}$", block, re.M)
    if body is None:
        body = re.search(rf"^{func}\(\) \{{$.*?^\}}$", block, re.M | re.S)
    return f"{body.group(0)}\n{command}" if body else command


def run_bash(script: str, cwd: Path, env: dict[str, str]) -> tuple[int, str]:
    """`script` as GitHub runs a bash step (bash --noprofile --norc -eo pipefail)."""
    try:
        done = subprocess.run(
            ["bash", "--noprofile", "--norc", "-eo", "pipefail", "-c", script],
            cwd=cwd,
            env=env,
            capture_output=True,
            text=True,
            timeout=TIMEOUT_S,
        )
    except subprocess.TimeoutExpired:
        return 124, f"timed out after {TIMEOUT_S} s"
    return done.returncode, done.stdout + done.stderr


def missing(needs: tuple[str, ...], base: str | None) -> str:
    """Why a check cannot run here, or "" when it can."""
    if "git" in needs and base is None:
        return "no git history to compare with here"
    if "gitleaks" in needs and not os.path.isfile(os.environ.get("GITLEAKS", "")):
        return "gitleaks is not installed here ($GITLEAKS)"
    if "go" in needs and shutil.which("go") is None:
        return "Go is not installed here"
    return ""


def run_check(root: Path, check: Check, base: str | None) -> Result:
    why = missing(check.needs, base)
    if why:
        return Result(check.name, "not checked", why)
    script, env, cwd = step_script(root, check.workflow, check.step)
    if check.background:
        script = background_script(script, check.background)
    with tempfile.TemporaryDirectory() as ev:
        env = {**os.environ, **env, "BASE": base or "", "EV": ev}
        rc, log = run_bash(script, cwd, env)
    if rc:
        return Result(check.name, "FAIL", HINTS[check.name], log)
    return Result(check.name, "ok")


def tests_for(root: Path, files: list[str]) -> tuple[list[str], list[str]]:
    """The changed test files and those that name a changed module under src/, and the
    changed modules no test file names."""
    texts = {
        str(p.relative_to(root)): p.read_text(encoding="utf-8", errors="replace")
        for p in sorted((root / "tests").glob("test_*.py"))
    }
    chosen = {f for f in files if f in texts}
    orphans = []
    for name in files:
        if not (name.startswith("src/") and name.endswith(".py") and (root / name).exists()):
            continue
        parts = Path(name).with_suffix("").parts[1:]
        if parts[-1] == "__init__":
            parts = parts[:-1]
        pattern = rf"\b{re.escape('.'.join(parts))}\b(?!\.)"
        if len(parts) > 1:
            parent, leaf = re.escape(".".join(parts[:-1])), re.escape(parts[-1])
            pattern += rf"|from {parent} import (?:\([^)]*|[^\n]*)\b{leaf}\b"
        found = {test for test, text in texts.items() if re.search(pattern, text)}
        chosen |= found
        if not found:
            orphans.append(name)
    return sorted(chosen), orphans


def coverage(root: Path, files: list[str] | None, base: str | None) -> Result:
    """tier1's changed-line floor on the tests that name the changed code, without the database."""
    if base is None or files is None:
        return Result("coverage", "not checked", "no git history to compare with here")
    tests, orphans = tests_for(root, files)
    if orphans:
        return Result("coverage", "not checked", "no test file names " + ", ".join(orphans))
    if not tests:
        # Only deleted modules: an empty path list would make pytest run the whole suite.
        return Result("coverage", "not checked", "no test file to run for the change")
    if len(tests) > MAX_TEST_FILES:
        return Result("coverage", "not checked", f"{len(tests)} test files name the change")
    block, env, cwd = step_script(root, CI, COVERAGE_STEP)
    with tempfile.TemporaryDirectory() as ev:
        # The coverage step compares with COV_BASE (FAST-MAIN-1): here, the change itself.
        env = {**os.environ, **env, "BASE": base, "COV_BASE": base, "EV": ev}
        env["COVERAGE_FILE"] = f"{ev}/.coverage"
        rc, log = run_bash(PYTEST + " ".join(tests), cwd, env)
        if rc:
            return Result("coverage", "FAIL", "the tests of the changed code fail", log)
        if DB_SKIP in log:
            return Result("coverage", "not checked", "its tests need the database")
        script = f'uv run --no-editable coverage xml -q -o "$EV/coverage.xml"\n{block}'
        rc, log = run_bash(script, cwd, env)
    if rc:
        return Result("coverage", "FAIL", "test the changed lines (85% at least)", log)
    return Result("coverage", "ok")


def report(results: list[Result]) -> int:
    for r in results:
        if r.status == "FAIL" and r.log:
            print(f"----- {r.name} -----\n{r.log.rstrip()}")
    for r in results:
        print(f"{r.status:<12} {r.name}" + (f": {r.note}" if r.note else ""))
    failed = [r.name for r in results if r.status == "FAIL"]
    unchecked = [r.name for r in results if r.status == "not checked"]
    if unchecked:
        print(f"precheck: not checked here, CI runs them: {', '.join(unchecked)}")
    if failed:
        print(f"precheck: FAILED: {', '.join(failed)}")
        return 1
    print(f"precheck: no failure in {len(results) - len(unchecked)} checks")
    return 0


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--root", default=".", help="the repository's top")
    parser.add_argument("--base", default="origin/main", help="the branch to compare with")
    args = parser.parse_args(argv)
    root = Path(args.root).resolve()
    if set_aside_run_commit(root):
        print("precheck: set maestro-run's working-tree commit aside; its files are uncommitted")
    base = find_base(root, args.base)
    files = changed_files(root, base)
    selected = areas(files)
    if files is None:
        print(
            f"precheck: cannot list the changed files (no git history or no {args.base}): "
            "running every check"
        )
    else:
        print(f"precheck: {len(files)} changed files; areas: {', '.join(sorted(selected))}")
    checks = [c for c in CHECKS if c.area in selected]
    with ThreadPoolExecutor(max_workers=len(checks) + 1) as pool:
        futures = [pool.submit(run_check, root, c, base) for c in checks]
        if "coverage" in selected:
            futures.append(pool.submit(coverage, root, files, base))
        return report([f.result() for f in futures])


if __name__ == "__main__":
    sys.exit(main())
