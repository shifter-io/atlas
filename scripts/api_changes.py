#!/usr/bin/env python3
"""The API changelog from one file per entry (SHARED-LISTS-1).

Usage: api_changes.py [--write | --check] [<repo>]   (repo defaults to the current directory)

Each line of the changelog is its own file, so pull requests that each add a line never edit the
same file: api/changes/header.md is the text above the first date, and
api/changes/<contract date>/<number>-<name>.md one entry (a `- ` list item, its indented
continuation lines, ending with a newline). Dates come newest first; within a date a higher
number comes first, the same number by file name (api/changes/README.md).

Without a flag it prints the whole changelog. --write writes it to api/CHANGES.md. --check (CI)
fails when api/CHANGES.md is not what this script writes from some of the entry files, in their
order: a line edited, added or moved by hand there, or a stale copy of an edited entry. Entry
files newer than the last --write are allowed and counted. Exit 0 when the check passes, 1
otherwise.
"""

from __future__ import annotations

import re
import sys
from pathlib import Path

FOLDER = Path("api/changes")
COMBINED = Path("api/CHANGES.md")
HEADER = "header.md"
DATE = re.compile(r"\d{4}-\d{2}-\d{2}")
ENTRY_NAME = re.compile(r"(\d+)-[a-z0-9][a-z0-9-]*\.md")
SECTION = re.compile(r"^## (\d{4}-\d{2}-\d{2})\n\n", re.MULTILINE)
ITEM = re.compile(r"^(?:\n)*- ", re.MULTILINE)

Sections = list[tuple[str, list[str]]]


class ChangelogError(Exception):
    """An entry file or the combined file that does not follow the layout."""


def check_entry(path: Path, text: str) -> None:
    if not text.endswith("\n") or text.endswith("\n\n") or not text.lstrip("\n").startswith("- "):
        raise ChangelogError(f"{path}: an entry is one `- ` list item ending with one newline")
    if any(line and not line.startswith("  ") for line in text.lstrip("\n").splitlines()[1:]):
        raise ChangelogError(f"{path}: an entry's next lines are indented by two spaces")


def load(repo: Path) -> tuple[str, Sections]:
    """The header and [(date, [entry text])], newest date and entry first."""
    folder = repo / FOLDER
    header = (folder / HEADER).read_text(encoding="utf-8")
    stray = [p for p in folder.iterdir() if not p.is_dir() and p.name not in (HEADER, "README.md")]
    if stray:
        raise ChangelogError(f"{stray[0]}: an entry file goes in its date's folder")
    sections = []
    days = sorted((p for p in folder.iterdir() if p.is_dir()), key=lambda p: p.name, reverse=True)
    for day in days:
        if not DATE.fullmatch(day.name):
            raise ChangelogError(f"{day}: a folder is named by its contract date, YYYY-MM-DD")
        keyed = []
        for path in day.iterdir():
            match = ENTRY_NAME.fullmatch(path.name)
            if not match:
                raise ChangelogError(f"{path}: an entry file is named <number>-<name>.md")
            text = path.read_text(encoding="utf-8")
            check_entry(path, text)
            keyed.append((-int(match.group(1)), path.name, text))
        if not keyed:
            raise ChangelogError(f"{day}: an empty date folder")
        sections.append((day.name, [text for *_, text in sorted(keyed)]))
    return header, sections


def render(header: str, sections: Sections) -> str:
    return header + "".join(f"\n## {day}\n\n" + "".join(items) for day, items in sections)


def parse(text: str) -> tuple[str, Sections]:
    """The inverse of render: a blank line before an item belongs to that item."""
    starts = list(SECTION.finditer(text))
    if not starts or not text[: starts[0].start()].endswith("\n\n"):
        raise ChangelogError(f"{COMBINED}: no `## <date>` section after the header")
    sections = []
    for i, match in enumerate(starts):
        end = starts[i + 1].start() - 1 if i + 1 < len(starts) else len(text)
        body = text[match.end() : end]
        cuts = [m.start() for m in ITEM.finditer(body)]
        if not cuts or cuts[0] != 0:
            raise ChangelogError(f"{COMBINED} {match.group(1)}: text before its first entry")
        bounds = [*cuts, len(body)]
        items = [body[bounds[k] : bounds[k + 1]] for k in range(len(cuts))]
        sections.append((match.group(1), items))
    return text[: starts[0].start() - 1], sections


def ordered_subset(wanted: list, have: list) -> list:
    """The items of `wanted` that `have` holds in the same order; one out of order is left out."""
    found, pos = [], 0
    for item in wanted:
        if item in have[pos:]:
            pos = have.index(item, pos) + 1
            found.append(item)
    return found


def check(repo: Path) -> tuple[list[str], int]:
    """(problems with api/CHANGES.md, entry files it does not hold yet); passes when no problem."""
    header, sections = load(repo)
    text = (repo / COMBINED).read_text(encoding="utf-8")
    old_header, old = parse(text)
    folder = dict(sections)
    problems = [] if old_header == header else [f"{COMBINED}: the header is not {FOLDER / HEADER}"]
    kept = []
    for day, items in old:
        matched = ordered_subset(items, folder.get(day, []))
        problems += [
            f"{COMBINED} {day}: an entry that no file in {FOLDER / day} holds, or out of their "
            f"order: {item.strip()[:80]!r}"
            for item in items
            if item not in matched
        ]
        kept.append((day, matched))
    dates = [day for day, _ in old]
    if dates != ordered_subset(dates, [day for day, _ in sections]):
        problems.append(f"{COMBINED}: its dates are not the folders' dates, newest first")
    if not problems and render(header, kept) != text:
        problems.append(f"{COMBINED}: not what --write writes (its spacing, or a line twice)")
    pending = sum(len(items) for _, items in sections) - sum(len(items) for _, items in kept)
    return problems, pending


def main(argv: list[str]) -> int:
    flags = [a for a in argv if a.startswith("--")]
    args = [a for a in argv if not a.startswith("--")]
    if len(args) > 1 or len(flags) > 1 or not set(flags) <= {"--write", "--check"}:
        print(__doc__.split("\n\n")[1], file=sys.stderr)
        return 2
    repo = Path(args[0] if args else ".")
    try:
        if flags == ["--check"]:
            problems, pending = check(repo)
        else:
            text = render(*load(repo))
    except (ChangelogError, OSError) as error:
        print(error)
        return 1
    if flags == ["--check"]:
        for problem in problems:
            print(problem)
        if problems:
            print(f"add or edit a file in {FOLDER}/<date>/, never {COMBINED} ({FOLDER}/README.md)")
            return 1
        print(f"{COMBINED} matches {FOLDER}/; {pending} newer entries wait for --write")
    elif flags == ["--write"]:
        (repo / COMBINED).write_text(text, encoding="utf-8")
    else:
        sys.stdout.write(text)
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
