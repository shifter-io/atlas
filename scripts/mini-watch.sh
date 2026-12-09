#!/bin/bash
# The browser mini's own watchdog (MONITOR-1, #1094). A launchd agent runs it every 2 minutes
# (configs/launchd/atlas-mini-watch.plist.example) and it posts to Slack itself, under the mini's
# logical name, so a mini whose home address changes still reports. Written for macOS bash 3.2.
#
#   mini-watch.sh check --host browser-<n> --state <dir> --label <label> [--gap-minutes 27]
#                 [--repeat-hours 6] [--recover-minutes 30]
#   mini-watch.sh test --host browser-<n>          one test post
#   mini-watch.sh silence <minutes>                no messages for that long (0 ends it)
#
# --state is the browser node's state folder (logs/browser-node.jsonl), --label the launchd label
# of the browser node, a user agent or a system daemon (both domains are read), --gap-minutes the host's queue gap (docs/browser.html). The webhook
# URL is read from ~/.config/atlas/slack-webhook (mode 600, never in the repository); it reaches
# curl on stdin only. The watchdog's own state is ~/.local/state/atlas-mini-watch/.
# The disk check pages above DISK_MAX and clears only at DISK_CLEAR or less, so a disk that hovers
# at the limit pages once (MINI-DISK-1). Its first message says whether the node or the machine
# fills the disk (MINI-DISK-2): the node's state folder in all and its biggest entries, the swap
# in use, the rest of the volume's use and the biggest readable folders outside the node.
# Never a stream (MINI-ALERT-1): a check posts "failed" at most once per --repeat-hours, and
# "recovered" only after a posted failure that lasted --recover-minutes; at most DAY_CAP posts a
# day in all. A disk the machine fills, not the node, is one post a day for information, unless
# it is above DISK_CRIT. The disk figure is macOS's "important usage" of DATA_VOLUME, which counts
# purgeable space (a Spotlight index, local snapshots) as free; df decides when it cannot be read
# (MINI-DISK-3). Spotlight indexing that is on again, or a purgeable gap above SPOTLIGHT_GAP_GB, is
# one message a day for information, with the fix. What stays out of Slack is a line on stdout
# (the node's logs folder) and a count in the node's logs/mini-watch.json, which its heartbeat
# takes to the manager.
set -euo pipefail

WEBHOOK=$HOME/.config/atlas/slack-webhook
STATE=${ATLAS_WATCH_STATE:-$HOME/.local/state/atlas-mini-watch}
DISK_MAX=85      # percent of the data volume in important usage: pages above it
DISK_CLEAR=80    # and clears at or below it (the node's start guard: browser/spool.py)
DISK_CRIT=92     # pages whatever fills the disk (spool.py CRITICAL_PERCENT)
DATA_VOLUME=/System/Volumes/Data  # the volume of the important-usage figure and of Spotlight
SPOTLIGHT_GAP_GB=20  # important free minus df's free above this: purgeable space to look at
OWN_PERCENT=5    # below this share of the volume the node does not fill it (spool.py)
REPEAT=6         # hours between two "failed" posts of one check
RECOVER=30       # minutes a posted failure lasts before its "recovered" posts
DAY_CAP=4        # Slack posts a day (UTC) in all
LOAD_MAX=2       # the 15-minute load per CPU
PENDING_MAX=3    # bundles waiting to upload at the last hour line
GAP=27           # minutes between two runs of the host's queue; late after 2 gaps
RUN_MAX=90       # minutes with no finished run: above the longest normal run (linkedin: ~70)
# shellcheck source=scripts/server-alerts/slack.sh
. "$(cd "$(dirname "$0")" && pwd)/server-alerts/slack.sh"

die() { echo "mini-watch: $*" >&2; exit 1; }
now() { echo "${ATLAS_ALERTS_NOW:-$(date +%s)}"; }

# An ISO 8601 UTC time ("2026-11-14T15:04:05.123+00:00") as a unix time, to the second.
epoch() {
  local t=${1:0:19}
  [[ $t =~ ^[0-9]{4}-[0-9]{2}-[0-9]{2}T[0-9]{2}:[0-9]{2}:[0-9]{2}$ ]] || return 1
  date -u -d "$t" +%s 2> /dev/null || date -u -j -f '%Y-%m-%dT%H:%M:%S' "$t" +%s
}

# The newest line of a kind ("start", "run", "hour") in the node's log, its last rotated file
# included.
newest() {
  { tail -c 2000000 "$LOG.1" 2> /dev/null || true; tail -c 2000000 "$LOG" 2> /dev/null || true; } \
    | grep "\"kind\": \"$1\"" | tail -n 1 || true
}

service_ok() {
  local out
  # A user agent (gui/<uid>) or a system daemon (/Library/LaunchDaemons, as on the minis).
  out=$(launchctl print "gui/$(id -u)/$LABEL" 2>&1) || out=$(launchctl print "system/$LABEL" 2>&1) \
    || { echo "$LABEL is not loaded"; return 1; }
  grep -q 'state = running' <<< "$out" || { echo "$LABEL is loaded but not running"; return 1; }
}

# Seconds since the newest line of a kind ("start" or "run"); prints nothing when there is none.
line_age() {
  local line at
  line=$(newest "$1")
  [ -n "$line" ] || return 0
  at=$(sed -n 's/.*"at": "\([^"]*\)".*/\1/p' <<< "$line")
  at=$(epoch "$at") || { echo "the last $1 line has no readable time"; return 1; }
  echo $(( $(now) - at ))
}

# Late when no run started or finished for 2 gaps (a stalled queue), or none finished for
# RUN_MAX minutes (a run that never ends). A run of an hour alone is not late: starts go on.
queue_ok() {
  local finished started active limit
  finished=$(line_age run) || { echo "$finished"; return 1; }
  [ -n "$finished" ] || { echo "no finished run in the node's log"; return 1; }
  started=$(line_age start) || { echo "$started"; return 1; }
  active=${started:-$finished}
  (( active <= finished )) || active=$finished
  (( active <= 2 * GAP * 60 )) || {
    echo "late: no run started or finished for $(( active / 60 )) min (2 gaps: $(( 2 * GAP )) min)"
    return 1
  }
  limit=$(( RUN_MAX > 2 * GAP ? RUN_MAX : 2 * GAP ))
  (( finished <= limit * 60 )) || {
    echo "late: the last run finished $(( finished / 60 )) min ago (limit: $limit min)"
    return 1
  }
}

outbox_ok() {
  local pending
  pending=$(newest hour | sed -n 's/.*"outbox_pending": \([0-9]*\).*/\1/p')
  (( ${pending:-0} <= PENDING_MAX )) || { echo "$pending run bundles are waiting to upload"; return 1; }
}

# An awk function: KB as "4.6G", "512.0M" or "12.0K".
HUMAN='function human(k, u) { u = "K"; if (k >= 1024) { k /= 1024; u = "M" }
  if (k >= 1024) { k /= 1024; u = "G" } return sprintf("%.1f%s", k, u) }'
human() { awk -v k="$1" "$HUMAN"' BEGIN { printf "%s", human(k) }'; }

# The du lines ("<KB> <path>", biggest first) as the node's state folder in all, its 3 biggest
# entries and the 2 biggest folders outside it, on one line: "<KB>|path size, ...|path size, ..."
# ("state/" and "~/" shorten the paths; "none readable" for none).
split_sizes() {
  awk -v state="$NODE_STATE/" -v home="$HOME/" "$HUMAN"'
    { path = $0; sub(/^[0-9]+[ \t]+/, "", path); own = index(path, state) == 1
      if (own) { total += $1; path = "state/" substr(path, length(state) + 1) }
      else if (index(path, home) == 1) path = "~/" substr(path, length(home) + 1)
      if (n[own]++ < (own ? 3 : 2))
        list[own] = list[own] (list[own] ? ", " : "") path " " human($1) }
    END { printf "%d|%s|%s\n", total, (list[1] ? list[1] : "none readable"),
      (list[0] ? list[0] : "none readable") }'
}

# The swap in use (vm.swapusage: "total = 2048.00M  used = 1024.00M  free = ...") as "1.0G";
# "unknown" when it cannot be read.
swap_used() {
  local kb
  kb=$({ sysctl -n vm.swapusage 2> /dev/null || true; } | awk '{ for (i = 1; i < NF - 1; i++)
    if ($i == "used") { v = $(i + 2); u = substr(v, length(v)); v += 0
      printf "%d", v * (u == "G" ? 1048576 : u == "M" ? 1024 : 1) } }')
  if [ -n "$kb" ]; then human "$kb"; else echo unknown; fi
}

# The first message's breakdown of the volume's `used` KB, so an alert says at once whether the
# node or the machine fills the disk: the node's state folder (its own total and biggest
# entries), the swap (macOS keeps it on its own volume of the same container, so it takes the
# same free space without counting in `used`) and the rest of `used`, which is not the node's.
disk_sizes() {
  { du -sk "$NODE_STATE"/* "$HOME"/Library/Caches/* /private/var/folders 2> /dev/null \
    || true; } | sort -rn | split_sizes
}

breakdown() {
  local used=$1 node own outside
  IFS='|' read -r node own outside <<< "$2"
  echo "the node $(human "$node") ($own); swap used $(swap_used);" \
    "the rest $(human $(( used > node ? used - node : 0 ))), not the node's" \
    "(biggest readable: $outside)"
}

# The free space macOS gives important work on DATA_VOLUME (purgeable space counts as free), as
# "<capacity KB> <free KB>", read through the Objective-C bridge (no install). Nothing on a failure.
important_free() {
  # shellcheck disable=SC2016 # JavaScript, not the shell's
  osascript -l JavaScript -e 'ObjC.import("Foundation")
    function run(argv) {
      const keys = ["NSURLVolumeTotalCapacityKey",
        "NSURLVolumeAvailableCapacityForImportantUsageKey"]
      const values = $.NSURL.fileURLWithPath(argv[0])
        .resourceValuesForKeysError($(keys), null)
      return keys.map(k => Math.floor(ObjC.unwrap(values.objectForKey(k)) / 1024)).join(" ")
    }' "$DATA_VOLUME" 2> /dev/null
}

# The disk's figures for disk_ok and spotlight_ok: df's SIZE, USED, FREE (KB) and DF_PCT, the
# important-usage IMP_FREE (KB), the purgeable gap PURGE (IMP_FREE - FREE, KB) and PCT, the percent
# that decides (rounded up, as df does). A failed important read leaves IMP_FREE and PURGE empty
# and PCT at df's, with one line a day in the log.
disk_read() {
  local cap="" day re='^[1-9][0-9]* [0-9]+$'
  SIZE="" USED="" FREE="" DF_PCT="" IMP_FREE="" PURGE=""
  read -r SIZE USED FREE DF_PCT < <(df -Pk "$NODE_STATE" 2> /dev/null \
    | awk 'NR == 2 { sub("%", "", $5); print $2, $3, $4, $5 }') || true
  PCT=${DF_PCT:-100}
  read -r cap IMP_FREE < <(important_free) || true
  if [[ "$cap $IMP_FREE" =~ $re ]] && (( IMP_FREE <= cap )); then
    PCT=$(( ((cap - IMP_FREE) * 100 + cap - 1) / cap ))
    [ -z "$FREE" ] || PURGE=$(( IMP_FREE > FREE ? IMP_FREE - FREE : 0 ))
    return 0
  fi
  IMP_FREE="" day=$(utc "$(now)" +%F)
  [ "$(cat "$STATE/important.day" 2> /dev/null)" != "$day" ] || return 0
  echo "$day" > "$STATE/important.day"
  echo "$(utc "$(now)" +%FT%TZ) $TITLE: the important usage of $DATA_VOLUME is unreadable:" \
    "df decides today"
}

# Above DISK_MAX it fails; once down, it fails until the disk is at DISK_CLEAR or less. A new
# failure's level (disk.level, read by gate): critical above DISK_CRIT, info when the node holds
# less than OWN_PERCENT of the volume, else page. An info failure that turns critical reopens.
disk_ok() {
  local sizes detail="" limit=$DISK_MAX level=page figure=""
  [ -z "$IMP_FREE" ] || figure="important usage; "
  if (( PCT > DISK_CRIT )) && [ "$(cat "$STATE/disk.level" 2> /dev/null)" = info ]; then
    rm -f "$STATE/disk.down"
  fi
  [ ! -f "$STATE/disk.down" ] || limit=$DISK_CLEAR
  (( PCT > limit )) || return 0
  # Measured only for the first message: an alert already open posts nothing (health).
  if [ ! -f "$STATE/disk.down" ]; then
    sizes=$(disk_sizes)
    if (( PCT > DISK_CRIT )); then level=critical
    elif (( ${sizes%%|*} * 100 < OWN_PERCENT * ${SIZE:-0} )); then level=info; fi
    echo "$level" > "$STATE/disk.level"
    [ -z "$IMP_FREE" ] || detail="; df ${DF_PCT:-?}%, purgeable $(human "${PURGE:-0}")"
    detail+="; $(breakdown "${USED:-0}" "$sizes")"
  fi
  echo "the disk is ${PCT}% full (${figure}clears at ${DISK_CLEAR}%)${detail}"
  return 1
}

# MINI-DISK-3 (9 Dec: an 80-101 GB Spotlight index on each mini, all purgeable; a macOS update may
# turn indexing on again): indexing enabled on DATA_VOLUME, or a purgeable gap above
# SPOTLIGHT_GAP_GB, is one message a day for information (no @everyone; the daily cap holds).
spotlight_ok() {
  local day why=""
  day=$(utc "$(now)" +%F)
  [ "$(cat "$STATE/spotlight.day" 2> /dev/null)" != "$day" ] || return 0
  (( $(cat "$STATE/silence" 2> /dev/null || echo 0) <= $(now) )) || return 0
  if { mdutil -s "$DATA_VOLUME" 2> /dev/null || true; } | grep -q 'Indexing enabled'; then
    why="indexing is enabled on $DATA_VOLUME"
  fi
  if [ -n "$PURGE" ] && (( PURGE > SPOTLIGHT_GAP_GB * 1048576 )); then
    why="${why:+$why; }the purgeable gap (important free minus df's free) is"
    why+=" $(human "$PURGE"), over ${SPOTLIGHT_GAP_GB}G"
  fi
  [ -n "$why" ] || return 0
  set -- "$TITLE: Spotlight, for information: $why. The fix: sudo mdutil -i off $DATA_VOLUME," \
    "then sudo mdutil -X $DATA_VOLUME"
  set -- "$*"
  route once spotlight info "$1"
  if router_live || post "$1"; then echo "$day" > "$STATE/spotlight.day"; return 0; fi
  echo "${0##*/}: posting to Slack failed" >&2
  FAILED=1
}

load_ok() {
  local load cpus
  load=$(sysctl -n vm.loadavg | awk '{ print $4 }')  # "{ 1m 5m 15m }"
  cpus=$(sysctl -n hw.ncpu)
  awk -v l="$load" -v c="$cpus" -v m="$LOAD_MAX" 'BEGIN { exit !(l <= c * m) }' \
    || { echo "the 15-minute load is $load on $cpus CPUs"; return 1; }
}

# Today's (UTC) Slack posts and held-back events: "<day> <posts> <held>" in the watchdog's state,
# and as JSON in the node's logs folder for its heartbeat (spool.py). count <posts|held> [text].
count() {
  local day d posts=0 held=0 file
  day=$(utc "$(now)" +%F)
  read -r d posts held < "$STATE/day" 2> /dev/null || true
  [ "${d:-}" = "$day" ] || posts=0 held=0
  if [ "$1" = posts ]; then posts=$(( posts + 1 )); else held=$(( held + 1 )); fi
  echo "$day $posts $held" > "$STATE/day"
  [ "$1" = posts ] || printf '%s\n' "${2%%$'\n'*}" > "$STATE/last-held"
  [ -n "${NODE_STATE:-}" ] && [ -d "$NODE_STATE/logs" ] || return 0
  file=$NODE_STATE/logs/mini-watch.json
  { printf '{"day": "%s", "posts": %d, "held": %d, "last_held": %s}\n' "$day" "$posts" "$held" \
    "$(json_string "$(cat "$STATE/last-held" 2> /dev/null || true)")" > "$file.tmp" \
    && mv "$file.tmp" "$file"; } 2> /dev/null || echo "${0##*/}: $file not written" >&2
}

# Kept out of Slack: a line on stdout and the day's count; the event counts as handled.
held() {
  POSTED=1
  echo "$(utc "$(now)" +%FT%TZ) $TITLE: not posted ($1): $2"
  count held "$2"
}

# The daily cap over every post: the last one says so; the rest of the day goes to held.
post() {
  local d posts=0
  read -r d posts _ < "$STATE/day" 2> /dev/null || true
  [ "${d:-}" = "$(utc "$(now)" +%F)" ] || posts=0
  if (( posts >= DAY_CAP )); then held "daily limit of $DAY_CAP posts" "$1"; return 0; fi
  if (( posts + 1 == DAY_CAP )); then
    set -- "$1 (post $DAY_CAP of $DAY_CAP today: further events go to the mini's log until 00:00 UTC)"
  fi
  slack_post "$1" || return 1
  count posts
}

# MINI-ALERT-1, asked by slack.sh's alert: whether a check's message posts (module comment).
gate() {
  local service=$1 kind=$2 key=$3 detail=$4 base=$STATE/${1//\//_} since level day
  level=$(cat "$base.level" 2> /dev/null || true)  # only the disk check has one
  if [ "$kind" = recovered ]; then
    since=$(cat "$base.since" 2> /dev/null || echo 0)
    if [ "$level" != info ] && (( $(cat "$base.check-failed" 2> /dev/null || echo -1) >= since )) \
      && (( $(now) - since >= RECOVER * 60 )); then return 0; fi
    held "short or not paged" "$service: recovered after $(( ($(now) - since) / 60 )) min"
    return 1
  fi
  now > "$base.since"
  if [ "$level" = info ]; then
    day=$(utc "$(now)" +%F)
    if [ "$(cat "$base.info-day" 2> /dev/null)" = "$day" ]; then
      held "informational, posted today" "$service: $detail"
    elif post "$TITLE: $service, for information (the machine fills it, not the node): $detail"; then
      echo "$day" > "$base.info-day"
      POSTED=1
    else
      echo "${0##*/}: posting to Slack failed" >&2
      FAILED=1
    fi
    return 1
  fi
  if [ "$level" = critical ] || [ ! -f "$key" ] \
    || (( $(now) - $(cat "$key") >= REPEAT * 3600 )); then return 0; fi
  held "posted less than $REPEAT h ago" "$service: $detail"
  return 1
}

check() {
  if [ -z "${LABEL:-}" ] || [ -z "${NODE_STATE:-}" ]; then die "check needs --state and --label"; fi
  LOG=$NODE_STATE/logs/browser-node.jsonl
  FAILED=0
  route_begin
  health "browser service" service_ok
  health "queue" queue_ok
  health "uploads" outbox_ok
  disk_read
  health disk disk_ok
  spotlight_ok
  health load load_ok
  heartbeat
  route_flush quiet  # the mini's digest only when it has something
  return "$FAILED"
}

main() {
  local command=${1:-}
  [ $# -eq 0 ] || shift
  while [ $# -gt 0 ]; do
    case $1 in
      --host) MINI=$2 ;;
      --state) NODE_STATE=$2 ;;
      --label) LABEL=$2 ;;
      --gap-minutes) GAP=$2 ;;
      --repeat-hours) REPEAT=$2 ;;
      --recover-minutes) RECOVER=$2 ;;
      *) break ;;
    esac
    shift 2
  done
  mkdir -p "$STATE"
  chmod 700 "$STATE"
  case $command in
    check|test)
      [[ ${MINI:-} =~ ^browser-[0-9]+$ ]] || die "--host must be browser-<n>"
      [[ $GAP =~ ^[1-9][0-9]*$ ]] || die "--gap-minutes must be a whole number of minutes"
      [[ $REPEAT =~ ^[1-9][0-9]*$ ]] || die "--repeat-hours must be a whole number of hours"
      [[ $RECOVER =~ ^[0-9]+$ ]] || die "--recover-minutes must be a whole number of minutes"
      TITLE="Atlas mini $MINI"
      if [ "$command" = test ]; then post "$TITLE: watchdog installed"; else check; fi ;;
    silence)
      [[ ${1:-} =~ ^[0-9]+$ ]] || die "usage: mini-watch.sh silence <minutes>"
      echo $(( $(now) + 10#$1 * 60 )) > "$STATE/silence"
      echo "mini alerts silenced for $1 minute(s)" ;;
    *) die "usage: mini-watch.sh check --host browser-<n> --state <dir> --label <label> [--gap-minutes N] [--repeat-hours N] [--recover-minutes N] | test --host browser-<n> | silence <minutes>" ;;
  esac
}

main "$@"
