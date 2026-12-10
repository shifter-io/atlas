#!/bin/sh
# UPLOAD-PEAK-2's hour-start burst on a disposable server (never a workstation): a throwaway
# PostgreSQL, then tests/upload_burst.py with the arguments given. With `compare` first, the same
# burst twice, each on a fresh database: "before" serves origin/main's code (imports on
# asyncio's default executor, min(32, CPUs + 4) threads, backlog 128, no per-network limit),
# "after" this checkout's with UPLOAD-PEAK-2 turned on (results.ingest_per_network 2,
# ATLAS_INGEST_THREADS=48, ATLAS_LISTEN_BACKLOG=1024). With `offload` first (LOOP-IO-1), the same
# burst before (origin/main) and after with the same arguments, each served through
# tests/loop_probe_server.py (--probe). With `stages` first (IMPORT-LOCK-SCOPE-2), the same burst
# before (origin/main) and after with the same arguments, each served through
# tests/burst_stages_server.py (--stages). The lines also go to burst-out.txt.
#   sh tests/upload_burst.sh compare [--uploads 2000 --spread 120 ...]
#   sh tests/upload_burst.sh offload --uploads 1500 --spread 120 --env ATLAS_INGEST_THREADS=20 \
#     --env ATLAS_UPLOAD_CPU_WORKERS=4
#   sh tests/upload_burst.sh stages --uploads 400 --spread 120 --shared-ips 6000 --per-network 2
set -eu
if [ "$(id -u)" = 0 ]; then  # initdb refuses root: the same job as an unprivileged user
  id burst >/dev/null 2>&1 || useradd -m burst
  home=$(getent passwd burst | cut -d: -f6)
  rm -rf "$home/work" && cp -r . "$home/work" && chown -R burst "$home/work"
  cd "$home/work"
  out="$OLDPWD/burst-out.txt"
  runuser -u burst -- env PATH="$PATH" PG_BIN="$PG_BIN" UV_PYTHON_INSTALL_DIR="${UV_PYTHON_INSTALL_DIR:-}" \
    UV_PYTHON_PREFERENCE="${UV_PYTHON_PREFERENCE:-}" HOME="$home" sh tests/upload_burst.sh "$@" 2>&1 | tee "$out"
  exit 0
fi
export UV_PROJECT_ENVIRONMENT="$HOME/burst-venv"
python=$(sed -n 's/^  PYTHON_VERSION: *//p' .github/workflows/ci.yml)
uv sync --locked --no-editable --quiet --python "$python" 2>&1 | tail -3
port=$(uv run --no-editable python -c 'import socket; s = socket.socket(); s.bind(("127.0.0.1", 0)); print(s.getsockname()[1])')
uv run --no-editable python scripts/postgres_local.py init --bin-dir "$PG_BIN" --port "$port" --ephemeral >/dev/null
export PG_TEST_ADMIN_FILE="$PWD/.secrets/postgres-admin.toml"
echo "somaxconn $(cat /proc/sys/net/core/somaxconn 2>/dev/null || echo unknown), $(nproc) CPUs"
if [ "${1:-}" = compare ]; then
  shift
  before="$HOME/before"
  rm -rf "$before"
  git -c safe.directory="$PWD" worktree add --detach "$before" origin/main >/dev/null 2>&1
  uv run --no-editable python tests/upload_burst.py --label before --server-src "$before/src" "$@"
  uv run --no-editable python tests/upload_burst.py --label after --per-network 2 \
    --env ATLAS_INGEST_THREADS=48 --env ATLAS_LISTEN_BACKLOG=1024 "$@"
elif [ "${1:-}" = offload ] || [ "${1:-}" = stages ]; then  # the same burst, before and after
  mode=--probe  # LOOP-IO-1
  if [ "$1" = stages ]; then mode=--stages; fi  # IMPORT-LOCK-SCOPE-2
  shift
  before="$HOME/before"
  rm -rf "$before"
  git -c safe.directory="$PWD" worktree prune  # a second run on the same server
  git -c safe.directory="$PWD" worktree add --detach "$before" origin/main >/dev/null 2>&1
  uv run --no-editable python tests/upload_burst.py --label before "$mode" --server-src "$before/src" "$@"
  uv run --no-editable python tests/upload_burst.py --label after "$mode" "$@"
else
  uv run --no-editable python tests/upload_burst.py "$@"
fi
