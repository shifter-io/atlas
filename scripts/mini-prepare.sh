#!/bin/bash
# Prepare a new app version on a browser mini before the node is switched to it (MINI-VENV-1).
# Written for macOS bash 3.2.
#
#   mini-prepare.sh CHECKOUT           install CHECKOUT's environment, then check its imports
#   mini-prepare.sh --check CHECKOUT   only check the imports of the environment already there
#
# On an Apple silicon mini the ready-made indexed-zstd 1.6.1 wheel does not load (symbol not
# found '_ZSTD_DCtx_reset'), so indexed-zstd is built from its locked source package against the
# static libzstd in $ZSTD_LIB (default ~/proxy-index-browser/build-zstd/lib) with Homebrew's
# zstd headers. Other hosts install the locked wheels. Then `atlas browser check-imports` imports
# what a browser try loads; exit 0 means CHECKOUT can be switched to, anything else: do not
# switch (docs/browser.html, Install). It never touches the running node or its service.
set -euo pipefail

say() { echo "mini-prepare: $*"; }
die() { echo "mini-prepare: $*" >&2; exit 1; }

check_only=0
if [ "${1:-}" = "--check" ]; then check_only=1; shift; fi
[ $# -eq 1 ] || die "usage: mini-prepare.sh [--check] CHECKOUT"
[ -f "$1/pyproject.toml" ] || die "$1 is not an Atlas checkout (no pyproject.toml)"
cd "$1"

UV=${UV:-$(command -v uv || echo "$HOME/proxy-index-browser/bin/uv")}
ZSTD_LIB=${ZSTD_LIB:-$HOME/proxy-index-browser/build-zstd/lib}
HOMEBREW_INCLUDE=${HOMEBREW_INCLUDE:-/opt/homebrew/include}

if [ $check_only -eq 0 ]; then
  if [ "$(uname -s)" = Darwin ] && [ "$(uname -m)" = arm64 ]; then
    [ -f "$ZSTD_LIB/libzstd.a" ] || die "no $ZSTD_LIB/libzstd.a: build zstd there first (ZSTD_LIB)"
    [ -f "$HOMEBREW_INCLUDE/zstd.h" ] || die "no $HOMEBREW_INCLUDE/zstd.h: brew install zstd"
    say "Apple silicon: indexed-zstd from source against $ZSTD_LIB"
    CPATH=$HOMEBREW_INCLUDE LIBRARY_PATH=$ZSTD_LIB "$UV" sync --locked --no-dev --extra browser \
      --python 3.12 --no-binary-package indexed-zstd --reinstall-package indexed-zstd
  else
    "$UV" sync --locked --no-dev --extra browser
  fi
fi

[ -x .venv/bin/atlas ] || die "no .venv/bin/atlas in $PWD: run without --check first"
if .venv/bin/atlas browser check-imports; then
  say "$PWD: every import loads; it can be switched to"
else
  die "$PWD: an import does not load (above); do not switch to it"
fi
