#!/usr/bin/env bash
# PRECHECK-1: the quick check before every push, the command of AGENTS.md's `Precheck:` line.
# Run it on a disposable server, never on a workstation:
#   maestro-run "scripts/precheck.sh"   (Maestro's disposable-server runner)
# It syncs the locked environment as tier1 does (ci.yml's "uv sync (locked)", with ci.yml's
# PYTHON_VERSION), then scripts/ci/precheck.py runs the static checks of CI that the changed
# files need, with the commands it reads from ci.yml and api.yml. Commit first: the privacy,
# attribution, identity and secret checks read the commits since origin/main.
set -euo pipefail
cd "$(dirname "$0")/.."
# A checkout synced to a test server belongs to another user there; git reads this one only.
export GIT_CONFIG_COUNT=1 GIT_CONFIG_KEY_0=safe.directory GIT_CONFIG_VALUE_0="$PWD"
python=$(sed -n 's/^  PYTHON_VERSION: *//p' .github/workflows/ci.yml)
uv sync --locked --no-editable --quiet --python "${python:?no PYTHON_VERSION in ci.yml}"
exec uv run --no-sync python scripts/ci/precheck.py "$@"
