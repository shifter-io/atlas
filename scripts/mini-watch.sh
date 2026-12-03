#!/bin/bash
# The browser mini's own watchdog (MONITOR-1, #1094). A launchd agent runs it every 2 minutes
# (configs/launchd/atlas-mini-watch.plist.example) and it posts to Slack itself, under the mini's
# logical name, so a mini whose home address changes still reports. Written for macOS bash 3.2.
#
#   mini-watch.sh check --host browser-<n> --state <dir> --label <label> [--gap-minutes 27]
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
set -euo pipefail

WEBHOOK=$HOME/.config/atlas/slack-webhook
STATE=${ATLAS_WATCH_STATE:-$HOME/.local/state/atlas-mini-watch}
LIMIT=600        # the same check at most once per 10 minutes (only when it flaps)
DISK_MAX=85      # percent of the state folder's file system: pages above it
DISK_CLEAR=80    # and clears at or below it (the node's start guard: browser/spool.py)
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
breakdown() {
  local used=$1 sizes node own outside
  sizes=$({ du -sk "$NODE_STATE"/* "$HOME"/Library/Caches/* /private/var/folders 2> /dev/null \
    || true; } | sort -rn | split_sizes)
  IFS='|' read -r node own outside <<< "$sizes"
  echo "the node $(human "$node") ($own); swap used $(swap_used);" \
    "the rest $(human $(( used > node ? used - node : 0 ))), not the node's" \
    "(biggest readable: $outside)"
}

# Above DISK_MAX it fails; once down, it fails until the disk is at DISK_CLEAR or less.
disk_ok() {
  local used pct detail="" limit=$DISK_MAX
  [ ! -f "$STATE/disk.down" ] || limit=$DISK_CLEAR
  read -r used pct < <(df -Pk "$NODE_STATE" | awk 'NR == 2 { sub("%", "", $5); print $3, $5 }')
  (( ${pct:-100} > limit )) || return 0
  # Measured only for the first message: an alert already open posts nothing (health).
  [ -f "$STATE/disk.down" ] || detail="; $(breakdown "${used:-0}")" || true
  echo "the disk is ${pct}% full (clears at ${DISK_CLEAR}%)${detail}"
  return 1
}

load_ok() {
  local load cpus
  load=$(sysctl -n vm.loadavg | awk '{ print $4 }')  # "{ 1m 5m 15m }"
  cpus=$(sysctl -n hw.ncpu)
  awk -v l="$load" -v c="$cpus" -v m="$LOAD_MAX" 'BEGIN { exit !(l <= c * m) }' \
    || { echo "the 15-minute load is $load on $cpus CPUs"; return 1; }
}

check() {
  if [ -z "${LABEL:-}" ] || [ -z "${NODE_STATE:-}" ]; then die "check needs --state and --label"; fi
  LOG=$NODE_STATE/logs/browser-node.jsonl
  FAILED=0
  route_begin
  health "browser service" service_ok
  health "queue" queue_ok
  health "uploads" outbox_ok
  health disk disk_ok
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
      TITLE="Atlas mini $MINI"
      if [ "$command" = test ]; then post "$TITLE: watchdog installed"; else check; fi ;;
    silence)
      [[ ${1:-} =~ ^[0-9]+$ ]] || die "usage: mini-watch.sh silence <minutes>"
      echo $(( $(now) + 10#$1 * 60 )) > "$STATE/silence"
      echo "mini alerts silenced for $1 minute(s)" ;;
    *) die "usage: mini-watch.sh check --host browser-<n> --state <dir> --label <label> [--gap-minutes N] | test --host browser-<n> | silence <minutes>" ;;
  esac
}

main "$@"
