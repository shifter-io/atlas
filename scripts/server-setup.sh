#!/usr/bin/env bash
# Installs or updates one Atlas environment on the Canada server, as the normal user and
# without root (the operator's runbook, kept outside the repository): the pinned tools in ~/atlas/bin, the code
# of one main commit, the API's blue/green user services and the shared Caddy site.
# A second run with the same commit changes nothing; --dry-run prints every action instead.
#
#   bash scripts/server-setup.sh <production|staging> [--ref <commit>] [--api-only | --migrate-only] [--release vN] [--dry-run]
#
# Before uv sync touches the venv, a full run compares the commit's SCHEMA_VERSION with the
# database's, read-only (SETUP-MIGRATE-1): an older database stops it, printing the migrate-first
# order; a newer one stops it, naming the down step. This script never migrates by itself.
#
# --migrate-only (it needs --ref) migrates the database to the commit's schema with the commit's own
# code in a temporary venv, and refuses unless the orchestrator is stopped and no calculation runs;
# the live venv, the checkout, the units, the API and the droplet wheel stay exactly as they are.
#
# --api-only (API-ONLY-DEPLOY-1; it needs --ref) builds and blue/green-deploys only the API at the
# commit, from its own checkout (api-src), when nothing between the orchestrator's commit and it
# changes what the API reads or how it is served (API_ONLY_BLOCKED); the orchestrator's checkout,
# venv, droplet wheel and units stay exactly as they are. Otherwise it refuses: deploy fully.
#
# --release vN (RELEASE-V24-1; it needs --ref) takes the commit from the branch release/vN in place
# of main: it fetches that branch, refuses a commit not on it and one whose SCHEMA_VERSION is not N.
# A release never migrates the storage layer (RELEASE-MIGRATE-1): both modes compare both layers'
# (version, checksum) with the commit's, read from git, and stop on any storage difference. A
# calculated layer behind by known steps is migrated by --migrate-only, as above; a full run stops
# on any calculated difference. The down steps are main's, named at main's fetched commit.
#
# The code comes from a git repository on the server (ATLAS_REPO_URL, default
# ~/atlas/repo.git), which the caller fills first with `git push`.
set -euo pipefail

UV_VERSION=0.13.8
UV_SHA256=5acfd9177cfecf0bf87578f059728215ccc884388988f55f7a65041b57387d91
PYTHON_VERSION=3.12.14
GO_VERSION=1.27.5
GO_SHA256=174b28eaedab04ef98bf14ee72d24122d14f66fcde618c76028b61d9f88fff91
CADDY_VERSION=2.11.9
CADDY_SHA256=5b8cb7faf8726a2028ad96a66e54e6e81e8f361bc6175e5d22bbd997cc5177fb
PSQL_MIN_MAJOR=17

usage() { echo "usage: server-setup.sh <production|staging> [--ref <commit>] [--api-only | --migrate-only] [--release vN] [--dry-run]" >&2; exit 2; }
die() { echo "server-setup: $*" >&2; exit 1; }
say() { echo "server-setup: $*"; }
plan() { printf '+ %s\n' "$*"; }

ENV=${1:-}
[ $# -gt 0 ] && shift
REF=""
DRY=false
API_ONLY=false
MIGRATE_ONLY=false
RELEASE=""
while [ $# -gt 0 ]; do
	case $1 in
	--ref) REF=${2:-}; [[ $REF =~ ^[0-9a-f]{7,40}$ ]] || usage; shift 2 ;;
	--api-only) API_ONLY=true; shift ;;
	--migrate-only) MIGRATE_ONLY=true; shift ;;
	--release) RELEASE=${2:-}; [[ $RELEASE =~ ^v[0-9]+$ ]] || usage; shift 2 ;;
	--dry-run) DRY=true; shift ;;
	*) usage ;;
	esac
done
if { $API_ONLY || $MIGRATE_ONLY; } && [ -z "$REF" ]; then usage; fi # both always name their commit
if $API_ONLY && $MIGRATE_ONLY; then usage; fi
if [ -n "$RELEASE" ] && [ -z "$REF" ]; then usage; fi # a release names its exact commit
case $ENV in
production) NAME=atlas; BLUE_PORT=8090; GREEN_PORT=8091; SITE_PORT=8445; HTTP_PORT=8080 ;;
staging) NAME=atlas-staging; BLUE_PORT=9090; GREEN_PORT=9091; SITE_PORT=9445; HTTP_PORT=9080 ;;
esac
case $ENV in # the colours' admin listeners (the full /healthz), loopback only
production) BLUE_ADMIN=8190; GREEN_ADMIN=8191 ;;
staging) BLUE_ADMIN=9190; GREEN_ADMIN=9191 ;;
*) usage ;;
esac
[ "$(id -u)" -ne 0 ] || die "refusing to run as root: run it as the normal user"

ROOT=${ATLAS_ROOT:-$HOME/atlas}
CONF=${ATLAS_CONFIG:-$HOME/.config/atlas}
UNITS=${ATLAS_UNIT_DIR:-$HOME/.config/systemd/user}
REPO=${ATLAS_REPO_URL:-$ROOT/repo.git}
HEALTH_TIMEOUT=${ATLAS_HEALTH_TIMEOUT:-900}
# Caddy needs 5 passing health checks 2 s apart (site.caddy) before the new colour takes traffic.
HANDOVER_SECONDS=${ATLAS_HANDOVER_SECONDS:-15}
# --migrate-only's db-migrate: its own lock_timeout, and the tries when only a lock wait stopped it.
MIGRATE_LOCK_TIMEOUT=${ATLAS_MIGRATE_LOCK_TIMEOUT:-3s}
MIGRATE_TRIES=3
MIGRATE_RETRY_SECONDS=${ATLAS_MIGRATE_RETRY_SECONDS:-30}
SELF_CHECK_ROUNDS=20 # each asks the version and the biggest answer; 1.5 s apart: 30 s
BIN=$ROOT/bin
CADDY=$ROOT/caddy
SRC=$ROOT/$ENV/src
CHECKOUT=$SRC # src's git checkout: --migrate-only points SRC at its temporary tree
API_SRC=$ROOT/$ENV/api-src # --api-only's checkout: a worktree of $SRC's repository
TREE=$SRC                  # the checkout build() compiles and the templates come from
API=$ROOT/$ENV/api
PRIV=$CONF/$ENV
SELF_DIR=$(cd "$(dirname "${BASH_SOURCE[0]:-.}")" && pwd)
export PATH=$BIN:$PATH UV_CACHE_DIR=$ROOT/cache/uv UV_PYTHON_INSTALL_DIR=$ROOT/python
export UV_PROJECT_ENVIRONMENT=$ROOT/$ENV/venv UV_PYTHON_PREFERENCE=only-managed
# The line a commit must be on (LINE, the remote-tracking branch; LINE_NAME, the branch): main, or
# with --release vN the branch release/vN.
LINE=origin/main LINE_NAME=main
[ -z "$RELEASE" ] || LINE=origin/release/$RELEASE LINE_NAME=release/$RELEASE
COMMIT=""
ORCH="" # --api-only: the orchestrator's commit ($SRC's HEAD), which stays installed
WHEEL="" # the commit's checked wheel (`wheel`), shipped to the droplets by worker_wheel
CADDY_RELOAD=false
PUBLIC="" # the public URL, from $PRIV/public-url (secrets)

# run prints the action under --dry-run and runs it otherwise. Never pass a secret to it.
run() {
	if $DRY; then printf '+ %s\n' "$*"; else "$@"; fi
}

# put writes stdin to $1 with mode $2 when its content or mode differs; returns 1 when unchanged.
put() {
	local dest=$1 mode=$2 tmp
	tmp=$(mktemp)
	cat >"$tmp"
	if [ -f "$dest" ] && cmp -s "$tmp" "$dest" && [ "$(stat -c %a "$dest")" = "$mode" ]; then
		rm -f "$tmp"
		return 1
	fi
	if $DRY; then
		printf '+ write %s (mode %s)\n' "$dest" "$mode"
		rm -f "$tmp"
	else
		mkdir -p "$(dirname "$dest")"
		chmod "$mode" "$tmp"
		mv "$tmp" "$dest"
	fi
}

# render prints a template from scripts/server-setup/ with this environment's values. It runs
# in the shell, so no value (the origin key included) ever reaches a command line.
render() {
	local t
	t=$(<"$TPL/$1")
	t=${t//@ENV@/$ENV}; t=${t//@NAME@/$NAME}; t=${t//@API@/$API}; t=${t//@PRIV@/$PRIV}
	t=${t//@BIN@/$BIN}; t=${t//@CADDY@/$CADDY}; t=${t//@SITE_PORT@/$SITE_PORT}; t=${t//@HTTP_PORT@/$HTTP_PORT}
	t=${t//@BLUE_PORT@/$BLUE_PORT}; t=${t//@GREEN_PORT@/$GREEN_PORT}; t=${t//@KEY@/${2:-}}
	printf '%s\n' "$t"
}

ensure_dir() { # <mode> <dir>...
	local mode=$1 d
	shift
	for d in "$@"; do
		[ -d "$d" ] || run install -d -m "$mode" "$d"
	done
}

# private_file stops unless $1 is mode 600 in a mode-700 folder; it names the file, never its content.
private_file() {
	local f=$1
	if $DRY && [ ! -f "$f" ]; then plan "MISSING private file $f: a real run stops here"; return 0; fi
	[ -f "$f" ] || die "missing private file $f"
	[ "$(stat -c %a "$f")" = 600 ] || die "private file $f must be mode 600"
	[ "$(stat -c %a "$(dirname "$f")")" = 700 ] || die "folder $(dirname "$f") must be mode 700"
}

fetch() { # <url> <sha256> <dest>
	curl -fsSL --retry 3 -o "$3" "$1"
	echo "$2  $3" | sha256sum -c --quiet - || die "SHA-256 mismatch for $1"
}

tool_uv() {
	[ "$("$BIN/uv" --version 2>/dev/null | cut -d' ' -f2)" = "$UV_VERSION" ] && return 0
	if $DRY; then plan "install uv $UV_VERSION into $BIN (SHA-256 checked)"; return 0; fi
	fetch "https://github.com/astral-sh/uv/releases/download/$UV_VERSION/uv-x86_64-unknown-linux-gnu.tar.gz" "$UV_SHA256" "$WORK/uv.tgz"
	tar -xzf "$WORK/uv.tgz" -C "$BIN" --strip-components 1
}

tool_python() {
	if $DRY; then
		[ -d "$ROOT/python" ] || plan "install Python $PYTHON_VERSION into $ROOT/python (uv checks it)"
	elif ! uv python find --no-python-downloads "$PYTHON_VERSION" >/dev/null 2>&1; then
		uv python install -q --no-bin "$PYTHON_VERSION"
	fi
}

tool_go() {
	local goroot=$ROOT/go-$GO_VERSION
	if [ ! -x "$goroot/bin/go" ]; then
		if $DRY; then plan "install Go $GO_VERSION into $goroot (SHA-256 checked)"; else
			fetch "https://go.dev/dl/go$GO_VERSION.linux-amd64.tar.gz" "$GO_SHA256" "$WORK/go.tgz"
			mkdir -p "$WORK/go" && tar -xzf "$WORK/go.tgz" -C "$WORK/go" && mv "$WORK/go/go" "$goroot"
		fi
	fi
	[ "$(readlink "$BIN/go" 2>/dev/null)" = "$goroot/bin/go" ] || run ln -sfn "$goroot/bin/go" "$BIN/go"
}

tool_caddy() {
	case $("$BIN/caddy" version 2>/dev/null) in "v$CADDY_VERSION "*) return 0 ;; esac
	if $DRY; then plan "install Caddy $CADDY_VERSION into $BIN (SHA-256 checked)"; return 0; fi
	fetch "https://github.com/caddyserver/caddy/releases/download/v$CADDY_VERSION/caddy_${CADDY_VERSION}_linux_amd64.tar.gz" "$CADDY_SHA256" "$WORK/caddy.tgz"
	tar -xzf "$WORK/caddy.tgz" -C "$BIN" caddy
}

# tool_psql unpacks the release's newest PostgreSQL client (never installs it): apt checks each
# package against the release's signed index, and the SHA-256 is compared with the index again.
tool_psql() {
	local major pkg deb p v dir lib
	major=$("$BIN/psql" --version 2>/dev/null | awk '{print $3}' | cut -d. -f1) || true
	[ "${major:-0}" -ge "$PSQL_MIN_MAJOR" ] 2>/dev/null && return 0
	if $DRY; then plan "unpack psql (postgresql-client >= $PSQL_MIN_MAJOR, apt-get download + dpkg -x) into $ROOT"; return 0; fi
	pkg=$(apt-cache depends postgresql-client | awk '/Depends: postgresql-client-[0-9]/ {print $2; exit}')
	major=${pkg##*-}
	[ "${major:-0}" -ge "$PSQL_MIN_MAJOR" ] 2>/dev/null || die "the release offers no postgresql-client >= $PSQL_MIN_MAJOR"
	(cd "$WORK" && apt-get download -q "$pkg" libpq5 >/dev/null)
	dir=$ROOT/postgresql-$major
	for deb in "$WORK"/*.deb; do
		p=$(dpkg-deb -f "$deb" Package) v=$(dpkg-deb -f "$deb" Version)
		[ "$(sha256sum <"$deb" | cut -d' ' -f1)" = "$(apt-cache show "$p=$v" | awk '/^SHA256:/ {print $2; exit}')" ] || die "SHA-256 mismatch for $p"
		dpkg -x "$deb" "$dir"
	done
	lib=$(dirname "$(find "$dir/usr/lib" -name 'libpq.so.5' | head -1)")
	printf '#!/bin/sh\nLD_LIBRARY_PATH=%s exec %s "$@"\n' "$lib" "$dir/usr/lib/postgresql/$major/bin/psql" | put "$BIN/psql" 755 || true
}

# fetch_line fetches main into $SRC's repository when --ref is missing or names a commit it lacks
# (only refs/remotes/origin/main moves); with --release it always fetches release/<name>, whose
# remote-tracking branch may be stale or missing even when the commit is known, and main, where the
# down steps are (calculated_down); neither moves a checkout, and a failed fetch stops the run.
fetch_line() {
	if [ -n "$RELEASE" ]; then
		run git -C "$SRC" fetch -q --no-write-fetch-head origin "+refs/heads/$LINE_NAME:refs/remotes/$LINE" '+refs/heads/main:refs/remotes/origin/main' ||
			die "--release $RELEASE: could not fetch $LINE_NAME and main (above); nothing was changed"
	elif [ -z "$REF" ] || ! git -C "$SRC" cat-file -e "$REF^{commit}" 2>/dev/null; then
		run git -C "$SRC" fetch -q --no-write-fetch-head origin '+refs/heads/main:refs/remotes/origin/main'
	fi
}

# on_line stops unless the commit $1 is on the line (main, or release/<name>); with --release its
# SCHEMA_VERSION must also be <name>'s number.
on_line() {
	local have
	git -C "$SRC" merge-base --is-ancestor "$1" "$LINE" || die "commit $1 is not on $LINE_NAME"
	[ -n "$RELEASE" ] || return 0
	have=$(target_schema "$1") || exit 1
	[ "$have" = "${RELEASE#v}" ] || die "--release $RELEASE: $1 has schema v$have, not v${RELEASE#v}; nothing was changed"
}

# code checks out the commit (default: the repository's latest main) into src and syncs the venv,
# once the database's schema version is the commit's (schema_gate).
code() {
	if [ ! -d "$SRC/.git" ]; then
		$DRY || git ls-remote -q "$REPO" refs/heads/main | grep -q . || die "no main in $REPO: push it there first (the Canada server runbook)"
		run git clone -q "$REPO" "$SRC"
		if $DRY; then COMMIT=${REF:-main}; wheel; return 0; fi
	fi
	fetch_line
	COMMIT=$(git -C "$SRC" rev-parse --verify "${REF:-origin/main}^{commit}") || die "unknown commit ${REF:-main}"
	on_line "$COMMIT"
	schema_gate # before the checkout moves and uv sync touches the venv
	[ "$(git -C "$SRC" rev-parse HEAD 2>/dev/null)" = "$COMMIT" ] || run git -C "$SRC" checkout -q --detach "$COMMIT"
	$DRY || [ -z "$(GIT_OPTIONAL_LOCKS=0 git -C "$SRC" status --porcelain)" ] || die "$SRC has local changes"
	wheel
	# uv rebuilds the project only when pyproject.toml changes: reinstall it on every run (#1090).
	(cd "$SRC" && run uv sync -q --locked --no-dev --no-editable --reinstall-package atlas --python "$PYTHON_VERSION")
	installed
}

# checker prints the helper $1 (default installed-check.py) to run: the one shipped with this
# script comes first.
checker() {
	local name=${1:-installed-check.py} check
	check=$SELF_DIR/server-setup/$name
	[ -f "$check" ] || check=$SRC/scripts/server-setup/$name
	[ -f "$check" ] || die "no $name beside this script or in $SRC"
	echo "$check"
}

# build_wheel builds the commit's wheel into $1 the way the droplets' wheel is built (the same
# SOURCE_DATE_EPOCH, so the same bytes) and prints its path.
build_wheel() {
	local whl
	# `|| die`: $(build_wheel ...) runs without set -e, so a failed build must stop here itself.
	(cd "$SRC" && SOURCE_DATE_EPOCH=$(git log -1 --format=%ct) uv build -q --wheel --python "$PYTHON_VERSION" --out-dir "$1") >&2 ||
		die "uv build failed for $COMMIT"
	whl=$(find "$1" -name 'atlas-*-py3-none-any.whl')
	[ -n "$whl" ] && [ "$(printf '%s\n' "$whl" | wc -l)" -eq 1 ] || die "uv build made no single atlas wheel"
	echo "$whl"
}

# wheel builds the commit's wheel (WHEEL; worker_wheel ships this same file to the droplets) and,
# before uv sync touches the venv, stops unless its atlas/ holds what `installed` checks after
# the sync (DEPLOY-CHECK-2): a refused deploy leaves the venv on the old commit, never mixed.
wheel() {
	local out py check
	if $DRY; then plan "build $COMMIT's wheel and check its atlas/ matches $SRC/src/atlas and its force-includes, before uv sync"; return 0; fi
	check=$(checker)
	out=$WORK/wheel # inside $WORK: the EXIT trap removes it
	rm -rf "$out" && mkdir -p "$out/dist"
	WHEEL=$(build_wheel "$out/dist")
	py=$(uv python find --no-python-downloads "$PYTHON_VERSION") || die "no Python $PYTHON_VERSION to check the wheel with"
	"$py" -I -m zipfile -e "$WHEEL" "$out/unpacked" || die "could not unpack $WHEEL"
	"$py" -I "$check" "$SRC" "$out/unpacked/atlas" ||
		die "the built atlas wheel of $COMMIT is not its src/atlas; nothing was installed"
}

# installed stops unless the venv's atlas package holds what the commit's wheel ships, file for
# file: its src/atlas plus every force-include of pyproject.toml inside the package (configs/,
# scripts/db/overlap-combos.sql; DEPLOY-CHECK-1, server-setup/installed-check.py, which names
# each differing, missing or extra file). The checker shipped with this script comes first.
installed() {
	local pkg check
	if $DRY; then plan "check the venv's atlas package matches $SRC/src/atlas and its force-includes"; return 0; fi
	check=$(checker)
	pkg=$("$UV_PROJECT_ENVIRONMENT/bin/python" -I -c 'import atlas, os; print(os.path.dirname(atlas.__file__))') ||
		die "no atlas package in $UV_PROJECT_ENVIRONMENT"
	"$UV_PROJECT_ENVIRONMENT/bin/python" -I "$check" "$SRC" "$pkg" ||
		die "the installed atlas in $pkg is not $COMMIT's src/atlas; nothing was switched"
}

# API_ONLY_BLOCKED: the paths --api-only refuses between the orchestrator's commit and the target,
# as bash patterns (`*` crosses folders): what changes what the API reads (the schema and its
# migrations, the calculator, every writer of a table of dbserver/api_tables.txt, the configs and
# SQL the package ships, the target catalog's source) or how it is served (this script and its
# templates). Everything else may differ: the API's own site-schema migrations too, which siteapi
# applies itself and which no orchestrator process writes (only the full deploy's catalog seed).
# tests/test_server_setup_api_only.py fails when a writer of those tables is not covered.
API_ONLY_BLOCKED=(
	'src/atlas/schema.sql' 'src/atlas/migrate_*' 'src/atlas/dbserver/api_tables.txt' 'scripts/migrate_*'
	'src/atlas/calculated/*' 'src/atlas/storage.py' 'src/atlas/storage_*' 'src/atlas/archive/*'
	'src/atlas/regions.py' 'configs/*' 'scripts/db/*'
	'src/atlas/names.py' 'src/atlas/detect.py' 'src/atlas/detect_replay.py' 'src/atlas/daily/pulses.py'
	'src/atlas/orchestrator/admin/writers.py' 'src/atlas/orchestrator/batch*.py' 'src/atlas/orchestrator/browser*.py'
	'src/atlas/orchestrator/events.py' 'src/atlas/orchestrator/jobs.py' 'src/atlas/orchestrator/nodes.py'
	'src/atlas/orchestrator/pulse_slots.py' 'src/atlas/orchestrator/pulse_stale.py' 'src/atlas/orchestrator/staging.py'
	'scripts/server-setup.sh' 'scripts/server-setup/*'
)

# blocked prints each path of stdin (NUL-separated: git never quotes them) that API_ONLY_BLOCKED holds.
blocked() {
	local path pat
	while IFS= read -r -d '' path; do
		for pat in "${API_ONLY_BLOCKED[@]}"; do
			# shellcheck disable=SC2053 # the pattern is a glob on purpose
			if [[ $path == $pat ]]; then echo "$path" && break; fi
		done
	done
}

# skew_gate stops unless the target ($1) descends from the orchestrator's commit ($ORCH) and
# nothing between them is blocked: the API at the target must read what the orchestrator writes.
skew_gate() {
	local hits
	git -C "$SRC" merge-base --is-ancestor "$ORCH" "$1" ||
		die "--api-only: $1 does not descend from the orchestrator's $ORCH; deploy fully instead"
	hits=$(git -C "$SRC" diff -z --name-only --no-renames "$ORCH" "$1" | blocked) ||
		die "--api-only: could not compare $ORCH with $1"
	[ -z "$hits" ] || die "--api-only: $ORCH..$1 changes what the API reads or how it is served; deploy fully instead:
$hits"
}

# api_code (--api-only) resolves the target like code() without moving $SRC, the orchestrator's
# checkout: the gate, then proof that the venv still holds $SRC's commit, then the target in its
# own worktree ($API_SRC) for build() and the templates. Nothing is switched when any step stops.
api_code() {
	local target
	[ -d "$SRC/.git" ] || die "--api-only: no orchestrator checkout in $SRC; deploy fully first"
	ORCH=$(git -C "$SRC" rev-parse --verify "HEAD^{commit}") || die "--api-only: $SRC has no commit"
	[ -z "$(GIT_OPTIONAL_LOCKS=0 git -C "$SRC" status --porcelain)" ] || die "$SRC has local changes"
	resolve_ref
	target=$TARGET
	skew_gate "$target"
	COMMIT=$ORCH # the read-only installed check (no wheel, no uv) proves the venv holds $SRC's commit
	installed
	COMMIT=$target
	api_tree
	say "--api-only: the API goes to $COMMIT; the orchestrator stays on $ORCH"
}

# resolve_ref sets TARGET to the commit --ref names, on the line (fetch_line, on_line): $SRC's HEAD
# and files stay.
resolve_ref() {
	fetch_line
	TARGET=$(git -C "$SRC" rev-parse --verify "$REF^{commit}") || die "unknown commit $REF"
	on_line "$TARGET"
}

# api_tree puts $COMMIT in $API_SRC, a worktree of $SRC's repository (siteapi's build stamp needs a
# checkout), made once and then only moved; $SRC's HEAD and files never change.
api_tree() {
	local head
	if [ ! -e "$API_SRC" ]; then
		run git -C "$SRC" worktree prune
		run git -C "$SRC" worktree add -q --detach "$API_SRC" "$COMMIT"
	else
		if [ ! -e "$API_SRC/.git" ] || ! head=$(git -C "$API_SRC" rev-parse --verify -q HEAD); then
			die "$API_SRC is not a checkout git knows: remove it and run again"
		fi
		[ "$head" = "$COMMIT" ] || run git -C "$API_SRC" checkout -q --detach "$COMMIT"
	fi
	TREE=$API_SRC
	$DRY || [ -z "$(GIT_OPTIONAL_LOCKS=0 git -C "$API_SRC" status --porcelain)" ] || die "$API_SRC has local changes"
}

# target_schema prints the SCHEMA_VERSION of the commit's ($1, default $COMMIT) src/atlas/storage.py,
# read from git (no code of the commit runs); declared reads it from any file ($2, default storage.py).
target_schema() {
	local commit=${1:-$COMMIT} file=${2:-src/atlas/storage.py} v
	v=$(git -C "$CHECKOUT" show "$commit:$file" 2>/dev/null | sed -n 's/^SCHEMA_VERSION = \([0-9][0-9]*\)$/\1/p')
	[ -n "$v" ] || die "no SCHEMA_VERSION in $commit's $file; nothing was changed"
	echo "$v"
}

# db_version prints the highest schema version the database records, read-only with the venv's
# Python ($UV_PROJECT_ENVIRONMENT) and db-schema.py ($1); it stops, with nothing changed, when that
# fails.
db_version() {
	local rows v
	rows=$("$UV_PROJECT_ENVIRONMENT/bin/python" -I "$1" "$PRIV/database.toml") ||
		die "could not read the database's schema version with $PRIV/database.toml (above); nothing was changed"
	v=$(printf '%s\n' "$rows" | awk 'NF {v = $1} END {print v}')
	[[ $v =~ ^[0-9]+$ ]] || die "the database records no schema version; nothing was changed"
	echo "$v"
}

# down_steps prints the down steps on main from the database's version ($1) to the code's ($2),
# newest first: scripts/db/down-v<from>-to-v<to>.sql.
down_steps() {
	local f list=""
	while IFS= read -r f; do
		[[ $f =~ ^scripts/db/down-v([0-9]+)-to-v[0-9]+\.sql$ ]] || continue
		if [ "${BASH_REMATCH[1]}" -le "$1" ] && [ "${BASH_REMATCH[1]}" -gt "$2" ]; then list="$f $list"; fi
	done < <(git -C "$CHECKOUT" ls-tree --name-only origin/main scripts/db/ 2>/dev/null)
	echo "${list:-none on main: write one first }"
}

# ahead is the stop for a database newer than the code ($1 the database's version, $2 the code's).
ahead() {
	echo "the database is ahead of this code (schema v$1, $COMMIT has v$2); a rollback needs the down step first: $(down_steps "$1" "$2")(docs/release-checklist.md); nothing was changed"
}

# migrate_first is the stop for a database older than the code: the order for this environment.
migrate_first() {
	cat <<EOF
the database is at schema v$1 and $COMMIT needs v$2: migrate it first; nothing was changed.
A release with a migration goes to staging first, the whole sequence, then to production:
  1. stop the orchestrator: systemctl --user stop $NAME-orchestrator.service
  2. check that no calculation runs: systemctl --user is-active $NAME-calculate.scope (inactive)
  3. bash scripts/server-setup.sh $ENV --ref $COMMIT --migrate-only
  4. bash scripts/server-setup.sh $ENV --ref $COMMIT
  5. start the orchestrator: systemctl --user start $NAME-orchestrator.service, and check it runs
(docs/release-checklist.md, "A release with a schema migration")
EOF
}

# differs is the stop for a storage version difference under --release ($1 the database's, $2 the code's).
differs() { echo "--release $RELEASE: database $1 against $2 ($COMMIT); a release never migrates the storage layer; nothing was changed"; }

# schema_stop stops with $1; under --dry-run it prints it as the plan's stop instead.
schema_stop() {
	if $DRY; then plan "STOP: $1"; plan "a real run stops here"; else die "$1"; fi
}

# schema_gate (SETUP-MIGRATE-1) compares $COMMIT's SCHEMA_VERSION with the database's, read-only
# with the live venv, before uv sync touches it: the new code refuses an older database at the
# catalog seed, so the migration comes first (--migrate-only), and a newer one needs its down step.
# With --release it compares both layers (release_gate).
schema_gate() {
	local want have reader
	if [ -n "$RELEASE" ]; then release_gate; return 0; fi
	if [ ! -x "$UV_PROJECT_ENVIRONMENT/bin/python" ]; then
		say "NOTICE: no installed venv to read the database's schema version with; not compared"
		return 0
	fi
	private_file "$PRIV/database.toml"
	[ -f "$PRIV/database.toml" ] || return 0 # --dry-run: the plan names it MISSING
	want=$(target_schema) || exit 1
	reader=$(checker db-schema.py) || exit 1
	have=$(db_version "$reader") || exit 1
	if [ "$have" -lt "$want" ]; then schema_stop "$(migrate_first "$have" "$want")"; return 0; fi
	if [ "$have" -gt "$want" ]; then schema_stop "$(ahead "$have" "$want")"; return 0; fi
	say "the database's schema v$have is $COMMIT's"
}

# quiet stops unless the orchestrator and the calculation's scope are inactive (or failed): the
# migration takes ACCESS EXCLUSIVE locks. A person stops the orchestrator; this only refuses.
quiet() {
	local unit state
	for unit in "$NAME-orchestrator.service" "$NAME-calculate.scope"; do
		state=$(systemctl --user is-active "$unit" 2>/dev/null) || true
		case $state in
		inactive | failed) ;;
		*) die "--migrate-only: $unit is ${state:-not known}: stop the orchestrator and let the calculation end first; nothing was migrated" ;;
		esac
	done
}

# migrate_db runs the temporary venv's db-migrate with its own lock_timeout unless the database
# is ahead (on the current schema it only brings a stale calculated layer up, else changes
# nothing), retried only while a lock wait stopped it (one transaction: a stop changes nothing),
# then checks that the database records exactly the code's (version, checksum).
migrate_db() {
	local reader want have now calc calc_now recorded try out
	reader=$(checker db-schema.py) || exit 1
	want=$("$UV_PROJECT_ENVIRONMENT/bin/python" -I "$reader" --expected) || die "could not read $COMMIT's own schema version"
	have=$(db_version "$reader") || exit 1
	[ "$have" -le "${want%% *}" ] || die "$(ahead "$have" "${want%% *}")"
	calc=$(calculated_rows) || exit 1
	for ((try = 1; ; try++)); do
		quiet
		if out=$(PGOPTIONS="-c lock_timeout=$MIGRATE_LOCK_TIMEOUT" "$UV_PROJECT_ENVIRONMENT/bin/atlas" db-migrate --database-file "$PRIV/database.toml" 2>&1); then
			printf '%s\n' "$out"
			break
		fi
		printf '%s\n' "$out" >&2
		now=$(db_version "$reader") || exit 1
		calc_now=$(calculated_rows) || exit 1
		if [ "$now" -gt "$have" ] || [ "$calc_now" != "$calc" ]; then # committed; only its compaction (VACUUM FULL) stopped
			recorded=v$now
			[ "$now" -gt "$have" ] || recorded="calculated v${calc_now%% *}"
			say "db-migrate recorded $recorded and stopped after it (above): the rebuilt tables were not compacted"
			break
		fi
		# The CLI names only the error's type (LockNotAvailable) for a lock_timeout.
		if ! grep -qE 'LockNotAvailable|lock timeout' <<<"$out" || [ "$try" -ge "$MIGRATE_TRIES" ]; then
			die "db-migrate failed (above) on try $try of $MIGRATE_TRIES; the database stays on v$have: wait for a quiet moment, never force it"
		fi
		say "db-migrate waited too long for a lock (try $try of $MIGRATE_TRIES); again in ${MIGRATE_RETRY_SECONDS}s"
		sleep "$MIGRATE_RETRY_SECONDS"
	done
	out=$("$UV_PROJECT_ENVIRONMENT/bin/python" -I "$reader" "$PRIV/database.toml") || die "could not read the database's schema version after db-migrate"
	[ "$out" = "$want" ] || die "the database records [$out], not $COMMIT's [$want]: check it before any deploy"
}

# migrate_main (--migrate-only) migrates the database to $COMMIT's schema with $COMMIT's own code:
# its tree (git archive) and a temporary venv under $WORK, from the same lockfile and Python. It
# never touches the live venv, $SRC, the units, the API or wheels/current.json. With --release it
# goes on only when release_layers finds the storage layers equal and the calculated layer behind.
migrate_main() {
	local next
	[ -n "$RELEASE" ] || quiet
	[ -d "$SRC/.git" ] || die "--migrate-only: no checkout in $SRC; deploy fully first"
	resolve_ref
	COMMIT=$TARGET
	next="bash scripts/server-setup.sh $ENV --ref $COMMIT${RELEASE:+ --release $RELEASE}"
	private_file "$PRIV/database.toml"
	if [ -n "$RELEASE" ]; then
		release_layers
		case $LAYERS in
		equal) say "nothing to migrate (schema ${RELEASE#v}, calculated ${CALC_WANT%% *})"; return 0 ;;
		behind) if $DRY; then plan "stop unless $NAME-orchestrator.service and $NAME-calculate.scope are inactive (again before each try)"; else quiet; fi ;;
		*) return 0 ;; # --dry-run: the plan names the stop
		esac
	fi
	if $DRY; then
		plan "build $COMMIT's own venv in a temporary folder (uv sync --locked, Python $PYTHON_VERSION); $UV_PROJECT_ENVIRONMENT stays as it is"
		plan "unless the database is ahead of $COMMIT's schema: PGOPTIONS='-c lock_timeout=$MIGRATE_LOCK_TIMEOUT' <temporary venv>/bin/atlas db-migrate --database-file $PRIV/database.toml (up to $MIGRATE_TRIES tries), then check the recorded version and checksum"
		plan "remove the temporary venv; next: $next"
		return 0
	fi
	tool_uv
	tool_python
	mkdir -p "$WORK/migrate/src"
	git -C "$SRC" archive "$COMMIT" | tar -x -C "$WORK/migrate/src" || die "could not export $COMMIT"
	SRC=$WORK/migrate/src
	export UV_PROJECT_ENVIRONMENT=$WORK/migrate/venv # from here on, nothing can reach the live venv
	(cd "$SRC" && uv sync -q --locked --no-dev --no-editable --python "$PYTHON_VERSION") ||
		die "could not build $COMMIT's temporary venv; nothing was migrated"
	installed
	migrate_db
	[ -z "$RELEASE" ] || release_migrated
	rm -rf "$WORK/migrate"
	say "the database is on $COMMIT's schema; next: $next, then start the orchestrator"
}

# CALCULATED_READ prints the database's calculation_schema rows (`<version> <checksum>`, none without
# the table), read-only with a 10 s statement timeout, as db-schema.py reads schema_versions.
CALCULATED_READ='import sys
from atlas.storage_read import connect
with connect(sys.argv[1], "default_transaction_read_only=on", "statement_timeout=10000") as conn:
    if conn.execute("SELECT to_regclass(%s)", ("calculation_schema",)).fetchone()[0]:
        for version, checksum in conn.execute("SELECT version, checksum FROM calculation_schema ORDER BY version"):
            print(version, checksum)'

# calculated_rows prints the database's calculated-layer rows, read with the venv's Python.
calculated_rows() {
	"$UV_PROJECT_ENVIRONMENT/bin/python" -I -c "$CALCULATED_READ" "$PRIV/database.toml" ||
		die "could not read the database's calculated layer with $PRIV/database.toml (above)"
}

# blob_sum prints the sha256 of $COMMIT's file $1, read from git: storage._schema() and
# store_steps.schema() record it for their schema.sql (tests/test_server_setup_release.py).
blob_sum() {
	local sum
	sum=$(git -C "$CHECKOUT" cat-file blob "$COMMIT:$1" 2>/dev/null | sha256sum) || die "no $1 in $COMMIT; nothing was changed"
	echo "${sum%% *}"
}

# release_layers (--release) compares both layers' (version, checksum) rows, read-only with the live
# venv, with $COMMIT's, read from git (no code of the commit runs), and prints them. It sets LAYERS:
# equal, or behind (the storage layers equal, the calculated one at a version $COMMIT's db-migrate
# starts from). Anything else stops; under --dry-run it plans the stop and leaves LAYERS=stopped.
release_layers() {
	local reader have want rows calc stop=""
	LAYERS=stopped
	[ -x "$UV_PROJECT_ENVIRONMENT/bin/python" ] || die "--release $RELEASE: no installed venv to read the database's schema with; nothing was changed"
	[ -f "$PRIV/database.toml" ] || return 0 # --dry-run: the plan names it MISSING
	want="${RELEASE#v} $(blob_sum src/atlas/schema.sql)" || exit 1
	CALC_WANT=$(target_schema "$COMMIT" src/atlas/calculated/store_steps.py) || exit 1
	CALC_WANT="$CALC_WANT $(blob_sum src/atlas/calculated/schema.sql)" || exit 1
	reader=$(checker db-schema.py) || exit 1
	have=$(db_version "$reader") || exit 1
	rows=$("$UV_PROJECT_ENVIRONMENT/bin/python" -I "$reader" "$PRIV/database.toml") || die "could not read the database's schema rows; nothing was changed"
	calc=$(calculated_rows) || die "nothing was changed"
	say "the database: schema [${rows//$'\n'/; }], calculated [${calc//$'\n'/; }]"
	say "$COMMIT: schema [$want], calculated [$CALC_WANT]"
	if [ "$have" != "${want%% *}" ]; then
		stop=$(differs "$have" "${want%% *}")
	elif [ "$rows" != "$want" ]; then
		stop="--release $RELEASE: the database's schema layer records [${rows//$'\n'/; }], $COMMIT's is [$want]; a release never migrates the storage layer; nothing was changed"
	elif [ "$calc" = "$CALC_WANT" ]; then
		LAYERS=equal
	elif calculated_behind "$calc"; then
		LAYERS=behind
	else
		stop=$(calculated_stop "$calc")
	fi
	[ -z "$stop" ] || schema_stop "$stop"
}

# calculated_behind: whether the calculated rows ($1) are exactly one row, of an older version
# whose checksum $COMMIT's store_steps.py knows (V<n>_CHECKSUM), so that its db-migrate starts from it.
calculated_behind() {
	local steps
	[[ $1 =~ ^([0-9]+)\ ([0-9a-f]{64})$ ]] && [ "${BASH_REMATCH[1]}" -lt "${CALC_WANT%% *}" ] || return 1
	steps=$(git -C "$CHECKOUT" show "$COMMIT:src/atlas/calculated/store_steps.py") || return 1
	grep -qxF "V${BASH_REMATCH[1]}_CHECKSUM = \"${BASH_REMATCH[2]}\"" <<<"$steps"
}

# calculated_down prints the down steps from the calculated v$1 back to v$2, in the order they run:
# main's files at main's commit, never $COMMIT's (a rollback's commit is older than the step that
# leads to it). It names none unless every one of them exists there.
calculated_down() {
	local v f main at list=""
	main=$(git -C "$CHECKOUT" rev-parse --verify -q "origin/main^{commit}") || main="(not fetched)"
	at="at origin/main $main"
	if $DRY; then at="$at (as last fetched; a real run fetches main first)"; fi
	for ((v = $1; v > $2; v--)); do
		f=scripts/db/down-calc-v$v-to-v$((v - 1)).sql
		if ! git -C "$CHECKOUT" cat-file -e "$main:$f" 2>/dev/null; then
			echo "no down step exists from v$1 to v$2 $at"
			return 0
		fi
		list="$list${list:+, then }$f $at"
	done
	echo "a rollback needs the down step first: $list"
}

# calculated_stop is the stop for calculated rows ($1) that are ahead of $COMMIT's, or that it does
# not know (another checksum, several rows, no table).
calculated_stop() {
	local want=${CALC_WANT%% *} one=$'^([0-9]+) [^\n]+$'
	if [[ $1 =~ $one ]] && [ "${BASH_REMATCH[1]}" -gt "$want" ]; then
		echo "--release $RELEASE: the database's calculated layer is ahead (v${BASH_REMATCH[1]}, $COMMIT has v$want); $(calculated_down "${BASH_REMATCH[1]}" "$want") (docs/release-checklist.md); nothing was changed"
	else
		echo "--release $RELEASE: the database's calculated layer records [${1//$'\n'/; }], which $COMMIT (calculated [$CALC_WANT]) does not know; nothing was changed"
	fi
}

# release_gate is schema_gate under --release: a full run goes on only when both layers are equal.
release_gate() {
	private_file "$PRIV/database.toml"
	release_layers
	case $LAYERS in
	equal) say "the database's schema v${RELEASE#v} is $COMMIT's" ;;
	behind) schema_stop "--release $RELEASE: the database's calculated layer is behind $COMMIT's: run \`--migrate-only --release $RELEASE\` first; nothing was changed" ;;
	esac
}

# release_migrated checks, after db-migrate, that the calculated layer is exactly $COMMIT's (migrate_db
# checked the storage layer), and prints both.
release_migrated() {
	local calc
	calc=$(calculated_rows) || exit 1
	[ "$calc" = "$CALC_WANT" ] || die "the database's calculated layer records [${calc//$'\n'/; }] after db-migrate, not $COMMIT's [$CALC_WANT]: check it before any deploy"
	say "the database now: schema [${RELEASE#v} $(blob_sum src/atlas/schema.sql)], calculated [$calc]"
}

# worker_wheel ships the commit's wheel to the droplets once (IMAGE-AUTO-1): `wheel` built and
# checked it before the sync (DEPLOY-CHECK-2), with the same command and SOURCE_DATE_EPOCH. It goes to
# wheels/<sha12>/ with its requirements.txt, and wheels/current.json names it (commit, wheel,
# sha256, requirements_sha256); the daily and pulse hours ship it at launch
# (src/atlas/campaign/current_wheel.py).
worker_wheel() {
	local dir=$ROOT/$ENV/wheels out whl=${WHEEL:-} sha req
	if $DRY; then plan "copy $COMMIT's checked wheel into $dir and name it in $dir/current.json"; return 0; fi
	grep -qs "\"commit\": \"$COMMIT\"" "$dir/current.json" && return 0
	out=$(mktemp -d "$WORK/wheel-XXXXXX")
	[ -f "$whl" ] || whl=$(build_wheel "$out") # a path where code() built none: build it as before
	sha=$(sha256sum <"$whl" | cut -d' ' -f1)
	# The requirements go beside the wheel: the daily image rebuild installs them (IMAGE-DAILY-1).
	(cd "$SRC" && uv export -q --frozen --no-dev --no-emit-project --format requirements-txt) >"$out/requirements.txt"
	req=$(grep -v -e '^#' -e '^[[:space:]]*$' "$out/requirements.txt" | sha256sum | cut -d' ' -f1)  # current_wheel.requirements_fingerprint
	install -d -m 755 "$dir" "$dir/${sha:0:12}"
	install -m 644 "$whl" "$out/requirements.txt" "$dir/${sha:0:12}/"
	printf '{"commit": "%s", "wheel": "%s/%s", "sha256": "%s", "requirements_sha256": "%s"}\n' \
		"$COMMIT" "${sha:0:12}" "$(basename "$whl")" "$sha" "$req" | put "$dir/current.json" 644 || true
	say "droplets get $COMMIT's wheel ${sha:0:12}"
}

# build compiles siteapi for the commit once; the binary must name the commit, unmodified.
build() {
	local out=$API/$COMMIT want
	[ -x "$out/siteapi" ] && return 0
	want=$(awk '$1 == "go" {print $2}' "$TREE/api/go.mod" 2>/dev/null || echo "$GO_VERSION")
	[ "$want" = "$GO_VERSION" ] || die "api/go.mod names Go $want; update GO_VERSION and GO_SHA256 in this script"
	if $DRY; then plan "build $out/siteapi (-trimpath)"; return 0; fi
	(cd "$TREE/api" && GOTOOLCHAIN=local GOFLAGS=-mod=readonly CGO_ENABLED=0 GOOS=linux GOARCH=amd64 \
		GOPATH=$ROOT/cache/gopath GOCACHE=$ROOT/cache/go-build go build -trimpath -o "$out.tmp/siteapi" ./cmd/siteapi)
	go version -m "$out.tmp/siteapi" | grep -q "vcs.revision=$COMMIT" || die "siteapi does not name $COMMIT"
	go version -m "$out.tmp/siteapi" | grep -q "vcs.modified=false" || die "siteapi was built from a modified tree"
	mv "$out.tmp" "$out"
}

# secrets checks the API's database file, makes the CDN's origin key when missing and reads the
# optional public URL the deploy's self-check asks (the owner's private runbook names it).
secrets() {
	ensure_dir 700 "$CONF" "$PRIV"
	if [ ! -e "$PRIV/origin-key" ]; then
		if $DRY; then plan "create $PRIV/origin-key (32 random bytes)"; else (umask 077 && openssl rand -hex 32 >"$PRIV/origin-key"); fi
	fi
	if [ -e "$PRIV/origin-key" ] || ! $DRY; then private_file "$PRIV/origin-key"; fi
	private_file "$PRIV/database-api.toml"
	[ -f "$PRIV/public-url" ] || return 0
	PUBLIC=$(<"$PRIV/public-url")
	PUBLIC=${PUBLIC%/}
	[[ $PUBLIC =~ ^https?://[^[:space:]/]+$ ]] || die "$PRIV/public-url must hold one URL such as https://host"
}

# db_tls (SEC-DBTLS-2) installs the database servers' root certificate, which the operator copies
# to $CONF/db-root.crt (scripts/db-tls-setup.sh), into the environment's folder, and gives each
# database file for a remote host sslmode = "verify-full" with it. Without it nothing changes.
db_tls() {
	local src=$CONF/db-root.crt root=$PRIV/db-root.crt f host text
	[ -f "$src" ] || return 0
	grep -q 'PRIVATE KEY' "$src" && die "$src holds a private key: copy only the CA's certificate"
	openssl x509 -noout -in "$src" 2>/dev/null || die "$src is not a certificate"
	put "$root" 644 <"$src" || true
	for f in "$PRIV"/database*.toml; do
		[ -f "$f" ] || continue
		private_file "$f"
		grep -q '^[[:space:]]*\[postgres\]' "$f" || die "$f has no [postgres] table"
		host=$(awk -F"[\"']" '/^[ \t]*host[ \t]*=/ {print $2; exit}' "$f")
		case $host in "" | localhost | 127.* | ::1 | /*) continue ;; esac # local: no certificate to check
		# Into a variable first: a failed awk (an older commit's templates lack it) must never
		# reach put, which would empty the file.
		text=$(awk -v root="$root" -f "$TPL/db-verify-full.awk" "$f") && [ -n "$text" ] ||
			die "could not set verify-full in $f: it is unchanged"
		if printf '%s\n' "$text" | put "$f" 600; then
			say "$(basename "$f") uses verify-full: its services read it at their next start"
		fi
	done
}

# catalog seeds the targets and the site catalog's target rows (SEED-ON-DEPLOY-1) with the
# manager's login, before anything is switched: `atlas db-seed --only targets` writes only the rows
# that are missing or differ (none, so no API rebuild, when all match), and --require-catalog stops
# the run, naming the fix, when a target the methodology publishes still lacks its catalog row.
catalog() {
	private_file "$PRIV/database.toml"
	run "$UV_PROJECT_ENVIRONMENT/bin/atlas" db-seed --only targets --require-catalog --database-file "$PRIV/database.toml" ||
		die "the target catalog is incomplete (above); nothing was switched"
}

# units writes the API template, the colours' ports, Caddy's unit, the CDN edge refresh (its unit,
# timer and script; not under --api-only) and the shared Caddyfile.
units() {
	local changed=false
	render api@.service | put "$UNITS/$NAME-api@.service" 644 && changed=true
	render atlas-caddy.service | put "$UNITS/atlas-caddy.service" 644 && changed=true
	# The CDN's edge servers for Caddy (SEC-RATE-1): written here, enabled by the operator; an
	# --api-only run leaves them to the full deploy (their templates cannot differ, skew_gate).
	if ! $API_ONLY; then
		render atlas-cdn-edges.service | put "$UNITS/atlas-cdn-edges.service" 644 && changed=true
		render atlas-cdn-edges.timer | put "$UNITS/atlas-cdn-edges.timer" 644 && changed=true
		put "$BIN/atlas-cdn-edges" 755 <"$TPL/atlas-cdn-edges.py" || true
	fi
	# SITEAPI_ADMIN_LISTEN and SITEAPI_HOLD_FILE, not flags: an older siteapi ignores them.
	printf 'ATLAS_API_LISTEN=127.0.0.1:%s\nSITEAPI_ADMIN_LISTEN=127.0.0.1:%s\nSITEAPI_HOLD_FILE=%s\n' "$BLUE_PORT" "$BLUE_ADMIN" "$API/hold-blue" | put "$API/blue.env" 644 || true
	printf 'ATLAS_API_LISTEN=127.0.0.1:%s\nSITEAPI_ADMIN_LISTEN=127.0.0.1:%s\nSITEAPI_HOLD_FILE=%s\n' "$GREEN_PORT" "$GREEN_ADMIN" "$API/hold-green" | put "$API/green.env" 644 || true
	render Caddyfile | put "$CADDY/Caddyfile" 644 && CADDY_RELOAD=true
	ensure_dir 700 "$CADDY/sites" "$CADDY/logs"
	ensure_dir 755 "$API/files-blue" "$API/files-green"
	if $changed; then run systemctl --user daemon-reload; fi
}

# orchestrator_drift prints, and never fixes, the lines where this environment's orchestrator unit
# differs from the release's (UNIT-DRIFT-1). A deploy installs no orchestrator unit: only
# `campaign manager orchestrator-enable --apply` writes it, and it refuses until browser-trust has
# installed the CA bundle and revocation list the unit names. A failed comparison is only a notice.
# The comparison covers the unit file only, never its drop-ins; `-I` keeps the current folder and
# the user site off the import path.
orchestrator_drift() {
	local unit=$UNITS/$NAME-orchestrator.service lines
	local py='import sys; from atlas.campaign.host_layout import Layout as L; print(*L(sys.argv[1]).orchestrator_drift(open(sys.argv[2]).read()), sep="\n")'
	[ -f "$unit" ] || return 0
	if $DRY; then plan "compare $unit with this release's unit (a notice; a deploy never installs it)"; return 0; fi
	if ! lines=$("$UV_PROJECT_ENVIRONMENT/bin/python" -I -c "$py" "$ENV" "$unit" 2>/dev/null); then
		say "NOTICE: could not compare $unit with this release's unit"
		return 0
	fi
	[ -n "$lines" ] || return 0
	say "NOTICE: $unit differs from this release's unit; a deploy does not install it (docs/campaign.html#unit-drift):"
	printf '%s\n' "$lines"
}

port_of() { if [ "$1" = blue ]; then echo "$BLUE_PORT"; else echo "$GREEN_PORT"; fi; }
admin_of() { if [ "$1" = blue ]; then echo "$BLUE_ADMIN"; else echo "$GREEN_ADMIN"; fi; }

# healthy waits until the colour's full /healthz (its admin listener; the API port for a siteapi
# without one) is ok and names the commit ($2, default $COMMIT), and its answers are 200.
healthy() {
	local base admin deadline=$((SECONDS + HEALTH_TIMEOUT)) path want=${2:-$COMMIT}
	base=http://127.0.0.1:$(port_of "$1")
	admin=http://127.0.0.1:$(admin_of "$1")
	if $DRY; then plan "wait until $admin/healthz is ok and names $want"; return 0; fi
	until { curl -fsS -m 5 "$admin/healthz" || curl -fsS -m 5 "$base/healthz"; } 2>/dev/null |
		jq -e --arg c "$want" '.status == "ok" and .unserved == [] and .lastError == null and .binary.revision == $c' >/dev/null; do
		[ "$SECONDS" -lt "$deadline" ] || return 1
		sleep 2
	done
	for path in /v1/version '/v1/rankings?range=24h' /v1/networks/shifter '/v1/overlap?range=30d' '/v1/search?q=shi' /v1/dataset; do
		curl -fsSL -m 30 -o /dev/null "$base$path" || { echo "server-setup: $path failed" >&2; return 1; }
	done
}

# site writes this environment's Caddy site, then starts Caddy or, only when a file changed, reloads
# it. The site forwards both listeners (HTTPS and the CDN's plain HTTP) to both colours, whichever
# is healthy (site.caddy), so a colour switch changes no file and never reloads Caddy.
site() {
	local key="" changed=$CADDY_RELOAD
	# An older commit's template names one colour: refuse it before writing anything.
	grep -q @GREEN_PORT@ "$TPL/site.caddy" || die "$TPL/site.caddy forwards to one colour only (older than #1273); nothing was changed"
	if [ -e "$PRIV/origin-key" ]; then key=$(<"$PRIV/origin-key"); fi
	render site.caddy "$key" | put "$CADDY/sites/$ENV.caddy" 600 && changed=true
	if $changed && ! $DRY; then
		XDG_DATA_HOME=$CADDY/data XDG_CONFIG_HOME=$CADDY/config caddy validate --config "$CADDY/Caddyfile" --adapter caddyfile >/dev/null 2>&1 || die "caddy validate failed for $CADDY/Caddyfile"
	fi
	if $DRY; then plan "Caddy site :$SITE_PORT and plain HTTP :$HTTP_PORT forward to the healthy colour (blue 127.0.0.1:$BLUE_PORT, then green 127.0.0.1:$GREEN_PORT)"; fi
	if ! systemctl --user is-active --quiet atlas-caddy; then
		run systemctl --user enable --now atlas-caddy
	elif $changed; then
		run systemctl --user reload atlas-caddy
	fi
}

# start_held starts a colour ($2: start or restart) with its hold file, so Caddy sends it nothing
# while its checks run: siteapi's public /healthz answers 503 held while the file exists.
start_held() { # <colour> <start|restart>
	run touch "$API/hold-$1"
	run systemctl --user "$2" "$NAME-api@$1"
}

# release removes a colour's hold file after its checks, checks that its public /healthz (Caddy's
# health check) answers 200, then waits for Caddy's passing checks.
release() {
	run rm -f "$API/hold-$1"
	if ! $DRY; then curl -fsS -m 5 -o /dev/null "http://127.0.0.1:$(port_of "$1")/healthz" || return 1; fi
	run sleep "$HANDOVER_SECONDS"
}

# deploy follows the operator's deploy runbook: start the idle colour held, wait for its checks,
# release it to Caddy, stop the old colour (Caddy moves its traffic, retrying), then check the
# public answers.
deploy() {
	local old new
	old=$(cat "$API/serving" 2>/dev/null || true)
	if [ -n "$old" ] && [ "$(readlink "$API/$old")" = "$COMMIT" ]; then
		if [ -e "$API/hold-$old" ]; then run rm -f "$API/hold-$old"; fi
		systemctl --user is-active --quiet "$NAME-api@$old" || run systemctl --user start "$NAME-api@$old"
		retire "$(other "$old")"
		return 0
	fi
	new=blue
	[ "$old" = blue ] && new=green
	run ln -sfn "$COMMIT" "$API/$new"
	start_held "$new" restart
	if ! healthy "$new" || ! release "$new"; then
		run systemctl --user stop "$NAME-api@$new"
		die "$NAME-api@$new did not become healthy on $COMMIT within ${HEALTH_TIMEOUT}s; nothing was switched"
	fi
	if [ -n "$old" ]; then run systemctl --user stop "$NAME-api@$old"; fi
	echo "$new" | put "$API/serving" 644 || true
	run systemctl --user enable "$NAME-api@$new"
	self_check || rollback "$old" "$new"
	if [ -n "$old" ]; then run systemctl --user disable "$NAME-api@$old"; fi
}

# self_check asks the public URL (Caddy's local plain HTTP listener without $PRIV/public-url) for
# the version and the biggest answer 20 times over 30 s, then /healthz; it fails on any answer
# that is not 200 or a /healthz that does not name the commit.
self_check() {
	local base=${PUBLIC:-http://127.0.0.1:$HTTP_PORT} i path code bad=0 n=0 line
	if $DRY; then plan "self-check: /v1/version and /v1/home?range=7d through $base, $SELF_CHECK_ROUNDS times over 30 s, each 200, then /healthz names $COMMIT"; return 0; fi
	for ((i = 1; i <= SELF_CHECK_ROUNDS; i++)); do
		for path in /v1/version '/v1/home?range=7d'; do
			code=$(curl -sS -o /dev/null -m 10 -w '%{http_code}' "$base$path" 2>/dev/null) || true
			n=$((n + 1))
			[ "$code" = 200 ] || { bad=$((bad + 1)); echo "server-setup: self-check: $path answered ${code:-000}" >&2; }
		done
		[ "$i" -eq "$SELF_CHECK_ROUNDS" ] || sleep 1.5
	done
	n=$((n + 1)) # /healthz is never cached: through the CDN too it names the colour that answers
	curl -fsS -m 10 "$base/healthz" 2>/dev/null | jq -e --arg c "$COMMIT" '.revision == $c' >/dev/null ||
		{ bad=$((bad + 1)); echo "server-setup: self-check: /healthz does not name $COMMIT" >&2; }
	line="$(date -u +%FT%TZ) $COMMIT self-check $n requests, $bad failed"
	echo "$line" >>"$API/deploys.log"
	say "$line"
	[ "$bad" -eq 0 ]
}

# rollback puts the old colour back after a failed self-check: it starts it held on its own commit,
# waits for its checks and Caddy's, then stops the new colour (Caddy moves the traffic) and fails.
rollback() { # <old> <new>
	local was
	[ -n "$1" ] || die "the self-check failed on the first install; $NAME-api@$2 keeps serving"
	was=$(readlink "$API/$1")
	start_held "$1" start
	{ healthy "$1" "$was" && release "$1"; } || die "the self-check failed and $NAME-api@$1 did not come back on $was; $NAME-api@$2 keeps serving"
	echo "$1" | put "$API/serving" 644 || true
	run systemctl --user enable "$NAME-api@$1"
	run systemctl --user stop "$NAME-api@$2"
	run systemctl --user disable "$NAME-api@$2"
	echo "$(date -u +%FT%TZ) $COMMIT rolled back to $was" >>"$API/deploys.log"
	die "the self-check failed on $COMMIT: rolled back to $NAME-api@$1 ($was)"
}

other() { if [ "$1" = blue ]; then echo green; else echo blue; fi; }

# retire stops and disables a colour that is not serving (also one a cut-off run left running).
retire() {
	if systemctl --user is-active --quiet "$NAME-api@$1" || systemctl --user is-enabled --quiet "$NAME-api@$1"; then
		run systemctl --user stop "$NAME-api@$1"
		run systemctl --user disable "$NAME-api@$1"
	fi
}

main() {
	exec </dev/null # nothing below reads the caller's stdin (the script may come over it)
	ensure_dir 755 "$ROOT" "$BIN" "$API"
	if ! $DRY; then
		exec 9>>"$ROOT/.setup.lock"
		flock -n 9 || die "another server-setup.sh is running"
		WORK=$(mktemp -d)
		trap 'rm -rf "$WORK"' EXIT
	fi
	if $API_ONLY; then
		api_main
	elif $MIGRATE_ONLY; then
		migrate_main
	else
		full_main
	fi
}

templates() {
	TPL=$TREE/scripts/server-setup
	[ -d "$TPL" ] || TPL=$SELF_DIR/server-setup
	[ -d "$TPL" ] || die "no templates in $TPL"
}

full_main() {
	tool_uv
	tool_python
	tool_go
	tool_caddy
	tool_psql
	code
	templates
	build
	worker_wheel
	secrets
	db_tls
	catalog
	units
	site
	deploy
	# Slack alerts for production only: staging installs none and removes none (the owner, 2026-11-14).
	if [ "$ENV" = production ] && [ -f "$TPL/../server-alerts.sh" ]; then run bash "$TPL/../server-alerts.sh" install "$ENV"; fi
	orchestrator_drift
	say "$ENV serves $COMMIT"
}

# api_main (--api-only) never runs code(), the wheel, uv, worker_wheel, catalog (the orchestrator's
# Python), the alerts install or orchestrator_drift: $SRC, the venv and wheels/ stay as they are.
api_main() {
	tool_go
	tool_caddy
	api_code
	templates
	build
	secrets
	db_tls
	units
	site
	deploy
	say "$ENV serves API $COMMIT; the orchestrator stays on $ORCH"
}

main
