"""SHARED-LISTS-3: the docs pages' appended paragraphs are one file each in docs/paragraphs/."""

from __future__ import annotations

import hashlib
import importlib.util
import re
import subprocess
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
SCRIPT = ROOT / "scripts" / "doc_paragraphs.py"
_spec = importlib.util.spec_from_file_location("doc_paragraphs", SCRIPT)
dp = importlib.util.module_from_spec(_spec)
sys.path.insert(0, str(SCRIPT.parent))  # the script imports api_changes from its own folder
try:
    _spec.loader.exec_module(dp)
finally:
    sys.path.remove(str(SCRIPT.parent))

# docs/index.html's lines before the move (SHARED-LISTS-3): its paragraphs 0010 to 0050 and 0010
# to 0110 of these folders must give back exactly these bytes, and the page without the four
# marker lines must be the page as it was. A folder added since (not in MOVED) is a part of its own
# lines, cut into a line of the old page: the page without it and the line break before it is the
# old page too. A deliberate change of the page outside its parts updates PAGE_BEFORE in the same
# pull request: FAST-MAIN-3 rewrote section 7's tier1 sentence and moved its "How a change reaches
# main" paragraph, which described the CI before fast main, into index-ci/. HELD-RANK-1 rewrote
# the "What the API serves of a held window" part of the STANDING-FREEZE-1 paragraph, and
# HELD-POOL-1 its kept pool, place, list, estimate and overlap sentences. PULSE-REFUSED-SKIP-1
# added the batch_runs row and its not_measured_hours sentences to the tables and the
# STANDING-FREEZE-1 paragraph. INGEST-OVERLAP-OFF-1 marked the provider_overlap row frozen.
# IP-RETENTION-2 rewrote the ip_addresses, product_ips, pool_ips and scope_stats rows (schema v25)
# and said in the CALC-INC-2 paragraph that a new IP is one not seen in the previous 31 days.
# WEBSHARE-502-AUTH-1 added the gateway_auth error category to the error categories line.
# ARCHIVE-PURGE-LOCK-1 said in the daily archive job paragraph that a day's partition is detached.
MOVED = {
    "docs/paragraphs/index-latency": (
        "83bfbb4aeaa876a13d694825f1ec347bf3f3032e743a50bd84132333b17496e4",
        10162,
    ),
    "docs/paragraphs/index-browser-scores": (
        "cd16f111a01dfb123c7abb319214ffd520fdc9b4e2cbf47faa534caf62f27a37",
        17796,
    ),
}
PAGE_BEFORE = "d4856fba2badc9b6c9da2c50dec6d90f7cdca486072d64b41c993c930e73375e"
LATER_PART = re.compile(
    r"\n<!-- (docs/paragraphs/[a-z0-9-]+)/: [^\n]* -->\n.*?<!-- end of \1/ -->\n", re.DOTALL
)


def without_later_parts(text: str) -> str:
    """The page without the parts of folders added after the move."""
    return LATER_PART.sub(lambda m: m.group(0) if m.group(1) in MOVED else "", text)


@pytest.mark.parametrize("folder", sorted(MOVED))
def test_the_moved_paragraphs_are_the_old_page_byte_for_byte(folder: str) -> None:
    paths = sorted((ROOT / folder).glob("0[0-9][0-9][0-9]-*.html"))
    moved = "".join(path.read_text(encoding="utf-8") for path in paths).encode("utf-8")
    assert (hashlib.sha256(moved).hexdigest(), len(moved)) == MOVED[folder]


def test_the_page_without_its_marker_lines_is_the_old_page() -> None:
    text = without_later_parts((ROOT / "docs" / "index.html").read_text(encoding="utf-8"))
    kept = [line for line in text.splitlines(keepends=True) if not line.startswith("<!-- ")]
    assert len(text.splitlines()) - len(kept) == 4
    assert hashlib.sha256("".join(kept).encode("utf-8")).hexdigest() == PAGE_BEFORE


def test_the_repository_pages_are_their_files() -> None:
    problems, _ = dp.check(ROOT)
    assert problems == []
    assert set(MOVED) <= set(dp.load(ROOT))


def part(name: str, lines: str) -> str:
    start = f"<!-- docs/paragraphs/{name}/: written by scripts/doc_paragraphs.py -->\n"
    return f"{start}{lines}<!-- end of docs/paragraphs/{name}/ -->\n"


A, B, C = "<p>a</p>\n", '<p class="x"><strong>B (B-1).</strong> b</p>\n', "<p>c</p>\n"
FILES = {"one/0010-a.html": A, "one/0020-b.html": B, "two/1500-c.html": C}
PAGE = "<section>\n" + part("one", A + B) + "<p>hand</p>\n" + part("two", C) + "</section>\n"


def docs(tmp_path: Path, files: dict[str, str], page: str | None = PAGE) -> Path:
    folder = tmp_path / "docs" / "paragraphs"
    folder.mkdir(parents=True)
    (folder / "README.md").write_text("how\n", encoding="utf-8")
    for name, text in files.items():
        (folder / name).parent.mkdir(parents=True, exist_ok=True)
        (folder / name).write_text(text, encoding="utf-8")
    if page is not None:
        (tmp_path / "docs" / "page.html").write_text(page, encoding="utf-8")
    (tmp_path / "docs" / "other.html").write_text("<p>no part</p>\n", encoding="utf-8")
    return tmp_path


def test_write_puts_the_files_in_number_order_between_the_lines(tmp_path: Path) -> None:
    repo = docs(tmp_path, {**FILES, "one/0015-z.html": "<p>z</p>\n", "one/0015-y.html": C})
    dp.write(repo)
    text = (repo / "docs" / "page.html").read_text(encoding="utf-8")
    assert text == PAGE.replace(A + B, A + C + "<p>z</p>\n" + B)
    assert (repo / "docs" / "other.html").read_text(encoding="utf-8") == "<p>no part</p>\n"
    assert dp.check(repo) == ([], 0)


def test_check_allows_newer_files_without_a_write(tmp_path: Path) -> None:
    repo = docs(tmp_path, {**FILES, "one/1600-new.html": "<p>new</p>\n"})
    assert dp.check(repo) == ([], 1)


@pytest.mark.parametrize(
    ("page", "expected"),
    [
        (PAGE.replace("<p>a</p>", "<p>a edited</p>"), "a line that no file there holds"),
        (PAGE.replace(A + B, B + A), "out of their order"),
        (PAGE.replace(A + B, A + A + B), "twice"),
        (PAGE.replace(A + B, A + B + "\n"), "a line that no file there holds"),
        (PAGE.replace(part("two", C), part("two", C) + part("two", C)), "a second generated part"),
        (PAGE.replace(part("two", C), ""), "two/: no page has its generated part"),
        (PAGE + part("gone", ""), "gone/, which is not a folder"),
    ],
)
def test_check_fails_on_a_hand_edit(tmp_path: Path, page: str, expected: str) -> None:
    problems, _ = dp.check(docs(tmp_path, FILES, page))
    assert any(expected in problem for problem in problems), problems


@pytest.mark.parametrize(
    ("name", "text", "expected"),
    [
        ("one/a.html", A, "named <number>-<name>.html"),
        ("one/0030-c.md", A, "named <number>-<name>.html"),
        ("one/0030-c.html", "<p>c</p>", "one line, <p> to </p>"),
        ("one/0030-c.html", "<p>c\nd</p>\n", "one line, <p> to </p>"),
        ("one/0030-c.html", "<div>c</p>\n", "one line, <p> to </p>"),
        ("loose.html", A, "goes in its section's folder"),
    ],
)
def test_load_refuses_a_malformed_file(tmp_path: Path, name: str, text: str, expected: str) -> None:
    with pytest.raises(dp.ParagraphsError, match=expected):
        dp.load(docs(tmp_path, {**FILES, name: text}))


def test_load_refuses_an_empty_folder(tmp_path: Path) -> None:
    repo = docs(tmp_path, FILES)
    (repo / "docs" / "paragraphs" / "empty").mkdir()
    with pytest.raises(dp.ParagraphsError, match="an empty folder"):
        dp.load(repo)


def test_a_part_needs_its_end_line(tmp_path: Path) -> None:
    unended = PAGE.replace("<!-- end of docs/paragraphs/one/ -->\n", "")
    with pytest.raises(dp.ParagraphsError, match="one/ has no end line"):
        dp.check(docs(tmp_path, FILES, unended))


def test_write_refuses_a_part_without_its_folder(tmp_path: Path) -> None:
    repo = docs(tmp_path, FILES, PAGE + part("gone", ""))
    with pytest.raises(dp.ParagraphsError, match="a generated part with no folder"):
        dp.write(repo)
    assert (repo / "docs" / "page.html").read_text(encoding="utf-8") == PAGE + part("gone", "")


def run(*args: str) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        [sys.executable, str(SCRIPT), *args], capture_output=True, text=True, check=False
    )


def test_cli_writes_and_checks(tmp_path: Path) -> None:
    repo = docs(tmp_path, {**FILES, "two/1600-d.html": "<p>d</p>\n"})
    checked = run("--check", str(repo))
    assert checked.returncode == 0
    assert "1 newer paragraphs wait for --write" in checked.stdout
    assert run("--write", str(repo)).returncode == 0
    assert "<p>c</p>\n<p>d</p>\n<!-- end" in (repo / "docs" / "page.html").read_text()
    assert "0 newer paragraphs" in run("--check", str(repo)).stdout


def test_cli_fails_on_a_hand_edit_and_says_where_to_add(tmp_path: Path) -> None:
    checked = run("--check", str(docs(tmp_path, FILES, PAGE.replace("<p>c</p>", "<p>e</p>"))))
    assert checked.returncode == 1
    assert "never a generated part" in checked.stdout


def test_cli_reports_a_malformed_file_and_bad_usage(tmp_path: Path) -> None:
    repo = docs(tmp_path, {**FILES, "one/x.html": A})
    assert run("--check", str(repo)).returncode == 1
    assert run("--write", str(repo)).returncode == 1
    assert run(str(repo)).returncode == 2
    assert run("--write", "--check", str(repo)).returncode == 2
    assert run("--check", str(repo), str(repo)).returncode == 2


def test_main_in_process(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    repo = docs(tmp_path, FILES)
    assert dp.main(["--write", str(repo)]) == 0
    assert dp.main(["--check", str(repo)]) == 0
    assert "0 newer paragraphs" in capsys.readouterr().out
    (repo / "docs" / "paragraphs" / "one" / "0010-a.html").write_text("<p>a2</p>\n")
    assert dp.main(["--check", str(repo)]) == 1
    assert "never a generated part" in capsys.readouterr().out
