#!/usr/bin/env bash
# FAST-MAIN-1: the suspects of a failed full-testing job (Maestro's docs/ci-split.md, Rule 3
# step 5): every commit this round tests that no earlier round tested, earliest first, in one
# annotation line, so Maestro reverts their pull requests instead of only the newest one.
# A round can test several merges: the merge queue merges up to 5 at once, and full-testing.yml's
# concurrency replaces a waiting round with the newer push, so a cancelled round's commits are
# tested by the next one. The boundary is the head of the newest earlier full-testing run that
# was not cancelled and is an ancestor of this one (Actions runs API); without one, the push's
# own `before` commit.
# Usage: suspects.sh <the push's before sha>
#   env: GITHUB_SHA (the commit tested), GITHUB_REPOSITORY, GITHUB_RUN_ID, GITHUB_API_URL,
#   GH_TOKEN (the job's token, actions: read)
# It never fails: the job has already failed, and a missing or short list only means Maestro
# reverts the newest commit.
set -uo pipefail
before=${1:-}
head=${GITHUB_SHA:?GITHUB_SHA is not set}
here=$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)

# The heads of earlier full-testing runs that were not cancelled, newest first.
earlier() {
  local runs
  runs=$(mktemp)
  # curl, not gh: the CI servers need no GitHub CLI.
  local url=${GITHUB_API_URL:-https://api.github.com}/repos/$GITHUB_REPOSITORY/actions/workflows
  curl -fsS --retry 2 -H "Authorization: Bearer ${GH_TOKEN:-}" -H "Accept: application/vnd.github+json" \
    "$url/full-testing.yml/runs?branch=main&status=completed&per_page=100" -o "$runs" 2>/dev/null \
    && python3 "$here/suspects_runs.py" "$runs" "${GITHUB_RUN_ID:-0}"
  rm -f "$runs"
}

base=""
while read -r sha; do
  [ -n "$sha" ] && [ "$sha" != "$head" ] || continue
  if git merge-base --is-ancestor "$sha" "$head" 2>/dev/null; then base=$sha; break; fi
done < <(earlier)
[ -n "$base" ] || base=$before

shas=""
if [ -n "${base//0/}" ]; then
  shas=$(git rev-list --reverse "$base..$head" 2>/dev/null | paste -sd' ' -) || shas=""
fi
[ -n "$shas" ] || shas=$head
echo "::error::suspects: $shas"
