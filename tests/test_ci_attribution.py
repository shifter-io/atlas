"""The commit-message AI attribution step of ci.yml, run as CI runs it (#1560)."""

from __future__ import annotations

import re
import subprocess
from pathlib import Path

import pytest
import yaml

ROOT = Path(__file__).resolve().parents[1]
WORKFLOW = ROOT / ".github" / "workflows" / "ci.yml"
EXEMPT = "scripts/ci/attribution-exempt.txt"


def _step() -> str:
    """The step's script, as CI runs it."""
    for job in yaml.safe_load(WORKFLOW.read_text())["jobs"].values():
        for step in job.get("steps", []):
            if step.get("name", "").startswith("No AI attribution"):
                return step["run"]
    raise LookupError("no attribution step")


def _pattern() -> str:
    """The step's pattern, as CI runs it."""
    step = _step()
    found = re.search(r"pattern='([^']*)'", step)
    assert found and 'grep -iqE "$pattern"' in step
    return found.group(1)


def _flagged(message: str) -> bool:
    """True when the step would fail on a commit with this message."""
    done = subprocess.run(["grep", "-iqE", _pattern()], input=message, text=True)
    assert done.returncode in (0, 1)
    return done.returncode == 0


# Built from parts so this file's own text carries no attribution line.
GEN = "Generated" + " with"
AT = "@"
FLAGGED = [
    "\U0001f916 " + GEN + " [Claude Code](https://claude.com/claude-code)",
    GEN + " [Claude Code]",
    GEN.lower() + " Claude",
    "body\n\n" + GEN.upper() + " a tool",
    "Co-Authored-By: Claude <noreply" + AT + "anthropic.com>",
    "co-authored-by: GitHub Copilot <x" + AT + "example.com>",
    "Co-authored-by: Cursor Agent <x" + AT + "example.com>",
    "noreply" + AT + "anthropic.com",
]
CLEAN = [
    "the doc pages were re" + GEN.lower() + " `scripts/doc_paragraphs.py --write`",
    "re" + GEN.lower() + " scripts/x",
    "Regenerated" + " with the new seed",
    "CLAUDE.md names the rule",
    "Co-authored-by: Dev <1+dev" + AT + "users.noreply.github.com>",
]


@pytest.mark.parametrize("message", FLAGGED)
def test_attribution_fails(message: str) -> None:
    assert _flagged(message)


@pytest.mark.parametrize("message", CLEAN)
def test_ordinary_text_passes(message: str) -> None:
    assert not _flagged(message)


def _git(repo: Path, *args: str) -> str:
    ident = ["-c", "user.name=t", "-c", "user.email=t@example.com", "-c", "commit.gpgsign=false"]
    done = subprocess.run(["git", *ident, *args], cwd=repo, capture_output=True, text=True)
    assert done.returncode == 0, done.stderr
    return done.stdout.strip()


def _commit(repo: Path, message: str) -> str:
    _git(repo, "commit", "-q", "--allow-empty", "-m", message)
    return _git(repo, "rev-parse", "HEAD")


def _run_step(repo: Path, base: str) -> subprocess.CompletedProcess[str]:
    """The step as GitHub runs a bash step, from the repo root with BASE set."""
    shell = ["bash", "--noprofile", "--norc", "-eo", "pipefail", "-c", _step()]
    env = {"BASE": base, "PATH": "/usr/bin:/bin:/usr/local/bin"}
    return subprocess.run(shell, cwd=repo, env=env, capture_output=True, text=True)


def _repo(tmp_path: Path, exempt: str) -> tuple[Path, str]:
    """A repo with the exemption file, and its first commit as BASE."""
    (tmp_path / "scripts" / "ci").mkdir(parents=True)
    (tmp_path / EXEMPT).write_text(exempt)
    _git(tmp_path, "init", "-q")
    _git(tmp_path, "add", ".")
    return tmp_path, _commit(tmp_path, "base")


NAMES_PATTERN = "the `co-authored-by:` trailer check and the `noreply" + AT + "anthropic` check"


def test_real_exemption_file_lists_full_shas() -> None:
    lines = [ln for ln in (ROOT / EXEMPT).read_text().splitlines() if ln and not ln.startswith("#")]
    assert lines and all(re.fullmatch(r"[0-9a-f]{40}( .+)?", ln) for ln in lines)


def test_exempt_commit_is_skipped(tmp_path: Path) -> None:
    repo, base = _repo(tmp_path, "# note\n\n")
    named = _commit(repo, "card\n\n" + NAMES_PATTERN)
    _commit(repo, "re" + GEN.lower() + " the docs")
    assert _run_step(repo, base).returncode == 1
    (repo / EXEMPT).write_text("# reviewed\n" + named + " CARD-1 (#1)\n" + "0" * 40 + "\n")
    done = _run_step(repo, base)
    assert done.returncode == 0, done.stdout + done.stderr


@pytest.mark.parametrize("message", [NAMES_PATTERN, *FLAGGED])
def test_non_exempt_commit_fails(tmp_path: Path, message: str) -> None:
    repo, base = _repo(tmp_path, "")
    exempt = _commit(repo, NAMES_PATTERN)
    (repo / EXEMPT).write_text(exempt + "\n")
    bad = _commit(repo, "card\n\n" + message)
    _commit(repo, "later")
    done = _run_step(repo, base)
    assert done.returncode == 1 and bad in done.stdout


def test_exempt_prefix_or_comment_does_not_exempt(tmp_path: Path) -> None:
    repo, base = _repo(tmp_path, "")
    bad = _commit(repo, NAMES_PATTERN)
    (repo / EXEMPT).write_text(bad[:12] + "\n# " + bad + "\n " + bad + "\n")
    assert _run_step(repo, base).returncode == 1


def test_clean_range_and_empty_range_pass(tmp_path: Path) -> None:
    repo, base = _repo(tmp_path, "")
    assert _run_step(repo, base).returncode == 0
    for message in CLEAN:
        _commit(repo, message)
    assert _run_step(repo, base).returncode == 0
