#!/usr/bin/env python3
"""CI-SPLIT-1: what a pull request's CI run tests, from the files its change touches.

Usage: affected.py areas <base>    python=true|false and go=true|false: whether the change can
                                   touch the Python tests (ci.yml's tier1) and the Go tests
                                   (api.yml's api); public.yml uses the same answers
       affected.py python <base>   the tier1 test files to run, at the repository root
       affected.py go <base>       the api Go packages to test (./<dir>), in api/ with Go installed

<base> is what the change is compared with (`git diff --name-only <base>...HEAD`). The python
and go modes print ALL when the change can affect every test, else one entry per line. An
empty change counts as touching everything. Any error exits non-zero, so the calling step
fails: it never guesses "nothing". Only pull requests call it; the merge queue, the nightly
run and dispatches test everything.

python: the test files that import a changed module, directly or through other modules
(imports anywhere in a file, the packages above an imported module, `from . import`, and
strings naming a module, as in mock.patch("atlas.x.f")), plus every test file that runs a
subprocess or reads the source tree or the scripts (ALWAYS). A change to a file under api/
(other than its Markdown) runs the ALWAYS tests and the test modules that name an api/ path
(API_READ, as tests/test_catalog_targets.py reads api/scripts/ and tests/test_calc_api_head.py
a .go file), and the tests importing them. ALL for any other changed file the tests can read
(configuration, fixtures, data, SQL, scripts, CI, lockfiles, anything outside a known
place) and for a change tests/conftest.py reaches.
go: the packages holding a changed .go file plus every package whose code or tests import one
of them, directly or not (`go list`). ALL for any other file of the Go area (go.mod, test
data, fixtures, the SQL, the configuration, CI files).
"""

from __future__ import annotations

import ast
import re
import subprocess
import sys
from pathlib import Path

ALL = "ALL"
# Read by tier1's tests although under docs/: tests/test_onboarding_round.py reads
# onboarding.html, tests/test_api_web_map_gaps.py the two others.
PY_DOCS_READ = ("docs/onboarding.html", "docs/api-web-map.md", "docs/api-web-map-gaps.json")
# Markdown under these can be a golden (tests/fixtures/campaign-data/*.md).
PY_READ = re.compile(r"^(src|tests|scripts|configs)/")
# Changes no tier1 test reads: docs, Markdown, LICENSE. Under api/, see python_area.
PY_UNREAD = re.compile(r"^(docs/.*|.*\.md|LICENSE)$")
# What the Go tests read outside api/: the framework schema the database tests load, the
# configuration they hold the API to (BROWSER-CYCLE-22H-1), and CI files.
GO_READ = re.compile(
    r"^(api/fixtures/.*|src/atlas/.*\.sql|configs/browser-pulse.*\.toml|configs/pricing/.*"
    r"|formulas/.*\.json|\.github/.*|scripts/ci/.*)$"
)
GO_FILE = re.compile(r"^api/(.+/)?[^/]+\.go$")
# A test file with one of these runs a subprocess, imports by name at run time or reads source
# files, which its imports do not show: it runs whenever tier1 runs tests.
ALWAYS = re.compile(
    r"subprocess|sys\.executable|runpy|importlib|pkgutil|scripts|src/|[\"']src[\"']|\*\.py"
)
# A module under tests/ that names a path under api/ ("api/x" or Path(...) / "api" / "x"),
# not a URL ("/admin/api/x"). The framework never reads api/ at run time: it ships apart.
API_READ = re.compile(r"(?<![/\w])api/|[\"']api[\"']\s*/")


def python_area(path: str) -> bool:
    if path.startswith("api/"):
        # Its data, SQL and Go files can be read by tier1's tests (API_READ); not its Markdown.
        return go_area(path)
    return path in PY_DOCS_READ or bool(PY_READ.match(path)) or not PY_UNREAD.match(path)


def go_area(path: str) -> bool:
    if path.startswith("api/"):
        return not path.endswith(".md") or path.startswith("api/fixtures/")
    return bool(GO_READ.match(path))


def changed(base: str) -> list[str]:
    out = subprocess.run(
        ["git", "diff", "--name-only", "--no-renames", f"{base}...HEAD"],
        check=True,
        capture_output=True,
        text=True,
    ).stdout
    return out.splitlines()


def py_modules(root: Path) -> dict[str, Path]:
    """Module name -> file: the packages under src/, and tests/*.py by their own name."""
    mods = {}
    for path in sorted((root / "src").rglob("*.py")):
        parts = path.relative_to(root / "src").with_suffix("").parts
        mods[".".join(parts[:-1] if parts[-1] == "__init__" else parts)] = path
    for path in sorted((root / "tests").glob("*.py")):
        mods[path.stem] = path
    return mods


def named(text: str) -> list[str]:
    """The module a string can name: a dotted name, or a path such as src/atlas/x.py."""
    if "/" in text:
        text = re.sub(r"\.py$", "", text.split("src/")[-1]).replace("/", ".")
    return [text] if re.fullmatch(r"[\w.]+", text) else []


def targets(node: ast.AST, package: str) -> list[str]:
    """The module names one node of a file imports or names."""
    if isinstance(node, ast.Import):
        return [alias.name for alias in node.names]
    if isinstance(node, ast.ImportFrom):
        base = node.module or ""
        if node.level:
            parts = package.split(".")
            base = ".".join(parts[: len(parts) - node.level + 1] + ([base] if base else []))
        return [base] + [f"{base}.{alias.name}" for alias in node.names]
    if isinstance(node, ast.Constant) and isinstance(node.value, str):
        return named(node.value)
    return []


def imports(name: str, path: Path, mods: dict[str, Path]) -> set[str]:
    """The known modules a file imports, each with the packages above it (importing runs them)."""
    package = name if path.name == "__init__.py" else name.rpartition(".")[0]
    found: set[str] = set()
    for node in ast.walk(ast.parse(path.read_text(), str(path))):
        for target in targets(node, package):
            parts = target.split(".")
            found.update(".".join(parts[:i]) for i in range(1, len(parts) + 1))
    return (found & mods.keys()) - {name}


def users(graph: dict[str, set[str]], start: set[str]) -> set[str]:
    """Every node that reaches a node of start through graph's edges, start included."""
    reverse: dict[str, set[str]] = {}
    for node, deps in graph.items():
        for dep in deps:
            reverse.setdefault(dep, set()).add(node)
    seen, todo = set(start), list(start)
    while todo:
        for user in reverse.get(todo.pop(), ()):
            if user not in seen:
                seen.add(user)
                todo.append(user)
    return seen


def python_scope(files: list[str], root: Path) -> list[str] | str:
    mods = py_modules(root)
    by_path = {path.relative_to(root).as_posix(): name for name, path in mods.items()}
    start, api = set(), False
    for f in files:
        if f in by_path and f != "tests/conftest.py":
            start.add(by_path[f])
        elif f.startswith("api/"):
            api = api or python_area(f)
        elif python_area(f):
            return ALL
    graph = {name: imports(name, path, mods) for name, path in mods.items()}
    reached = users(graph, start)
    if "conftest" in reached:
        return ALL
    if api:
        tested = {name for name, path in mods.items() if path.parent == root / "tests"}
        readers = {name for name in tested if API_READ.search(mods[name].read_text())}
        if "conftest" in readers:
            return ALL
        reached |= users(graph, readers)
    tests = {name for name in mods if name.startswith("test_")}
    # A script a test runs can read anything, api/ files too (scripts/server-setup.sh).
    always = {name for name in tests if (start or api) and ALWAYS.search(mods[name].read_text())}
    return sorted(f"tests/{name}.py" for name in (reached & tests) | always)


def go_scope(files: list[str], packages: dict[str, tuple[str, set[str]]]) -> list[str] | str:
    """packages: directory under api/ -> (import path, what its code and its tests import)."""
    by_dir = {folder: path for folder, (path, _) in packages.items()}
    start = set()
    for f in files:
        if not go_area(f):
            continue
        folder = f[len("api/") :].rpartition("/")[0] or "."
        if not GO_FILE.match(f) or folder not in by_dir:
            return ALL
        start.add(by_dir[folder])
    reached = users(dict(packages.values()), start)
    return sorted("./" + d if d != "." else "." for d, path in by_dir.items() if path in reached)


GO_LIST = (
    "{{.Dir}}\t{{.ImportPath}}\t"
    '{{join .Imports " "}} {{join .TestImports " "}} {{join .XTestImports " "}}'
)


def go_packages() -> dict[str, tuple[str, set[str]]]:
    out = subprocess.run(
        ["go", "list", "-f", GO_LIST, "./..."], check=True, capture_output=True, text=True
    ).stdout
    top = Path.cwd().resolve()
    packages = {}
    for line in out.splitlines():
        folder, path, used = line.split("\t")
        packages[Path(folder).resolve().relative_to(top).as_posix()] = (path, set(used.split()))
    return packages


def scope(mode: str, files: list[str]) -> list[str] | str:
    if mode == "areas":
        everything = not files
        return [
            f"python={str(everything or any(map(python_area, files))).lower()}",
            f"go={str(everything or any(map(go_area, files))).lower()}",
        ]
    if not files:
        return ALL
    if mode == "python":
        return python_scope(files, Path.cwd())
    return go_scope(files, go_packages())


def main(argv: list[str]) -> int:
    if len(argv) != 3 or argv[1] not in ("areas", "python", "go"):
        print(__doc__.split("\n\n")[1], file=sys.stderr)
        return 2
    result = scope(argv[1], changed(argv[2]))
    print(result if result == ALL else "\n".join(result))
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv))
