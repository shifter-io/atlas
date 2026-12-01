#!/usr/bin/env python3
"""api/FIELDS.md from one file per section (SHARED-LISTS-2).

Usage: api_fields.py [--write | --check] [<repo>]   (repo defaults to the current directory)

Each section of api/FIELDS.md, a heading line of any level with its text up to the next
heading, is its own file, so pull requests that edit different sections never edit the same
file: api/fields/<name>.md, in the order api/fields/order.txt lists them (api/fields/README.md).

Without a flag it prints api/FIELDS.md as the section files give it now. --write writes it to
api/FIELDS.md and records the SHA-256 of each section in api/fields/written.txt. --check (CI)
fails when api/FIELDS.md is not what the last --write wrote (a hand edit there), or a section
file or the order does not follow the layout. Sections edited, added, removed or moved since the
last --write are allowed and counted. Exit 0 when the check passes, 1 otherwise.
"""

from __future__ import annotations

import hashlib
import re
import sys
from pathlib import Path

FOLDER = Path("api/fields")
COMBINED = Path("api/FIELDS.md")
ORDER = "order.txt"
WRITTEN = "written.txt"
README = "README.md"
NAME = re.compile(r"[a-z0-9][a-z0-9-]*\.md")
HEADING = re.compile(r"#{1,6} ")
DIGEST = re.compile(r"([0-9a-f]{64}) (\S+)")
WRITTEN_HEAD = (
    "# Written by scripts/api_fields.py --write, never by hand: the SHA-256 of each section of\n"
    "# api/FIELDS.md, in its order. --check fails when api/FIELDS.md differs from it.\n"
)

Sections = list[tuple[str, str]]


class FieldsError(Exception):
    """A section file, the order or the combined file that does not follow the layout."""


def headings(text: str) -> list[int]:
    """The offsets of the heading lines, code fences aside."""
    offsets, fenced, pos = [], False, 0
    for line in text.splitlines(keepends=True):
        if line.startswith("```"):
            fenced = not fenced
        elif not fenced and HEADING.match(line):
            offsets.append(pos)
        pos += len(line)
    return offsets


def split(text: str) -> list[str]:
    """The sections of a combined file: each heading line with its text up to the next one."""
    cuts = headings(text)
    if not cuts or cuts[0] != 0:
        raise FieldsError(f"{COMBINED}: text before its first heading")
    bounds = [*cuts, len(text)]
    return [text[bounds[k] : bounds[k + 1]] for k in range(len(cuts))]


def listed(path: Path) -> list[str]:
    """The lines of a list file, blank and `#` lines aside."""
    lines = path.read_text(encoding="utf-8").splitlines()
    return [line for line in lines if line and not line.startswith("#")]


def load(repo: Path) -> Sections:
    """[(file name, section text)] in the order of api/fields/order.txt."""
    folder = repo / FOLDER
    names = listed(folder / ORDER)
    for name in names:
        if not NAME.fullmatch(name):
            raise FieldsError(f"{FOLDER / ORDER}: {name!r} is not a section file name, <name>.md")
        if names.count(name) > 1:
            raise FieldsError(f"{FOLDER / ORDER}: {name} is listed twice")
    files = {p.name for p in folder.iterdir()} - {ORDER, WRITTEN, README}
    stray = sorted(files - set(names))
    if stray:
        raise FieldsError(f"{FOLDER / stray[0]}: a section file {FOLDER / ORDER} does not list")
    sections = []
    for name in names:
        path = folder / name
        if not path.is_file():
            raise FieldsError(f"{FOLDER / ORDER}: {name} is listed, but there is no such file")
        text = path.read_text(encoding="utf-8")
        if not text.endswith("\n") or headings(text) != [0]:
            raise FieldsError(f"{path}: one heading line and its text, ending in a newline")
        sections.append((name, text))
    return sections


def render(sections: Sections) -> str:
    return "".join(text for _, text in sections)


def digest(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def stamp(sections: Sections) -> str:
    return WRITTEN_HEAD + "".join(f"{digest(text)} {name}\n" for name, text in sections)


def written(repo: Path) -> list[tuple[str, str]]:
    """[(SHA-256, file name)] of api/fields/written.txt."""
    entries = []
    for line in listed(repo / FOLDER / WRITTEN):
        match = DIGEST.fullmatch(line)
        if not match:
            raise FieldsError(f"{FOLDER / WRITTEN}: {line[:80]!r} is not `<SHA-256> <file>`")
        entries.append((match.group(1), match.group(2)))
    return entries


def check(repo: Path) -> tuple[list[str], list[str]]:
    """(problems with api/FIELDS.md, sections changed since the last --write)."""
    sections = load(repo)
    record = written(repo)
    parts = split((repo / COMBINED).read_text(encoding="utf-8"))
    problems = [
        f"{COMBINED} {part.splitlines()[0]!r}: not what --write wrote from {FOLDER / name}"
        for (hexdigest, name), part in zip(record, parts, strict=False)
        if digest(part) != hexdigest
    ]
    if len(parts) != len(record):
        problems = problems[:1] + [
            f"{COMBINED}: {len(parts)} sections, --write wrote {len(record)} ({FOLDER / WRITTEN})"
        ]
    now = [(digest(text), name) for name, text in sections]
    differ = [entry for entry in now if entry not in record]
    differ += [entry for entry in record if entry not in now]
    changed = list(dict.fromkeys(name for _, name in differ))
    if not changed and now != record:
        changed = [f"(the order of {FOLDER / ORDER})"]
    return problems, changed


def main(argv: list[str]) -> int:
    flags = [a for a in argv if a.startswith("--")]
    args = [a for a in argv if not a.startswith("--")]
    if len(args) > 1 or len(flags) > 1 or not set(flags) <= {"--write", "--check"}:
        print(__doc__.split("\n\n")[1], file=sys.stderr)
        return 2
    repo = Path(args[0] if args else ".")
    try:
        if flags == ["--check"]:
            problems, changed = check(repo)
        else:
            sections = load(repo)
    except (FieldsError, OSError, UnicodeDecodeError) as error:
        print(error)
        return 1
    if flags == ["--check"]:
        for problem in problems:
            print(problem)
        if problems:
            print(f"edit a file in {FOLDER}/, never {COMBINED} ({FOLDER}/README.md)")
            return 1
        print(f"{COMBINED} is what --write wrote; {len(changed)} sections changed since: {changed}")
    elif flags == ["--write"]:
        (repo / COMBINED).write_text(render(sections), encoding="utf-8")
        (repo / FOLDER / WRITTEN).write_text(stamp(sections), encoding="utf-8")
    else:
        sys.stdout.write(render(sections))
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
