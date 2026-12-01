#!/usr/bin/env bash
# CI-SPLIT-1: whether a public.yml job tests anything, as tier1 and api decide it.
# Usage: public_scope.sh python|go   (env: GITHUB_EVENT_NAME, BASE, GITHUB_ENV, GITHUB_STEP_SUMMARY;
# SHARD for the python shards). A pull request whose change cannot touch the area sets SKIP=true
# in $GITHUB_ENV, so the job's other steps skip and the job ends green; every other event, and a
# change that touches it, tests it. A failed decision fails the step: it never guesses "nothing".
set -euo pipefail
area=$1
run=true
if [ "$GITHUB_EVENT_NAME" = pull_request ]; then
  areas=$(python3 scripts/ci/affected.py areas "$BASE")
  run=$(sed -n "s/^$area=//p" <<< "$areas")
fi
case "$run" in
  true) ;;
  false) echo "SKIP=true" >> "$GITHUB_ENV" ;;
  *) echo "no test decision for this change"; exit 1 ;;
esac
# One line per job in the summary: the Python shards share it, so only shard 1 writes it.
if [ "${SHARD:-1}" = 1 ]; then
  tested=$([ "$run" = true ] && echo "tested" || echo "not touched; nothing to test")
  echo "public-$area: $tested" >> "$GITHUB_STEP_SUMMARY"
fi
echo "public-$area: run=$run"
