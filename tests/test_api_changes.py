"""SHARED-LISTS-1: api/CHANGES.md is put together from one file per line in api/changes/."""

from __future__ import annotations

import hashlib
import importlib.util
import shutil
import subprocess
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
SCRIPT = ROOT / "scripts" / "api_changes.py"
_spec = importlib.util.spec_from_file_location("api_changes", SCRIPT)
ac = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(ac)

# api/CHANGES.md below its header before the move (SHARED-LISTS-1): its 221 lines, 2026-11-13 to
# 2026-11-19, are the files 0001 to 0075 of those dates, and must give back exactly these bytes.
MOVED_SHA256 = "15a708d7366575d4e56adf2ee8c4e01403af27d2a6a0fc42eec05481ceb92d68"
MOVED_BYTES = 101031
MOVED_DATES = ("2026-11-19", "2026-11-16", "2026-11-14", "2026-11-13")


def moved_lines() -> bytes:
    """The moved files of the repository, rendered without the header."""
    sections = []
    for day in MOVED_DATES:
        paths = sorted((ROOT / ac.FOLDER / day).glob("00[0-9][0-9]-*.md"), reverse=True)
        sections.append((day, [path.read_text(encoding="utf-8") for path in paths]))
    return ac.render("", sections).encode("utf-8")


HEADER = "# API changes\n\nIntro.\n"


def changelog(tmp_path: Path, files: dict[str, str], combined: str | None = None) -> Path:
    folder = tmp_path / "api" / "changes"
    folder.mkdir(parents=True)
    (folder / "header.md").write_text(HEADER, encoding="utf-8")
    for name, text in files.items():
        (folder / name).parent.mkdir(parents=True, exist_ok=True)
        (folder / name).write_text(text, encoding="utf-8")
    if combined is not None:
        (tmp_path / "api" / "CHANGES.md").write_text(combined, encoding="utf-8")
    return tmp_path


FILES = {
    "2026-11-20/1500-added-b.md": "- added: b\n",
    "2026-11-20/1490-changed-a.md": "- changed: a\n  over two lines\n",
    "2026-11-13/0002-removed-y.md": "\n- removed: y\n",
    "2026-11-13/0001-added-x.md": "- added: x\n",
}
RENDERED = (
    HEADER
    + "\n## 2026-11-20\n\n- added: b\n- changed: a\n  over two lines\n"
    + "\n## 2026-11-13\n\n\n- removed: y\n- added: x\n"
)


def test_the_moved_lines_are_the_old_changelog_byte_for_byte() -> None:
    moved = moved_lines()
    assert len(moved) == MOVED_BYTES
    assert hashlib.sha256(moved).hexdigest() == MOVED_SHA256


def test_the_repository_changelog_is_its_files() -> None:
    assert ac.check(ROOT)[0] == []
    combined = (ROOT / ac.COMBINED).read_text(encoding="utf-8")
    assert combined.startswith((ROOT / ac.FOLDER / ac.HEADER).read_text(encoding="utf-8"))


def test_render_orders_dates_and_numbers_newest_first(tmp_path: Path) -> None:
    repo = changelog(tmp_path, FILES)
    assert ac.render(*ac.load(repo)) == RENDERED
    assert ac.parse(RENDERED) == ac.load(repo)


def test_same_number_orders_by_file_name(tmp_path: Path) -> None:
    files = {"2026-11-20/1500-b.md": "- b\n", "2026-11-20/1500-a.md": "- a\n"}
    _, sections = ac.load(changelog(tmp_path, files))
    assert sections == [("2026-11-20", ["- a\n", "- b\n"])]


def test_check_passes_when_the_combined_file_is_current(tmp_path: Path) -> None:
    assert ac.check(changelog(tmp_path, FILES, RENDERED)) == ([], 0)


def test_check_allows_newer_files_without_a_write(tmp_path: Path) -> None:
    older = HEADER + "\n## 2026-11-20\n\n- changed: a\n  over two lines\n"
    older += "\n## 2026-11-13\n\n- added: x\n"
    assert ac.check(changelog(tmp_path, FILES, older)) == ([], 2)


@pytest.mark.parametrize(
    ("combined", "expected"),
    [
        (RENDERED.replace("- added: b", "- added: c"), "no file in api/changes/2026-11-20"),
        (RENDERED.replace("Intro.", "Other."), "the header is not"),
        (
            RENDERED.replace(
                "- added: b\n- changed: a\n  over two lines\n",
                "- changed: a\n  over two lines\n- added: b\n",
            ),
            "out of their order",
        ),
        (RENDERED.replace("\n## 2026-11-20\n", "\n## 2026-11-21\n"), "no file in"),
        (RENDERED.replace("- added: x\n", "- added: x\n\n"), "no file in api/changes/2026-11-13"),
    ],
)
def test_check_fails_on_a_hand_edit(tmp_path: Path, combined: str, expected: str) -> None:
    problems, _ = ac.check(changelog(tmp_path, FILES, combined))
    assert any(expected in problem for problem in problems), problems


def test_check_fails_when_dates_are_out_of_order(tmp_path: Path) -> None:
    files = {"2026-11-20/1-a.md": "- a\n", "2026-11-13/1-b.md": "- b\n"}
    swapped = HEADER + "\n## 2026-11-13\n\n- b\n\n## 2026-11-20\n\n- a\n"
    problems, _ = ac.check(changelog(tmp_path, files, swapped))
    assert any("newest first" in problem for problem in problems), problems


@pytest.mark.parametrize(
    ("name", "text", "expected"),
    [
        ("2026-11-20/1-a.md", "added: a\n", "one `- ` list item"),
        ("2026-11-20/1-a.md", "- a", "one `- ` list item"),
        ("2026-11-20/1-a.md", "- a\n\n", "one `- ` list item"),
        ("2026-11-20/1-a.md", "- a\nnot indented\n", "indented by two spaces"),
        ("2026-11-20/a.md", "- a\n", "named <number>-<name>.md"),
        ("2026-11-20/1-A.md", "- a\n", "named <number>-<name>.md"),
        ("20-11-2026/1-a.md", "- a\n", "named by its contract date"),
        ("1-a.md", "- a\n", "goes in its date's folder"),
    ],
)
def test_load_refuses_a_malformed_file(tmp_path: Path, name: str, text: str, expected: str) -> None:
    repo = changelog(tmp_path, {name: text})
    with pytest.raises(ac.ChangelogError, match=expected.replace("(", r"\(")):
        ac.load(repo)


def test_load_refuses_an_empty_date_folder(tmp_path: Path) -> None:
    repo = changelog(tmp_path, {})
    (repo / "api" / "changes" / "2026-11-20").mkdir()
    with pytest.raises(ac.ChangelogError, match="an empty date folder"):
        ac.load(repo)


@pytest.mark.parametrize(
    "text",
    [HEADER, HEADER + "## 2026-11-20\n\n- a\n", HEADER + "\n## 2026-11-20\n\nloose text\n- a\n"],
)
def test_parse_refuses_a_combined_file_without_its_layout(text: str) -> None:
    with pytest.raises(ac.ChangelogError):
        ac.parse(text)


def run(*args: str) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        [sys.executable, str(SCRIPT), *args], capture_output=True, text=True, check=False
    )


def test_cli_prints_writes_and_checks(tmp_path: Path) -> None:
    repo = changelog(tmp_path, FILES)
    printed = run(str(repo))
    assert (printed.returncode, printed.stdout) == (0, RENDERED)
    assert run("--write", str(repo)).returncode == 0
    assert (repo / "api" / "CHANGES.md").read_text(encoding="utf-8") == RENDERED
    checked = run("--check", str(repo))
    assert checked.returncode == 0
    assert "0 newer entries" in checked.stdout


def test_cli_check_fails_on_a_hand_edit_and_says_where_to_add(tmp_path: Path) -> None:
    repo = changelog(tmp_path, FILES, RENDERED.replace("- added: x", "- added: z"))
    checked = run("--check", str(repo))
    assert checked.returncode == 1
    assert "never api/CHANGES.md" in checked.stdout


def test_cli_reports_a_malformed_file_and_bad_usage(tmp_path: Path) -> None:
    repo = changelog(tmp_path, {"2026-11-20/a.md": "- a\n"}, RENDERED)
    assert run("--check", str(repo)).returncode == 1
    assert run(str(repo)).returncode == 1
    assert run("--write", "--check", str(repo)).returncode == 2
    assert run("--fix", str(repo)).returncode == 2
    assert run(str(repo), str(repo)).returncode == 2


def test_main_in_process(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    repo = changelog(tmp_path, FILES)
    assert ac.main([str(repo)]) == 0
    assert capsys.readouterr().out == RENDERED
    assert ac.main(["--write", str(repo)]) == 0
    assert ac.main(["--check", str(repo)]) == 0
    shutil.rmtree(repo / "api" / "changes" / "2026-11-13")
    assert ac.main(["--check", str(repo)]) == 1
    assert "no file in" in capsys.readouterr().out
