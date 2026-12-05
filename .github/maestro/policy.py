#!/usr/bin/env python3
"""The `maestro-policy` CI check: PR size, privacy, AI attribution and the Expedite line. Standard library and git only.

  maestro-policy --base <ref> --head <ref> [--pr-body-file FILE] [--issues-repo OWNER/REPO] [--head-branch NAME]

Size counts changed lines (added + deleted) of production files between the merge base and head. Tests, docs,
lockfiles and fuzz harnesses don't count; nor do unit-test module folders (`*_tests/` below `src/`). Files the
repo's .gitattributes marks `linguist-generated` (GitHub's own marker) are generated and don't count; nor do files
it marks `maestro-nonproduction` (tests, spikes or anything else the repo's own rules call non-production).
A pure move counts once: a pair git's rename detection finds at 90% similarity, counted the same way at both ends,
counts only its changed lines; if git skips rename detection, moved files count in full.
Warning above 400, failure above 800 unless the PR body has a `Size-exception:` line approved by the owner that
grants this count: its number, written `<N> lines` (e.g. `Size-exception: owner Question 54, 1,036 lines`), is this
counter's added plus deleted lines, and the PR fails above it. A line with no such number fails too.
Privacy scans added lines for absolute home paths, private keys and tokens.
An `Expedite: <reason>` line in the PR body (an urgent change, RULES.md Quality) needs a reason. A `Hold: <reason>`
line fails the check while it is there, so it blocks the merge even with auto-merge on (#341).
Attribution scans commit messages and the PR body. With --issues-repo (the project's task issues live in another repo;
an empty value turns it off) the PR body's first line must be `Closes OWNER/REPO#<n>`, or, for maestro-postmerge's
revert of a PR that closed no issue, `Reverts <full sha>: ` of a commit on the base, on the same-repo head branch
(--head-branch) `revert-<n>-...` that `gh pr revert` makes (a name convention, not proof the diff is that revert);
never on the first line alone. Exit 1 on any failure.
"""
import argparse
import fnmatch
import os
import re
import subprocess
import sys

WARN, HARD = 400, 800
EXCEPTION = re.compile(r"^Size-exception:(.*)$", re.M)
EXPEDITE = re.compile(r"^Expedite:(.*)$", re.M)  # an urgent change (RULES.md Quality); maestro-postmerge reads it
HOLD = re.compile(r"^[ \t]*Hold:(.*)$", re.I | re.M)  # the watcher's HOLD_LINE: keep this PR unmerged (#341)
REVERTS, REVERT_BRANCH = re.compile(r"Reverts ([0-9a-f]{40}): "), re.compile(r"revert-\d+-")  # maestro-postmerge's
GRANTED = re.compile(r"\b(\d{1,3}(?:,\d{3})+|\d+)\s+lines?\b")
NOT_PRODUCTION = ("*.md", "*.rst", "*.txt", "docs/*", "*/docs/*", "test/*", "tests/*", "*/test/*", "*/tests/*",
                  "test_*", "*/test_*", "*_test.*", "*.test.*", "*.spec.*", "tests.rs", "*/tests.rs", "*_tests.rs",
                  "src/*_tests/*", "*/src/*_tests/*", "fuzz/*", "*/fuzz/*", "testdata/*", "*/testdata/*",
                  "*/fixtures/*", "*/golden/*", "*/generated/*", "vendor/*", "*.snap", "*.lock", "go.sum",
                  "package-lock.json", "pnpm-lock.yaml", "yarn.lock", "LICENSE*")
PRIVATE = (("an absolute home path", re.compile(r"/(Users|home)/(?!(runner|ubuntu|runneradmin)/)[A-Za-z][\w.-]*/")),
           ("a private key", re.compile(r"-----BEGIN [A-Z ]*PRIVATE KEY-----")),
           ("a token", re.compile(r"\b(gh[pousr]_[A-Za-z0-9_.-]{20,}|github_[p]at_[A-Za-z0-9_]{20,}|sk-[A-Za-z0-9_-]{20,}"
                                  r"|AKIA[0-9A-Z]{16}|xox[abp]-[A-Za-z0-9-]{10,}|dop_v[1]_[a-f0-9]{20,})")))
PLACEHOLDER = re.compile(r"FAKE|EXAMPLE", re.I)  # test fixtures and documentation keys
AI = r"(claude|anthropic|openai|chatgpt|copilot|cursor|gemini|codex)"
ATTRIBUTION = (re.compile(r"^[ \t]*co-authored-by:[^\n]*\b" + AI + r"\b", re.I | re.M),
               re.compile(r"noreply@anthropic\.com", re.I),
               re.compile("\U0001f916"),
               re.compile(r"generated (?:with|by)\s*\[?\s*(?:" + AI + r"|an? ai\b)", re.I))


def git(*args):
    return subprocess.run(["git"] + list(args), check=True, capture_output=True, text=True).stdout


def production(path):
    return not any(fnmatch.fnmatch(path, pat) or fnmatch.fnmatch(os.path.basename(path), pat)
                   for pat in NOT_PRODUCTION)


def marked(paths):
    """The paths .gitattributes marks `linguist-generated` or `maestro-nonproduction` (set or true), read at the
    checked-out head."""
    if not paths:
        return set()
    attrs = ["linguist-generated", "maestro-nonproduction"]
    out = subprocess.run(["git", "check-attr", "-z"] + attrs + ["--"] + list(paths),
                         capture_output=True, text=True).stdout.split("\0")
    return {out[i] for i in range(0, len(out) - 2, 3) if out[i + 2] in ("set", "true")}


def counted(path, skip):
    return production(path) and path not in skip


def size(numstat, skip=frozenset()):
    """Changed production lines from `git diff --numstat` output; binary and `skip` files count 0."""
    total = 0
    for line in numstat.splitlines():
        added, deleted, path = line.split("\t", 2)
        if counted(path, skip) and added != "-":
            total += int(added) + int(deleted)
    return total


def moves(merge_base, head):
    """Renamed pairs (old, new, changed lines) by git's rename detection at 90%, binary ones left out; None when git
    skipped the detection (its rename limit)."""
    out = subprocess.run(["git", "diff", "--numstat", "-z", "--find-renames=90%", merge_base, head],
                         check=True, capture_output=True, text=True)
    if "rename detection was skipped" in out.stderr:
        return None
    pairs, fields = [], iter(out.stdout.split("\0"))
    for field in fields:
        stat = field.split("\t")
        if len(stat) == 3 and stat[2] == "":
            old, new = next(fields), next(fields)
            if stat[0] != "-":
                pairs.append((old, new, int(stat[0]) + int(stat[1])))
    return pairs


def unmoved(merge_base, head, numstat, skip):
    """The lines a move does not count and the report: a moved pair counted at both ends counts only its own changed
    lines instead of its old and new file in full."""
    pairs = moves(merge_base, head)
    if pairs is None:
        return 0, ["size: git skipped rename detection (its rename limit), so moved files count in full"]
    full = {}
    for line in numstat.splitlines():
        added, deleted, path = line.split("\t", 2)
        full[path] = 0 if added == "-" else int(added) + int(deleted)
    saved, notes = 0, []
    for old, new, changed in pairs:
        if old in full and new in full and counted(old, skip) and counted(new, skip):
            saved += full[old] + full[new] - changed
            notes.append("moved: %s -> %s (%d changed lines)" % (old, new, changed))
    if notes:
        notes.append("size: %d files moved, %d lines not counted" % (len(notes), saved))
    return saved, notes


def size_exception(lines, body):
    """The size errors for a count over the hard limit: none when the body's `Size-exception:` line grants at least
    `lines` as `<N> lines`."""
    line = EXCEPTION.search(body)
    if not line:
        return ["size: %d > %d; split the work or add an owner-approved `Size-exception:` line" % (lines, HARD)]
    granted = GRANTED.search(line.group(1))
    if not granted:
        return ["size: %d > %d and the `Size-exception:` line has no `<N> lines` number; write the owner's granted "
                "number (this check's added plus deleted lines)" % (lines, HARD)]
    allowed = int(granted.group(1).replace(",", ""))
    if lines > allowed:
        return ["size: %d > %d, the number on the `Size-exception:` line; split the work or ask the owner for a new "
                "number" % (lines, allowed)]
    return []


def privacy(diff):
    """Problems in added lines of a unified diff, as 'file: what'."""
    found, current = [], "?"
    for line in diff.splitlines():
        if line.startswith("+++ "):
            current = line[6:] if line.startswith("+++ b/") else line[4:]
        elif line.startswith("+") and not line.startswith("+++"):
            if not PLACEHOLDER.search(line):
                found += ["%s: %s" % (current, what) for what, rx in PRIVATE if rx.search(line)]
    return sorted(set(found))


def attribution(text):
    return any(rx.search(text) for rx in ATTRIBUTION)


def closes_line(body, issues, branch="", on_base=lambda sha: False):
    """An error when the body's first non-empty line is not `Closes <issues>#<n>` (or Fixes / Resolves), else None.
    A revert by maestro-postmerge of a PR that closed no issue passes too: `Reverts <full sha>: ` of a commit `on_base`
    finds, on its `revert-<n>-...` branch."""
    first = next((ln.strip() for ln in body.splitlines() if ln.strip()), "")
    if re.match(r"(?:closes|fixes|resolves)\s+%s#\d+\b" % re.escape(issues), first, re.I):
        return None
    reverts = REVERTS.match(first)
    if reverts and REVERT_BRANCH.match(branch or "") and on_base(reverts.group(1)):
        return None
    return "closes: the PR body must start with `Closes %s#<issue>` (a bare #<n> closes nothing here)" % issues


def check(base, head, body, issues=None, branch=""):
    merge_base = git("merge-base", base, head).strip()
    errors, notes = [], []
    numstat = git("diff", "--numstat", "--no-renames", merge_base, head)
    skip = marked([ln.split("\t", 2)[2] for ln in numstat.splitlines()])
    saved, moved = unmoved(merge_base, head, numstat, skip)
    lines = size(numstat, skip) - saved
    notes += ["size: %d changed production lines" % lines] + moved
    over = size_exception(lines, body) if lines > HARD else []
    errors += over
    if lines > WARN and not over:
        notes.append("size: above %d, the PR body must say why the change belongs together" % WARN)
    errors += ["privacy: " + p for p in privacy(git("diff", "--no-renames", merge_base, head))]
    if attribution(git("log", "--format=%B", "%s..%s" % (merge_base, head))):
        errors.append("attribution: a commit message carries AI attribution")
    if attribution(body):
        errors.append("attribution: the PR body carries AI attribution")
    for reason in [r.strip() for r in EXPEDITE.findall(body)]:
        notes += ["expedite: " + reason] if reason else []
        errors += [] if reason else ["expedite: the `Expedite:` line needs a reason (`Expedite: <why it can't wait>`)"]
    errors += ["Hold:%s (remove the line to let it merge)" % r.rstrip() for r in HOLD.findall(body)]
    def on_base(sha):
        ancestor = ["git", "merge-base", "--is-ancestor", sha, merge_base]
        return subprocess.run(ancestor, capture_output=True).returncode == 0
    closes = closes_line(body, issues, branch, on_base) if issues else None
    errors += [closes] if closes else []
    return errors, notes


def main(argv=None):
    ap = argparse.ArgumentParser()
    ap.add_argument("--base", required=True)
    ap.add_argument("--head", default="HEAD")
    ap.add_argument("--pr-body-file")
    ap.add_argument("--issues-repo", default="")
    ap.add_argument("--head-branch", default="", help="the PR's head branch when it is in this repo (not a fork)")
    a = ap.parse_args(argv)
    body = open(a.pr_body_file).read() if a.pr_body_file else ""
    errors, notes = check(a.base, a.head, body, a.issues_repo.strip(), a.head_branch.strip())
    report = "\n".join(notes + ["FAIL " + e for e in errors] + ["ok" if not errors else ""]).strip()
    print(report)
    if os.environ.get("GITHUB_STEP_SUMMARY"):
        with open(os.environ["GITHUB_STEP_SUMMARY"], "a") as f:
            f.write("```\n%s\n```\n" % report)
    return 1 if errors else 0


if __name__ == "__main__":
    sys.exit(main())
