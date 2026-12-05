#!/usr/bin/env python3
"""The deploy's installed-package check (scripts/server-setup.sh, `installed`; DEPLOY-CHECK-1).

The venv's atlas package must hold exactly what the commit's wheel ships, file for file and byte
for byte: every file of src/atlas, plus each `[tool.hatch.build.targets.wheel.force-include]`
entry of pyproject.toml whose target lies inside the package (`configs/regions.yaml` as
`atlas/configs/regions.yaml`, `scripts/db/overlap-combos.sql` as
`atlas/overlap/overlap-combos.sql`; a folder entry stands for every file under it). Only
`__pycache__` folders are left out. Each difference is printed on its own line (`differs`,
`missing` from the installed package, `extra` in it, `no source` for a force-include whose
source the checkout lacks) and the exit status is 1; 0 when none.

  installed-check.py <source checkout> <installed atlas package folder>

Standard library only: the deploy runs it with the venv's Python, `-I`.
"""

import sys
import tomllib
from pathlib import Path

PACKAGE = "atlas"
SKIPPED = "__pycache__"


def files_under(root: Path) -> dict[str, Path]:
    """Every file under `root` by its relative POSIX path, `__pycache__` folders left out."""
    found = {}
    for path in root.rglob("*"):
        rel = path.relative_to(root)
        if SKIPPED in rel.parts or not path.is_file():
            continue
        found[rel.as_posix()] = path
    return found


def force_includes(checkout: Path) -> dict[str, Path]:
    """The pyproject's force-included files whose target is inside the package, by their path
    relative to the package folder."""
    pyproject = checkout / "pyproject.toml"
    if not pyproject.is_file():
        return {}
    entries = tomllib.loads(pyproject.read_text(encoding="utf-8"))
    for key in ("tool", "hatch", "build", "targets", "wheel", "force-include"):
        entries = entries.get(key, {})
    found = {}
    for source, target in entries.items():
        parts = Path(target).parts
        if not parts or parts[0] != PACKAGE:
            continue  # not inside the package: the check never sees it
        inside = "/".join(parts[1:])  # "" for a folder put at the package's top
        path = checkout / source
        if path.is_dir():
            prefix = f"{inside}/" if inside else ""
            found.update({prefix + rel: p for rel, p in files_under(path).items()})
        else:
            found[inside] = path  # a missing source is reported by `differences`
    return found


def expected(checkout: Path) -> dict[str, Path]:
    """What the commit's wheel ships inside the package, by relative path."""
    return {**files_under(checkout / "src" / PACKAGE), **force_includes(checkout)}


def differences(checkout: Path, installed: Path) -> list[str]:
    """One line per file that differs, is missing from the installed package or is extra in it,
    and per force-include whose source the checkout lacks (named by the source's path)."""
    want, have = expected(checkout), files_under(installed)
    lines = []
    for rel in sorted(want.keys() | have.keys()):
        if rel in want and not want[rel].is_file():
            lines.append(f"no source {want[rel].relative_to(checkout).as_posix()} for {rel}")
        elif rel not in have:
            lines.append(f"missing {rel}")
        elif rel not in want:
            lines.append(f"extra {rel}")
        elif want[rel].read_bytes() != have[rel].read_bytes():
            lines.append(f"differs {rel}")
    return lines


def main(argv: list[str]) -> int:
    if len(argv) != 2:
        usage = "usage: installed-check.py <source checkout> <installed atlas package>"
        print(usage, file=sys.stderr)
        return 2
    checkout, installed = Path(argv[0]), Path(argv[1])
    if not (checkout / "src" / PACKAGE).is_dir() or not installed.is_dir():
        print(f"no {checkout}/src/{PACKAGE} or no {installed}", file=sys.stderr)
        return 2
    lines = differences(checkout, installed)
    for line in lines:
        print(line, file=sys.stderr)
    return 1 if lines else 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
