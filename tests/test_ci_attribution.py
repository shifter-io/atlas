"""The commit-message AI attribution step of ci.yml, run with grep as CI runs it (#1560)."""

from __future__ import annotations

import re
import subprocess
from pathlib import Path

import pytest

WORKFLOW = Path(__file__).resolve().parents[1] / ".github" / "workflows" / "ci.yml"


def _pattern() -> str:
    """The step's pattern, as CI runs it."""
    step = WORKFLOW.read_text().split("- name: No AI attribution", 1)[1].split("- name:", 1)[0]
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
