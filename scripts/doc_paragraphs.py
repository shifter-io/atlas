#!/usr/bin/env python3
"""The docs pages' appended paragraphs from one file per paragraph (SHARED-LISTS-3).

Usage: doc_paragraphs.py (--write | --check) [<repo>]   (repo defaults to the current directory)

A section of a docs page that many tasks add a paragraph to holds a generated part: the lines
between `<!-- docs/paragraphs/<folder>/: ... -->` and `<!-- end of docs/paragraphs/<folder>/ -->`.
Each paragraph there is its own file, docs/paragraphs/<folder>/<number>-<name>.html: one line,
`<p>` to `</p>`, ending with a newline. A lower number comes first, the same number by file
name (docs/paragraphs/README.md).

--write puts every folder's files, in that order, between its page's two lines. --check (CI)
fails when a generated part holds a line that is not one of its folder's files in their order
(a paragraph edited, added or moved by hand there, or a stale copy of an edited file), or when a
folder has no generated part or a part has no folder. Files newer than the last --write are
allowed and counted. Exit 0 when the check passes, 1 otherwise.
"""

from __future__ import annotations

import re
import sys
from pathlib import Path

from api_changes import ordered_subset  # scripts/, the folder this script runs from

DOCS = Path("docs")
FOLDER = DOCS / "paragraphs"
START = re.compile(r"^<!-- (docs/paragraphs/[a-z0-9-]+)/: .* -->\n", re.MULTILINE)
END = "<!-- end of {}/ -->\n"
README = FOLDER / "README.md"
NAME = re.compile(r"(\d+)-[a-z0-9][a-z0-9-]*\.html")


class ParagraphsError(Exception):
    """A paragraph file, folder or generated part that does not follow the layout."""


def check_paragraph(path: Path, text: str) -> None:
    one_line = text.endswith("</p>\n") and "\n" not in text[:-1]
    if not one_line or not (text.startswith("<p>") or text.startswith("<p ")):
        raise ParagraphsError(f"{path}: a paragraph is one line, <p> to </p>, and a newline")


def load_folder(folder: Path) -> list[str]:
    """The folder's paragraphs in page order."""
    keyed = []
    for path in folder.iterdir():
        match = NAME.fullmatch(path.name)
        if not match or not path.is_file():
            raise ParagraphsError(f"{path}: a paragraph file is named <number>-<name>.html")
        text = path.read_text(encoding="utf-8")
        check_paragraph(path, text)
        keyed.append((int(match.group(1)), path.name, text))
    if not keyed:
        raise ParagraphsError(f"{folder}: an empty folder")
    return [text for *_, text in sorted(keyed)]


def load(repo: Path) -> dict[str, list[str]]:
    """{"docs/paragraphs/<folder>": [paragraph]} for every folder."""
    root = repo / FOLDER
    stray = [p for p in root.iterdir() if not p.is_dir() and p.name != "README.md"]
    if stray:
        raise ParagraphsError(f"{stray[0]}: a paragraph file goes in its section's folder")
    folders = sorted(p for p in root.iterdir() if p.is_dir())
    return {(FOLDER / p.name).as_posix(): load_folder(p) for p in folders}


def parts(path: Path, text: str) -> list[tuple[str, int, int]]:
    """[(folder, start, end)]: the generated parts of a page, as offsets of their lines."""
    found = []
    for match in START.finditer(text):
        end = text.find(END.format(match.group(1)), match.end())
        nested = START.search(text, match.end(), end if end >= 0 else len(text))
        if end < 0 or nested:
            raise ParagraphsError(f"{path}: {match.group(1)}/ has no end line before the next part")
        found.append((match.group(1), match.end(), end))
    return found


def pages(repo: Path) -> dict[Path, str]:
    return {p: p.read_text(encoding="utf-8") for p in sorted((repo / DOCS).glob("*.html"))}


def check(repo: Path) -> tuple[list[str], int]:
    """(problems with the generated parts, files they do not hold yet); passes when no problem."""
    folders = load(repo)
    problems, seen, pending = [], set(), 0
    for path, text in pages(repo).items():
        page = path.relative_to(repo)
        for folder, start, end in parts(page, text):
            have = folders.get(folder)
            if have is None:
                problems.append(f"{page}: a generated part of {folder}/, which is not a folder")
                continue
            if folder in seen:
                problems.append(f"{page}: a second generated part of {folder}/")
            seen.add(folder)
            lines = text[start:end].splitlines(keepends=True)
            kept = ordered_subset(lines, have)
            stray = list(lines)
            for line in kept:
                stray.remove(line)
            problems += [
                f"{page} {folder}/: a line that no file there holds, out of their order or "
                f"twice: {line.strip()[:80]!r}"
                for line in stray
            ]
            pending += len(have) - len(kept)
    problems += [f"{name}/: no page has its generated part" for name in folders if name not in seen]
    return problems, pending


def write(repo: Path) -> None:
    folders = load(repo)
    for path, text in pages(repo).items():
        found = parts(path.relative_to(repo), text)
        if any(folder not in folders for folder, *_ in found):
            raise ParagraphsError(f"{path.relative_to(repo)}: a generated part with no folder")
        new, last = [], 0
        for folder, start, end in found:
            new += [text[last:start], *folders[folder]]
            last = end
        if found:
            path.write_text("".join([*new, text[last:]]), encoding="utf-8")


def main(argv: list[str]) -> int:
    flags = [a for a in argv if a.startswith("--")]
    args = [a for a in argv if not a.startswith("--")]
    if len(args) > 1 or flags not in (["--write"], ["--check"]):
        print(__doc__.split("\n\n")[1], file=sys.stderr)
        return 2
    repo = Path(args[0] if args else ".")
    try:
        if flags == ["--write"]:
            write(repo)
            return 0
        problems, pending = check(repo)
    except (ParagraphsError, OSError) as error:
        print(error)
        return 1
    for problem in problems:
        print(problem)
    if problems:
        print(f"add or edit a file in {FOLDER}/<folder>/, never a generated part ({README})")
        return 1
    print(f"the docs pages match {FOLDER}/; {pending} newer paragraphs wait for --write")
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
