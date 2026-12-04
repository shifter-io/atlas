#!/usr/bin/env bash
# FAST-MAIN-1: the suspects of a failed full-testing job (Maestro's docs/ci-split.md, Rule 3
# step 5). A push to main can hold several merged pull requests (the merge queue merges up to 5 at
# once); the job names every commit of its push, earliest first, in one annotation line, and
# Maestro reverts their pull requests instead of only the newest one.
# Usage: suspects.sh <the push's before sha>   (env: GITHUB_SHA, the commit the job tested)
# A missing, all-zero or unknown before sha names GITHUB_SHA alone. It never fails: the job has
# already failed, and a missing annotation only means Maestro reverts the newest commit.
set -uo pipefail
before=${1:-}
head=${GITHUB_SHA:?GITHUB_SHA is not set}
shas=""
if [ -n "${before//0/}" ]; then
  shas=$(git rev-list --reverse "$before..$head" 2>/dev/null | paste -sd' ' -) || shas=""
fi
[ -n "$shas" ] || shas=$head
echo "::error::suspects: $shas"
