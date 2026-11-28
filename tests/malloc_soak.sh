#!/bin/sh
# ORCH-MEM-3's soak on a disposable server (never a workstation): a throwaway PostgreSQL, then
# tests/malloc_soak.py with the arguments given; its lines also go to soak-out.txt.
set -eu
if [ "$(id -u)" = 0 ]; then  # initdb refuses root: the same job as an unprivileged user
  id soak >/dev/null 2>&1 || useradd -m soak
  home=$(getent passwd soak | cut -d: -f6)
  rm -rf "$home/work" && cp -r . "$home/work" && chown -R soak "$home/work"
  cd "$home/work"
  out="$OLDPWD/soak-out.txt"
  runuser -u soak -- env PATH="$PATH" PG_BIN="$PG_BIN" UV_PYTHON_INSTALL_DIR="${UV_PYTHON_INSTALL_DIR:-}" \
    UV_PYTHON_PREFERENCE="${UV_PYTHON_PREFERENCE:-}" HOME="$home" sh tests/malloc_soak.sh "$@" 2>&1 | tee "$out"
  exit 0
fi
export UV_PROJECT_ENVIRONMENT="$HOME/soak-venv"
uv sync --locked --no-editable --quiet 2>&1 | tail -3
port=$(uv run --no-editable python -c 'import socket; s = socket.socket(); s.bind(("127.0.0.1", 0)); print(s.getsockname()[1])')
uv run --no-editable python scripts/postgres_local.py init --bin-dir "$PG_BIN" --port "$port" --ephemeral
export PG_TEST_ADMIN_FILE="$PWD/.secrets/postgres-admin.toml"
uv run --no-editable python -c 'import platform; print("libc", platform.libc_ver())'
uv run --no-editable python tests/malloc_soak.py "$@"
