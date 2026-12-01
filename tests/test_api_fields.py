"""SHARED-LISTS-2: api/FIELDS.md is put together from one file per section in api/fields/."""

from __future__ import annotations

import hashlib
import importlib.util
import io
import subprocess
import sys
import tarfile
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
SCRIPT = ROOT / "scripts" / "api_fields.py"
_spec = importlib.util.spec_from_file_location("api_fields", SCRIPT)
af = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(af)

# api/FIELDS.md when its 52 sections moved to api/fields/ (SHARED-LISTS-2): the files of the
# commit that added api/fields/order.txt must give back exactly these bytes.
MOVED_SHA256 = "059c51c0d13074e386aa70bdbbbf59aac427a2e7278663855a1b6ba0be760bc6"
MOVED_BYTES = 236907
MOVED_SECTIONS = 52


def git(*args: str) -> subprocess.CompletedProcess[bytes]:
    return subprocess.run(["git", "-C", str(ROOT), *args], capture_output=True, check=False)


def test_the_move_gave_back_fields_md_byte_for_byte(tmp_path: Path) -> None:
    log = git("log", "--diff-filter=A", "--reverse", "--format=%H", "--", "api/fields/order.txt")
    commits = log.stdout.decode().split()
    if log.returncode or not commits:
        pytest.skip("no git history with api/fields/order.txt here (CI checks out all of it)")
    archive = git("archive", "--format=tar", commits[0], "api/fields", "api/FIELDS.md")
    assert archive.returncode == 0, archive.stderr
    with tarfile.open(fileobj=io.BytesIO(archive.stdout)) as tar:
        tar.extractall(tmp_path, filter="data")
    combined = (tmp_path / af.COMBINED).read_bytes()
    assert (hashlib.sha256(combined).hexdigest(), len(combined)) == (MOVED_SHA256, MOVED_BYTES)
    sections = af.load(tmp_path)
    assert len(sections) == MOVED_SECTIONS
    assert af.render(sections).encode("utf-8") == combined
    assert af.check(tmp_path) == ([], [])


def test_the_repository_passes_the_check() -> None:
    problems, _changed = af.check(ROOT)
    assert problems == []


ORDER = ["intro.md", "a.md", "b.md"]
FILES = {
    "intro.md": "# Fields\n\nIntro.\n\n",
    "a.md": "## A\n\nText with #12 inside.\n\n```\n# not a heading\n```\n\n",
    "b.md": "### B\n\n- b\n",
}
RENDERED = "".join(FILES[name] for name in ORDER)


def fields(tmp_path: Path, files: dict[str, str] = FILES, order: list[str] = ORDER) -> Path:
    folder = tmp_path / "api" / "fields"
    folder.mkdir(parents=True)
    for name, text in files.items():
        (folder / name).write_text(text, encoding="utf-8")
    lines = "# A comment\n\n" + "".join(f"{name}\n" for name in order)
    (folder / "order.txt").write_text(lines, encoding="utf-8")
    (folder / "README.md").write_text("# How\n", encoding="utf-8")
    assert af.main(["--write", str(tmp_path)]) == 0
    return tmp_path


def edit(repo: Path, path: str, old: str, new: str) -> None:
    target = repo / path
    target.write_text(target.read_text(encoding="utf-8").replace(old, new), encoding="utf-8")


def test_render_follows_the_order_and_ignores_fenced_and_inline_hashes(tmp_path: Path) -> None:
    repo = fields(tmp_path)
    assert (repo / "api" / "FIELDS.md").read_text(encoding="utf-8") == RENDERED
    assert af.split(RENDERED) == [FILES[name] for name in ORDER]
    written = (repo / "api" / "fields" / "written.txt").read_text(encoding="utf-8")
    assert written.startswith("# Written by") and written.endswith(" b.md\n")
    assert af.check(repo) == ([], [])


def test_split_needs_a_heading_first() -> None:
    with pytest.raises(af.FieldsError, match="text before its first heading"):
        af.split("Intro.\n# Fields\n")
    with pytest.raises(af.FieldsError, match="text before its first heading"):
        af.split("")


@pytest.mark.parametrize(
    ("files", "order", "message"),
    [
        (FILES, [*ORDER, "Bad_Name.md"], "is not a section file name"),
        (FILES, [*ORDER, "a.md"], "a.md is listed twice"),
        (FILES, [*ORDER, "c.md"], "c.md is listed, but there is no such file"),
        ({**FILES, "c.md": "## C\n"}, ORDER, "a section file api/fields/order.txt does not list"),
        ({**FILES, "b.md": "### B\n\n## C\n"}, ORDER, "one heading line and its text"),
        ({**FILES, "b.md": "### B"}, ORDER, "one heading line and its text"),
        ({**FILES, "b.md": "B\n"}, ORDER, "one heading line and its text"),
    ],
)
def test_load_refuses_a_broken_layout(
    tmp_path: Path, files: dict[str, str], order: list[str], message: str
) -> None:
    folder = tmp_path / "api" / "fields"
    folder.mkdir(parents=True)
    for name, text in files.items():
        (folder / name).write_text(text, encoding="utf-8")
    (folder / "order.txt").write_text("".join(f"{n}\n" for n in order), encoding="utf-8")
    with pytest.raises(af.FieldsError, match=message):
        af.load(tmp_path)


def test_check_fails_a_hand_edit_of_the_combined_file(tmp_path: Path) -> None:
    repo = fields(tmp_path)
    edit(repo, "api/FIELDS.md", "- b\n", "- b, by hand\n")
    problems, _ = af.check(repo)
    assert problems == ["api/FIELDS.md '### B': not what --write wrote from api/fields/b.md"]


def test_check_fails_a_section_added_by_hand(tmp_path: Path) -> None:
    repo = fields(tmp_path)
    edit(repo, "api/FIELDS.md", "### B\n", "## New\n\n### B\n")
    problems, _ = af.check(repo)
    assert problems == [
        "api/FIELDS.md '## New': not what --write wrote from api/fields/b.md",
        "api/FIELDS.md: 4 sections, --write wrote 3 (api/fields/written.txt)",
    ]


def test_sections_changed_since_the_last_write_wait_for_it(tmp_path: Path) -> None:
    repo = fields(tmp_path)
    edit(repo, "api/fields/a.md", "Text", "Edited text")
    (repo / "api" / "fields" / "c.md").write_text("## C\n", encoding="utf-8")
    edit(repo, "api/fields/order.txt", "b.md\n", "c.md\n")
    (repo / "api" / "fields" / "b.md").unlink()
    assert af.check(repo) == ([], ["a.md", "c.md", "b.md"])
    assert af.main(["--write", str(repo)]) == 0
    assert af.check(repo) == ([], [])


def test_a_moved_section_waits_for_the_write(tmp_path: Path) -> None:
    repo = fields(tmp_path)
    edit(repo, "api/fields/order.txt", "a.md\nb.md\n", "b.md\na.md\n")
    assert af.check(repo) == ([], ["(the order of api/fields/order.txt)"])


def test_check_refuses_a_malformed_record(tmp_path: Path) -> None:
    repo = fields(tmp_path)
    edit(repo, "api/fields/written.txt", " a.md", "a.md")
    with pytest.raises(af.FieldsError, match="is not `<SHA-256> <file>`"):
        af.check(repo)


def run(*args: str) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        [sys.executable, str(SCRIPT), *args], capture_output=True, text=True, check=False
    )


def test_cli_prints_and_checks(tmp_path: Path) -> None:
    repo = fields(tmp_path)
    edit(repo, "api/fields/b.md", "- b", "- b2")
    printed = run(str(repo))
    assert (printed.returncode, printed.stdout) == (0, RENDERED.replace("- b", "- b2"))
    checked = run("--check", str(repo))
    assert (checked.returncode, checked.stdout) == (
        0,
        "api/FIELDS.md is what --write wrote; 1 sections changed since: ['b.md']\n",
    )


def test_main_in_process(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    repo = fields(tmp_path)
    assert af.main([str(repo)]) == 0
    assert capsys.readouterr().out == RENDERED
    assert af.main(["--check", str(repo)]) == 0
    assert "0 sections changed since" in capsys.readouterr().out
    edit(repo, "api/FIELDS.md", "Intro.", "Hand.")
    assert af.main(["--check", str(repo)]) == 1
    assert "never api/FIELDS.md" in capsys.readouterr().out
    (repo / "api" / "fields" / "order.txt").unlink()
    assert af.main([str(repo)]) == 1
    assert "order.txt" in capsys.readouterr().out
    assert af.main(["--write", "--check"]) == 2
    assert af.main(["--fix"]) == 2
    assert af.main(["a", "b"]) == 2
