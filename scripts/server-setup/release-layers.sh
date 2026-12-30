# shellcheck shell=bash
# shellcheck disable=SC2034,SC2154 # LAYERS is read by, and the settings come from, server-setup.sh
# The comparison of both schema layers under --release (RELEASE-MIGRATE-1). scripts/server-setup.sh
# sources this file only with --release, and stops with nothing changed when it is missing; the
# functions use that script's settings (RELEASE, COMMIT, CHECKOUT, PRIV, DRY) and helpers.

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
