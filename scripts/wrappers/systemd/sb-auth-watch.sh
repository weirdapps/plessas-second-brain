#!/bin/bash
# Auth watchdog — launchd surface for com.plessas.second-brain.auth-watch.
#
# Probes outlook-cli AND teams-cli. Each probe is independent: a failure in one
# doesn't stop the other. The script always exits 0; per-probe failures are
# surfaced via sentinel files + macOS notifications, which the corresponding
# sync wrappers consult to decide whether to skip their next run.
#
# Outlook flow:
#   1. Check current bearer via `outlook-cli auth-check`
#   2. If still healthy (>= MIN_HOURS_BEFORE_NOTIFY remaining): clear sentinel
#   3. If expiring soon OR auth-check failed: try `outlook-cli auth-renew`
#      first (silent headless via persistent profile + ESTSAUTHPERSISTENT
#      cookie). Only notify + touch sentinel if renew also fails.
#
# Teams flow:
#   1. Check current bearer via `teams-cli auth-check --no-auto-reauth`
#   2. Exit 0 → clear sentinel
#   3. Exit 4 (AuthRequired): try `teams-cli auth-renew` first (silent
#      headless: drives a persistent-profile browser through teams →
#      outlook → office.com to provoke Graph + chatsvcagg + ic3 captures).
#      Only notify + touch sentinel if renew also fails.
#   4. teams-cli not installed → no-op (Phase 1 deployment safety)
#
# Silent-renew architecture: both clis expose `auth-renew` (outlook since
# 1.5.0+c79c1e1, teams since post-Phase-1). Headless Chromium with the
# persisted profile lets Microsoft Entra silently re-issue Bearer tokens
# while the device-trust cookie ESTSAUTHPERSISTENT is alive (~90 days).
# When that cookie expires, only THEN is interactive login needed.
# On Linux the silent renew is not attempted at all: see AUTH_WATCH_PLATFORM.
#
# When a sentinel clears, the jobs it held back are handed to one transient unit,
# which starts them one at a time (run_restore, and the trigger at the bottom).
#
# Lives at ~/.local/bin/ (legacy from OneDrive/TCC era; constraint no longer applies post-migration).

# NOTE: deliberately NOT using `set -e` because we want both probes to run
# even if the first one fails. We do use -u and pipefail.
set -uo pipefail

export PATH="$HOME/.local/share/fnm/aliases/default/bin:$HOME/.local/bin:/opt/homebrew/bin:/usr/local/bin:/usr/bin:/bin:$PATH"

SENTINEL="$HOME/.second-brain/needs_reauth"
TEAMS_SENTINEL="$HOME/.second-brain/needs_teams_reauth"
# Epoch of the first pass that found Teams failing. See _teams_latch_or_suspect.
TEAMS_SUSPECT="$HOME/.second-brain/teams_reauth_suspect"
TEAMS_LATCH_AFTER_S=1200
GCLOUD_SENTINEL="$HOME/.second-brain/needs_gcloud_reauth"
LOG_DIR="$HOME/.second-brain/logs"
LOG="$LOG_DIR/auth-watch.log"
TRIGGERED_LOG="$LOG_DIR/auth-triggered.log"
RENEW_ERR_LOG="$LOG_DIR/auth-renew-stderr.log"
MIN_HOURS_BEFORE_NOTIFY=1   # notify + sentinel when <1h to expiry
GCLOUD_AUTO_LOGIN="$HOME/scripts/gcloud-auto-login.sh"
WRAPPER_DIR="$HOME/.local/bin"
# Overridable for the test suite: a stub on PATH cannot intercept an absolute
# path, so until 2026-09-27 every test run on a Mac posted real reauth alerts.
OSASCRIPT="${OSASCRIPT:-/usr/bin/osascript}"
# The silent renew drives a headless browser through a sign-in that never completes
# on a Linux host: on the producer it succeeded once in 347 Teams attempts and never
# in 184 Outlook ones, while the token push from the laptop renewed both. So Linux
# skips it and keeps the probe, the sentinel and the health slugs. The variable
# overrides the detection, for the tests.
AUTH_WATCH_PLATFORM="${AUTH_WATCH_PLATFORM:-$(uname -s)}"
# How long the restore waits on each job it starts, and how often it looks. Fractions
# of a second work too, which is how the tests run it.
RESTORE_WAIT_S="${AUTH_RESTORE_WAIT_S:-1800}"
RESTORE_POLL_S="${AUTH_RESTORE_POLL_S:-10}"
# This script, by absolute path, for the transient unit that runs the restore.
SELF="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)/$(basename "${BASH_SOURCE[0]}")"

mkdir -p "$LOG_DIR" "$(dirname "$SENTINEL")"

# A file's mtime in epoch seconds: GNU stat, else BSD stat (a Mac), else "-".
_mtime() { stat -c %Y "$1" 2>/dev/null || stat -f %m "$1" 2>/dev/null || echo -; }

# --- Snapshot sentinel state BEFORE probes run.
# When a probe successfully renews auth it clears its sentinel; comparing this
# snapshot to the post-probe state tells us which sentinels were just cleared
# so we can re-trigger the wrappers that skipped during the outage window.
# Without this, a sentinel cleared at 10:00 doesn't unblock daily-sync (07:00
# cron) until tomorrow morning — we lose ~24h of extraction.
GCLOUD_WAS_BLOCKED=0
OUTLOOK_WAS_BLOCKED=0
TEAMS_WAS_BLOCKED=0
# When needs_gcloud_reauth went up, which set_sentinel keeps as its mtime. The
# restore reads it to tell a daily sync that ran before the outage from one that
# skipped during it.
GCLOUD_SET_AT="-"
[ -f "$GCLOUD_SENTINEL" ] && GCLOUD_WAS_BLOCKED=1 && GCLOUD_SET_AT=$(_mtime "$GCLOUD_SENTINEL")
[ -f "$SENTINEL" ]        && OUTLOOK_WAS_BLOCKED=1
[ -f "$TEAMS_SENTINEL" ]  && TEAMS_WAS_BLOCKED=1

ts() { date '+%Y-%m-%d %H:%M:%S'; }
log() { echo "$(ts) — $*" >> "$LOG"; }

# --- Restart, one at a time, the jobs a cleared sentinel held back ---------------
# `sb-auth-watch.sh --restore <restored-at> <gcloud-set-at|-> <unit>...`, which the
# trigger at the bottom of this script hands to a transient unit of its own.
#
# The trigger used to start every job in the same second. On 2026-10-10 at 12:02 it
# started the daily sync, calendar, Teams, attachments and mail together, whose
# recent memory peaks sum to about 15 GB on a host with 7.7 GB of RAM and 4 GB of
# swap; it survived because the peaks did not line up. The daily sync also ran a
# second time that day and replaced the morning's backup, after a recovery that was
# not one. So each job now starts only when none of them is running, and is waited
# on until it has finished, for at most RESTORE_WAIT_S, before the next. A job that
# overruns is left running and the next one starts beside it: bounded, never stuck.
RESTORE_UNITS=(sb-daily-sync.service sb-outlook-sync.service sb-calendar-sync.service sb-teams-sync.service sb-news-sync.service sb-conversation-sync.service sb-attachments.service)

_polls() {   # how many RESTORE_POLL_S fit in RESTORE_WAIT_S, rounded up
  awk -v w="$RESTORE_WAIT_S" -v p="$RESTORE_POLL_S" \
    'BEGIN { n = (p > 0) ? w / p : 0; printf "%d", (n > int(n)) ? int(n) + 1 : n }'
}

_busy() {   # 0 while any of the jobs a restore starts is running, a timer's run included
  # Read first, match after: piped under pipefail, is-active's own non-zero status
  # (any unit inactive) or a SIGPIPE from grep -q would read as "nothing running".
  local states
  states=$(systemctl --user is-active "${RESTORE_UNITS[@]}" 2>/dev/null)
  grep -qxE 'active|activating|deactivating|reloading' <<< "$states"
}

_wait_quiet() {
  local n
  n=$(_polls)
  while _busy; do
    if [ "$n" -le 0 ]; then
      log "auth-restore: a job is still running after ${RESTORE_WAIT_S}s; going on"
      return 0
    fi
    sleep "$RESTORE_POLL_S"
    n=$((n - 1))
  done
}

_epoch() {   # a systemd timestamp in epoch seconds: "@1728541752", or a local date
  case "$1" in
    @*) echo "${1#@}" ;;
    # systemd before 248 has no --timestamp=unix. Its local date, zone dropped, read
    # by GNU date in the same local time.
    *[0-9]*) date -d "${1% *}" +%s 2>/dev/null ;;
    *) return 1 ;;
  esac
}

_succeeded_at() {   # when a unit's last run ended, if it ended in success
  local out result stamp
  out=$(systemctl --user show --timestamp=unix -p Result -p ExecMainExitTimestamp "$1" 2>/dev/null) \
    || out=$(systemctl --user show -p Result -p ExecMainExitTimestamp "$1" 2>/dev/null) \
    || return 1
  result=$(printf '%s\n' "$out" | sed -n 's/^Result=//p')
  stamp=$(printf '%s\n' "$out" | sed -n 's/^ExecMainExitTimestamp=//p')
  [ "$result" = success ] || return 1
  _epoch "$stamp"
}

_on_today() {   # 0 when an epoch falls on today's local date
  local day
  day=$(date -d "@$1" +%F 2>/dev/null || date -r "$1" +%F 2>/dev/null) || return 1
  [ "$day" = "$(date +%F)" ]
}

_start_and_wait() {   # start a unit and wait, at most RESTORE_WAIT_S, for it to finish
  local unit="$1" n pid
  n=$(_polls)
  systemctl --user reset-failed "$unit" 2>/dev/null || true
  # A plain start returns once a Type=oneshot unit has run to its end, and joins a
  # run already in progress rather than starting a second one.
  systemctl --user start "$unit" >/dev/null 2>>"$LOG" &
  pid=$!
  while kill -0 "$pid" 2>/dev/null; do
    if [ "$n" -le 0 ]; then
      # Stops the waiting client only: systemd keeps the job it queued.
      kill "$pid" 2>/dev/null
      wait "$pid" 2>/dev/null
      log "auth-restore: $unit still running after ${RESTORE_WAIT_S}s; starting the next job beside it"
      return 0
    fi
    sleep "$RESTORE_POLL_S"
    n=$((n - 1))
  done
  if wait "$pid"; then
    log "auth-restore: $unit finished"
  else
    log "auth-restore: $unit failed, and its own unit reports it"
  fi
}

run_restore() {   # run_restore <restored-at> <gcloud-set-at|-> <unit>...
  local restored_at="$1" gcloud_set_at="$2" unit ended
  shift 2
  log "auth-restore: starting $* one at a time"
  for unit in "$@"; do
    _wait_quiet
    if ended=$(_succeeded_at "$unit"); then
      if [ "$ended" -ge "$restored_at" ]; then
        log "auth-restore: $unit already ran since the restore; not running it again"
        continue
      fi
      # Once a day is enough: a second daily sync costs twenty minutes. It exited 0
      # when it SKIPPED on needs_gcloud_reauth until 2026-10-21 (69 since, which is
      # not a success here), so only a success from before that sentinel went up
      # proves it ran. A second run no longer redoes the backup: the wrapper keeps
      # the day's snapshot.
      if [ "$unit" = sb-daily-sync.service ] && [ "$gcloud_set_at" != - ] \
         && [ "$ended" -lt "$gcloud_set_at" ] && _on_today "$ended"; then
        log "auth-restore: sb-daily-sync already succeeded today, before the outage; not running it again"
        continue
      fi
    fi
    _start_and_wait "$unit"
  done
  log "auth-restore: done"
}

if [ "${1:-}" = "--restore" ]; then
  shift
  run_restore "$@"
  exit 0
fi

# Serialise runs. This script is invoked from TWO places: sb-auth-watch.service
# (its own timer, 00/04/08/12/16/20) and sb-outlook-sync.sh's pre-flight
# (hourly, on the hour). They collide exactly at those six ticks. Two concurrent
# teams-cli renews fight over the same persistent Playwright profile and both
# can lose: on 2026-08-10 00:00 the headed renew died with "no Bearer captured,
# audiences seen: (none)", then latched needs_teams_reauth.
# Non-blocking on purpose: the loser skips rather than delaying outlook-sync.
# macOS has no flock, so the guard is a no-op there and behaviour is unchanged.
LOCK="$HOME/.second-brain/.auth-watch.lock"
exec 9>"$LOCK"
if command -v flock >/dev/null 2>&1 && ! flock -n 9; then
  log "another auth-watch run holds the lock; skipping this invocation"
  exit 0
fi

# --- Findings channel -------------------------------------------------------
# The notify_* helpers below are osascript, i.e. a no-op on Linux. On the VPS a
# dead token therefore had NO route to a human: this script exits 0 by design
# (correctly: its job is probing, and it probed fine), the sentinel only gates
# other jobs, and the email path belongs to a different job entirely. On
# 2026-08-09 that cost two hours of silent Graph 401s.
#
# Ping a per-surface Healthchecks check instead, which gives dedup, auto-resolve
# and escalation for free. ?create=1 provisions the check on first ping, so
# there is nothing to register by hand.
#
# These are deliberately SEPARATE from the unit's own hc-success/hc-fail, which
# answer "did the watchdog run", not "is auth healthy". Never conflate the two:
# a watchdog that reports its findings through its own exit status can no longer
# distinguish "I am broken" from "I found something broken".
[ -r "$HOME/.config/healthchecks-ping.env" ] && . "$HOME/.config/healthchecks-ping.env"
hc_report() {  # hc_report <slug> <ok|fail>
  [ -n "${HC_PING_URL:-}" ] || return 0
  local suffix="" state="${XDG_RUNTIME_DIR:-/run/user/$(id -u)}/hc-failstreak/$1"
  if [ "$2" = "fail" ]; then
    # ROUTE THE FAIL PING THROUGH THE SAME GATE THE SYSTEMD PATH USES.
    #
    # ~/.config/hc-failstreak.conf lists sb-auth-teams, sb-auth-outlook and
    # sb-auth-gcloud at N=2, and that damping has NEVER applied to any of the
    # three. It is an ExecCondition= on the hc-fail@ TEMPLATE
    # (hc-fail@.service.d/zz-failstreak.conf), so it only gates pings emitted by
    # OnFailure=hc-fail@<unit>. These three are SLUGS, not units: no
    # sb-auth-teams.service exists, they are pinged only from here, and this
    # function curled ${HC_PING_URL}/$1/fail straight past the gate. The config
    # read as active and governed nothing.
    #
    # Cost, measured 2026-09-11: seven sb-auth-teams down-flips in six days
    # (api_flip, UTC: 09-06 13:02, 09-08 10:35, 09-09 01:01, 09-09 15:32,
    # 09-10 16:34, 09-11 01:03, 09-11 22:32). They come in TWO SHAPES and N=2 is
    # deliberately right for both, which is the whole argument for this gate:
    #   short: 09-11 22:32:56 EEST latched and the very next probe was healthy.
    #     One cycle. It should never have paged, and under N=2 it does not.
    #   long:  09-11 01:03 UTC ran until 15:02 UTC. auth-watch.log holds THIRTEEN
    #     consecutive teams latches from 11:32 to 14:41 EEST with no intervening
    #     "health-check ok", outlook failing in lockstep. N=2 still pages for
    #     this, on the second consecutive cycle, which is 1-2 minutes later
    #     because this script runs from two schedules (its own 4-hourly timer
    #     AND sb-outlook-sync's hourly pre-flight). Damping costs it ~2 minutes.
    #
    # AND THE RENEW ABOVE RESCUES NEITHER SHAPE, which is why the ping has to be
    # damped rather than the failure prevented here. teams-cli auth-renew has
    # succeeded ONCE in 295 attempts on this box since 2026-06-10, and
    # outlook-cli auth-renew 0 times in 139. Headless renewal does not work at
    # all; sync-tokens-to-vps.sh pushing from the Mac is the only thing that
    # actually renews either surface. So every probe failure reaches the latch.
    #
    # An earlier version of this comment blamed the 22:32 event on sb-teams-sync
    # racing this script over the Playwright profile. That was WRONG and is
    # recorded here so it is not re-derived: 164 of the 294 renew failures fall
    # in the :00-:04 tick band where sb-teams-sync provably is not running, and
    # the single success took 42s while every failure returns instantly. Instant
    # failure is the broken path, not a contended one.
    #
    # THE BIAS STAYS TOWARDS ALERTING, matching hc-failstreak.sh's own rule that
    # every uncertain path exits 0. A missing or non-executable gate pings; it
    # never suppresses. Only an explicit "suppressed" verdict holds the ping back.
    if [ -x "$HOME/.local/bin/hc-failstreak.sh" ] \
       && ! "$HOME/.local/bin/hc-failstreak.sh" "$1"; then
      return 0
    fi
    suffix="/fail"
  else
    # Mirror hc-success@.service.d/zz-failstreak-clear.conf, which does exactly
    # this for the systemd path: a success clears the counter, so N counts
    # CONSECUTIVE failures. Without this the streak is a lifetime tally and the
    # second failure of the month alerts as if it were the second in a row.
    rm -f "$state" 2>/dev/null || true
  fi
  # The URL goes to curl as a config line on stdin, never in argv, where every process
  # listing on the host could read the ping key (security audit 2026-11-01).
  curl -fsS -m 10 --retry 2 -o /dev/null -K - \
    <<<"url = \"${HC_PING_URL}/$1${suffix}?create=1\"" 2>/dev/null || true
  return 0
}

notify_interactive_required() {
  local detail="$1"
  "$OSASCRIPT" -e "display notification \"$detail\" with title \"second-brain auth: run outlook-cli login\"" 2>/dev/null || true
  command -v terminal-notifier > /dev/null && \
    terminal-notifier -title "second-brain auth" -message "Run: outlook-cli login (${detail})" -sound Glass 2>/dev/null || true
}

notify_teams_reauth() {
  "$OSASCRIPT" -e \
    'display notification "Run: teams-cli login" with title "second-brain: teams reauth needed" sound name "Basso"' \
    2>/dev/null || true
  command -v terminal-notifier > /dev/null && \
    terminal-notifier -title "second-brain teams auth" -message "Run: teams-cli login" -sound Basso 2>/dev/null || true
}

notify_gcloud_reauth() {
  "$OSASCRIPT" -e \
    'display notification "Vertex AI extraction will fail. Run: gcloud auth application-default login" with title "second-brain: gcloud ADC reauth needed" sound name "Basso"' \
    2>/dev/null || true
  command -v terminal-notifier > /dev/null && \
    terminal-notifier -title "second-brain gcloud auth" -message "Run: gcloud auth application-default login" -sound Basso 2>/dev/null || true
}

# --- Silent renew helper (returns 0 on success, non-zero on failure) ---
#
# WHY STDERR IS KEPT. `2>/dev/null` used to be here, on the reasoning below that
# the diagnostic prints confuse jq. They do, which is why stdout is still parsed
# alone — but discarding stderr threw away the only account of WHY a renew
# failed. On 2026-09-11 this path had 319 `silent renew failed (stdout: )` lines
# against 1 success, every one of them empty, and the two red timers that
# prompted the audit could not be diagnosed past "the renew does not work".
# Stderr now goes to auth-renew-stderr.log, which already exists for exactly
# this purpose and stopped being written on 2026-09-03.
#
# The elapsed time is logged because it is the one field that separates the two
# failure modes: a renew that runs and times out takes 30-90s, while one that
# never started (busy profile, missing DISPLAY, bad flag) returns in under a
# second. Those need opposite responses and looked identical in the old line.
_renew_stderr_note() {   # $1 = surface, $2 = elapsed seconds, $3 = stderr file
  { printf '===== %s %s (%ss, FAILED) =====\n' "$(ts)" "$1" "$2"; cat "$3"; } >> "$RENEW_ERR_LOG"
  printf '%s' "$(tr '\n' ' ' < "$3" | tail -c 300)"
}

_renew_possible() { [ "$AUTH_WATCH_PLATFORM" != Linux ]; }

# Set a sentinel and say who set it and why: on 2026-10-10 needs_gcloud_reauth went
# up between two probes that both found ADC healthy, and no line named the writer.
# Created only when absent, so its mtime stays the moment it went up, which the
# health report prints as "present since" and the restore reads (GCLOUD_SET_AT).
set_sentinel() {   # set_sentinel <file> <reason>
  if [ -e "$1" ]; then
    log "$(basename "$1") still set: $2"
    return 0
  fi
  : > "$1"
  log "set $(basename "$1"): $2 (auth-watch pid $$, run by: $(ps -o args= -p "$PPID" 2>/dev/null | cut -c1-120))"
}

try_silent_renew_outlook() {
  if ! _renew_possible; then
    log "outlook: no silent renew on Linux; the token push from the laptop renews it"
    return 1
  fi
  log "outlook: attempting silent auth-renew (headless via persistent profile)"
  local renew_stdout err t0 elapsed
  err=$(mktemp); t0=$SECONDS
  if renew_stdout=$(outlook-cli auth-renew 2>"$err"); then
    log "outlook: silent renew OK in $(( SECONDS - t0 ))s — $(echo "$renew_stdout" | jq -r '"expires=" + .tokenExpiresAt + " durationMs=" + (.durationMs | tostring)' 2>/dev/null || echo 'ok-but-output-unparseable')"
    rm -f "$err"
    return 0
  fi
  elapsed=$(( SECONDS - t0 ))
  log "outlook: silent renew failed in ${elapsed}s (stdout: $(echo "$renew_stdout" | head -c 200)) (stderr: $(_renew_stderr_note outlook "$elapsed" "$err"))"
  rm -f "$err"
  return 1
}

try_silent_renew_teams() {
  if ! _renew_possible; then
    log "teams: no silent renew on Linux; the token push from the laptop renews it"
    return 1
  fi
  log "teams: attempting silent auth-renew (headless via persistent profile)"
  local renew_stdout err t0 elapsed
  err=$(mktemp); t0=$SECONDS
  if renew_stdout=$(teams-cli auth-renew 2>"$err"); then
    log "teams: silent renew OK in $(( SECONDS - t0 ))s — $(echo "$renew_stdout" | jq -r '"audiencesCaptured=" + (.audiencesCaptured | tostring) + " durationMs=" + (.durationMs | tostring)' 2>/dev/null || echo 'ok-but-output-unparseable')"
    rm -f "$err"
    return 0
  fi
  elapsed=$(( SECONDS - t0 ))
  log "teams: silent renew failed in ${elapsed}s (stdout: $(echo "$renew_stdout" | head -c 200)) (stderr: $(_renew_stderr_note teams "$elapsed" "$err"))"
  rm -f "$err"
  return 1
}

# --- Outlook auth probe ---
auth_check_outlook() {
  local result expires_at expires_epoch now_epoch hours_remaining seconds_remaining

  if ! result=$(outlook-cli auth-check --json --no-auto-reauth 2>&1); then
    log "outlook auth-check failed: $result"
    # Try silent renew first; fall back to user notification only if it fails.
    if try_silent_renew_outlook; then
      rm -f "$SENTINEL"
      return 0
    fi
    notify_interactive_required "auth-check failed AND silent renew failed"
    set_sentinel "$SENTINEL" "outlook auth-check failed and no renew restored it"
    return 1
  fi

  expires_at=$(echo "$result" | jq -r '.tokenExpiresAt // empty')
  if [ -z "$expires_at" ]; then
    log "outlook auth-check returned no tokenExpiresAt: $result"
    notify_interactive_required "no token expiry returned"
    set_sentinel "$SENTINEL" "outlook auth-check returned no token expiry"
    return 1
  fi

  # `date -j -f` doesn't parse millisecond precision, so use python — outlook-cli
  # emits expiry as "2026-04-23T03:31:14.000Z" (millis included).
  expires_epoch=$(/usr/bin/python3 -c "
import sys, datetime
print(int(datetime.datetime.fromisoformat(sys.argv[1].replace('Z','+00:00')).timestamp()))
" "$expires_at" 2>/dev/null || echo 0)
  now_epoch=$(date "+%s")
  hours_remaining=$(( (expires_epoch - now_epoch) / 3600 ))
  seconds_remaining=$(( expires_epoch - now_epoch ))

  log "outlook bearer expires $expires_at (${hours_remaining}h / ${seconds_remaining}s remaining)"

  if [ "$hours_remaining" -ge "$MIN_HOURS_BEFORE_NOTIFY" ]; then
    log "outlook bearer still healthy (≥${MIN_HOURS_BEFORE_NOTIFY}h); no action"
    rm -f "$SENTINEL"
    return 0
  fi

  log "outlook bearer expiring within ${MIN_HOURS_BEFORE_NOTIFY}h"
  if try_silent_renew_outlook; then
    rm -f "$SENTINEL"
    return 0
  fi
  log "outlook bearer not renewed: interactive login required"
  notify_interactive_required "bearer expires in ${hours_remaining}h, silent renew failed"

  # Do NOT latch while the bearer still works. auth-check passed at the top of
  # this function, so the session is usable for another $seconds_remaining, and
  # this sentinel gates mail, calendar, attachments and curation all at once.
  # Latching here treats "a renewal I did not need yet did not work" as an
  # outage. Measured 2026-09-03 16:04: renewal failed with 2468s (41 minutes) of
  # valid token left, the sentinel went down, and because only an interactive
  # login clears it, the whole pipeline stayed blocked long past the point where
  # the token would have carried several more syncs. Notify, but keep working:
  # the run after expiry takes the auth-check-failed branch above and latches
  # then, on evidence rather than on a forecast.
  if [ "$seconds_remaining" -gt 0 ]; then
    log "outlook bearer still valid for ${seconds_remaining}s; not latching the sentinel yet"
    return 1
  fi

  set_sentinel "$SENTINEL" "outlook bearer expired and was not renewed"
  return 1
}

# --- Teams auth probe (added in teams ingest Phase 1) ---
# Mirrors the outlook probe shape: degraded/AuthRequired → sentinel + notify.
# teams-cli not installed → silent no-op (the `command -v` guard makes this
# safe to ship before the CLI lands on every machine).
#
# Probe choice: `health-check` (NOT `auth-check`). auth-check only verifies the
# base Graph token; teams-sync also needs chatsvcagg.teams.microsoft.com which
# expires/disappears independently. Past incident (2026-05-02): auth-check was
# returning 0 every hour while teams-sync 401'd 11 hours straight on chatsvcagg.
# health-check probes Graph + chatsvc + chatsvcagg and exits non-zero when
# overall != "ok".

# ONE FAILING PASS IS NOT AN OUTAGE, SO IT DOES NOT CLOSE THE GATE (2026-09-23).
# The Teams bearer this host holds is a copy pushed by the producer Mac every 15
# minutes, and a copy captured late in its life expires here roughly ten minutes
# before the next push replaces it. Every such gap was followed by a pass that
# found health-check failing, tried the VPS renew (1 success in 87 attempts), and
# latched needs_teams_reauth, which then held sb-teams-sync off for 25 minutes
# after the next push had already fixed it, until a later pass cleared it.
#
# So the first failing pass only records WHEN it failed. The sentinel is set when
# a pass still finds Teams failing TEAMS_LATCH_AFTER_S or more after that, and any
# healthy pass clears both files. The clock runs from the first failure and is
# never refreshed by a later one, so a session that keeps failing still latches
# twenty minutes in rather than never. "interactive login required" is logged
# only when the gate actually closes, as before.
_teams_latch_or_suspect() {   # $1 = the reason, as the log has always phrased it
  local now first age
  now=$(date +%s)
  first=$(tr -dc '0-9' 2>/dev/null < "$TEAMS_SUSPECT")
  if [ -z "$first" ]; then
    echo "$now" > "$TEAMS_SUSPECT"
    log "teams: $1; first failed pass, marking suspect and NOT latching (needs_teams_reauth only if still failing on a pass ${TEAMS_LATCH_AFTER_S}s+ from now)"
    return 1
  fi
  age=$(( now - first ))
  if [ "$age" -lt "$TEAMS_LATCH_AFTER_S" ]; then
    log "teams: $1; still failing ${age}s after the first failed pass, latching only from ${TEAMS_LATCH_AFTER_S}s"
    return 1
  fi
  log "teams: $1; failing on two passes ${age}s apart: interactive login required"
  notify_teams_reauth
  set_sentinel "$TEAMS_SENTINEL" "teams failing on two passes ${age}s apart"
  rm -f "$TEAMS_SUSPECT"
  return 1
}

auth_check_teams() {
  if ! command -v teams-cli >/dev/null 2>&1; then
    log "teams-cli not on PATH; skipping teams probe"
    return 0
  fi

  # Run the probe first, THEN capture rc.
  local hc_out
  hc_out=$(teams-cli health-check 2>/dev/null)
  local rc=$?

  if [ "$rc" -eq 0 ]; then
    log "teams-cli health-check ok (all audiences accepted)"
    rm -f "$TEAMS_SENTINEL" "$TEAMS_SUSPECT"
    return 0
  fi

  # Anything non-zero = degraded. Extract which audiences failed for the log.
  local failing
  failing=$(echo "$hc_out" | jq -r '[.probes[] | select(.ok == false) | .name] | join(",")' 2>/dev/null || echo "unknown")
  log "teams-cli health-check rc=$rc, failing probes: $failing"

  if try_silent_renew_teams; then
    # Renew said it captured everything — verify with health-check before
    # declaring victory. Strict auth-renew should already guarantee this, but
    # belt-and-braces: if the next health-check still fails, the renew lied.
    if teams-cli health-check >/dev/null 2>&1; then
      log "teams: silent renew + post-renew health-check ok"
      rm -f "$TEAMS_SENTINEL" "$TEAMS_SUSPECT"
      return 0
    fi
    _teams_latch_or_suspect "renew claimed ok but post-renew health-check still failing"
    return 1
  fi

  # Re-probe before latching. The condition that got us here can clear on its
  # own: on 2026-09-03 16:05 this latched on `failing probes: graph_me` alone,
  # a single transient probe, while chatsvcagg (the audience that actually
  # carries messages) was healthy, and health-check returned ok again minutes
  # later. The renew attempt itself takes ~90s, which is long enough for a blip
  # to pass, so the state this decides on must be re-read rather than assumed
  # from before the renew. The success branch above already re-probes for the
  # opposite reason; this is the same distrust applied symmetrically.
  if teams-cli health-check >/dev/null 2>&1; then
    log "teams: health-check passes on a second look; transient, not latching"
    rm -f "$TEAMS_SENTINEL" "$TEAMS_SUSPECT"
    return 0
  fi

  if _renew_possible; then
    _teams_latch_or_suspect "silent renew failed"
  else
    _teams_latch_or_suspect "health-check still failing"
  fi
  return 1
}

# --- Vertex AI / gcloud ADC probe ---
# Email + conversation extraction goes through Vertex AI (Gemini for embeddings,
# Anthropic Claude on Vertex for extraction). Both use Application Default
# Credentials. ADC's refresh token is independent of the user-auth refresh
# token — when it expires (security policy, ~weeks), every Vertex AI call
# fails with "RefreshError: Reauthentication is needed" and the extraction
# circuit breaker trips into 1h "QUOTA PAUSE" loops without surfacing why.
#
# Past incident (2026-05-03): 14h of silent extraction failures — sync ran
# hourly, fetched mail successfully, then extraction failed all 20+ messages
# with RefreshError. auth-watch didn't probe gcloud, so the sentinel never
# fired and no notification surfaced.
#
# Strategy mirrors the UserPromptSubmit hook in ~/.claude/hooks.json: probe
# fast (single CLI call), refresh in background if expired (delegating to
# gcloud-auto-login.sh which already handles the headless+browser flow for
# both user auth and ADC). Don't block: gcloud-auto-login.sh has its own
# 180s timeout and may need to drive a Chrome tab.
auth_check_gcloud_adc() {
  # Resolve gcloud across macOS (Homebrew) and the Linux VPS (SDK install).
  # Hardcoding /opt/homebrew/bin/gcloud made this probe ALWAYS fail on the VPS
  # (no Homebrew there) — so auth-watch could only ever `touch` the gcloud
  # sentinel, never clear it. Since sb-outlook-sync.sh calls this as a per-run
  # self-heal, every hourly run planted a false needs_gcloud_reauth that then
  # blocked its own load step. Try known install locations, then fall back to
  # PATH (mirrors health_check.py's launchctl_bin/systemctl_bin resolution).
  # AUTH_WATCH_GCLOUD names the binary outright, for the tests: the paths above win
  # over any stub on PATH, and a real gcloud took 11s to fail from a test's HOME.
  local c gcloud_bin="${AUTH_WATCH_GCLOUD:-}"
  if [ -z "$gcloud_bin" ]; then
    for c in /opt/homebrew/bin/gcloud "$HOME/google-cloud-sdk/bin/gcloud" /usr/local/bin/gcloud /usr/bin/gcloud; do
      [ -x "$c" ] && { gcloud_bin="$c"; break; }
    done
  fi
  [ -z "$gcloud_bin" ] && gcloud_bin="$(command -v gcloud 2>/dev/null || echo gcloud)"

  if "$gcloud_bin" auth application-default print-access-token &>/dev/null 2>&1; then
    log "gcloud ADC ok"
    rm -f "$GCLOUD_SENTINEL"
    return 0
  fi

  log "gcloud ADC expired (or refresh token revoked) — Vertex AI extraction will fail"
  set_sentinel "$GCLOUD_SENTINEL" "gcloud ADC probe failed"
  notify_gcloud_reauth

  if [ -x "$GCLOUD_AUTO_LOGIN" ]; then
    log "launching gcloud-auto-login.sh in background (timeout=180s, may drive Chrome)"
    # stdout goes nowhere: the helper ends by echoing the ADC access token, and
    # appending it here left live bearer tokens in a plaintext log. Nothing in
    # this script reads that output; stderr carries the diagnostics.
    nohup "$GCLOUD_AUTO_LOGIN" >/dev/null 2>>"$LOG_DIR/gcloud-auto-login.log" &
    return 1
  fi

  log "gcloud-auto-login.sh not executable at $GCLOUD_AUTO_LOGIN — manual gcloud auth application-default login required"
  return 1
}

auth_check_outlook || true
auth_check_teams || true
auth_check_gcloud_adc || true

# Teams token watchdog: alerts when chatsvcagg is close to expiry. Carried over
# from ~/scripts/auth-watch.sh on 2026-08-10 when this script replaced it as the
# scheduled probe. Without this line the repoint would have silently dropped the
# alert, since that was the only caller.
if [ -x "$HOME/scripts/teams-token-watchdog.sh" ]; then
  "$HOME/scripts/teams-token-watchdog.sh" >/dev/null 2>&1 || true
fi

# Report each surface. Sentinel present == that surface needs a human.
if [ -f "$SENTINEL" ];        then hc_report sb-auth-outlook fail; else hc_report sb-auth-outlook ok; fi
if [ -f "$TEAMS_SENTINEL" ];  then hc_report sb-auth-teams   fail; else hc_report sb-auth-teams   ok; fi
if [ -f "$GCLOUD_SENTINEL" ]; then hc_report sb-auth-gcloud  fail; else hc_report sb-auth-gcloud  ok; fi

# --- Re-trigger wrappers whose sentinels were just cleared.
# Each wrapper has its own sentinel guards at the top, so dispatching one whose
# OTHER blocker is still active is safe — it'll log SKIP and exit 0.

# The launchd label and the systemd unit that run a wrapper: sets the caller's
# label and unit.
job_ids() {
  label="" unit=""
  case "$1" in
    sb-daily-sync.sh)       label="com.plessas.second-brain-sync"          unit="sb-daily-sync.service" ;;
    sb-calendar-sync.sh)    label="com.plessas.second-brain.calendar-sync" unit="sb-calendar-sync.service" ;;
    sb-teams-sync.sh)       label="com.plessas.second-brain.teams-sync"    unit="sb-teams-sync.service" ;;
    sb-attachment-pass.sh)  label="com.plessas.second-brain.attachments"   unit="sb-attachments.service" ;;
    # Fired below but missing here until 2026-09-27, so every restoration took
    # the nohup fallback: killed with this unit's cgroup when auth-watch ran on
    # its own timer, and a second full mail sync beside the first when it ran as
    # sb-outlook-sync's pre-flight. From the pre-flight the unit is already
    # activating, and systemd merges this start into that job.
    sb-outlook-sync.sh)     label="com.plessas.second-brain.sync"          unit="sb-outlook-sync.service" ;;
    # VPS-only jobs: no launchd label, so on a Mac they are not restored.
    sb-news-sync.sh)         unit="sb-news-sync.service" ;;
    sb-conversation-sync.sh) unit="sb-conversation-sync.service" ;;
  esac
}

trigger_job() {
  local script="$1"
  local reason="$2"
  if [ ! -x "$WRAPPER_DIR/$script" ]; then
    log "auth-trigger: $script not executable, skipping"
    return
  fi

  # Fire via launchctl kickstart, not nohup. Backgrounded children of this
  # script live inside auth-watch's process group; when auth-watch exits a few
  # seconds later, launchd reaps the group with SIGTERM and kills the children
  # mid-flight (observed: daily-sync, calendar-sync, teams-sync, curate-docs
  # all dying with "Received signal 15" right after a restoration trigger).
  # kickstart starts the matching launchd job under its own management.
  local label="" unit=""
  job_ids "$script"

  # systemd first on Linux, launchd first on macOS. Both hand the job to the
  # platform supervisor so it runs under ITS management. The nohup fallback is
  # a last resort and is actively unsafe: the child lands in THIS script's
  # cgroup (systemd KillMode=control-group) or process group (launchd) and is
  # SIGTERMed the instant we exit. It only ever worked because the caller
  # outlived it. Measured on the VPS: 2026-08-09 17:00 parent 2m15s vs child
  # 54s (survived), but 2026-08-10 01:00 parent 42s vs a ~55s child (would have
  # been killed). As its own probe-only unit this script exits in well under a
  # minute, so the fallback would lose that race nearly every time.
  #
  # reset-failed BEFORE the start, or this trigger is a no-op in the only case
  # it exists for. systemd refuses a start once StartLimitBurst is spent inside
  # StartLimitIntervalSec, and `--no-block` means the refusal never reaches our
  # exit status: the queued job is rejected later, the log line below still says
  # "started", and nothing runs. reset-failed clears the failed state AND the
  # rate-limit counter, which is the half that matters here.
  #
  # Observed on the VPS 2026-09-18. sb-teams-sync carries Restart=on-failure
  # with StartLimitBurst=3 in a 1800s window, sized on the assumption that an
  # attempt costs "timeout + 90s". A reauth-sentinel skip does not: it exits 75
  # in under a second, so three of them burn the whole budget in 92 seconds.
  #   22:32:03  timer fires, sentinel present, exit 75
  #   22:33:33  restart 1, sentinel still present, exit 75
  #   22:33:44  this script's health-check passes, sentinel cleared
  #   22:33:45  this script calls start -> "Start request repeated too quickly"
  # The unit then sat failed for the next hour with a perfectly good token,
  # holding three estate rows red (the timer, vps:health:failed-units, and the
  # sb-teams-sync dead-man), and our own log claimed we had started it.
  #
  # Ignore the exit status deliberately: reset-failed on a healthy unit is a
  # no-op that returns 0, and on a unit that vanished it returns non-zero, which
  # is the `start` below's problem to report, not a reason to skip the start.
  if [ -n "$unit" ] && command -v systemctl >/dev/null 2>&1 \
     && { systemctl --user reset-failed "$unit" 2>/dev/null || true; } \
     && systemctl --user start --no-block "$unit" 2>/dev/null; then
    log "auth-trigger: started $unit via systemd (reason=$reason)"
  elif [ -n "$label" ] && command -v launchctl >/dev/null 2>&1 \
     && launchctl kickstart "gui/$UID/$label" >/dev/null 2>&1; then
    log "auth-trigger: kickstarted $label (reason=$reason)"
  else
    # 9>&- closes the lock fd for the child. It would otherwise hold
    # auth-watch's flock for as long as it ran, and every auth-watch run in
    # that time would find the lock taken and skip its probes.
    nohup "$WRAPPER_DIR/$script" >> "$TRIGGERED_LOG" 2>&1 9>&- &
    log "auth-trigger: nohup-fallback $script (pid=$!, reason=$reason, label=${label:-none} unit=${unit:-none})"
  fi
}

# Hand the restored jobs to a transient unit of their own, which runs run_restore:
# one at a time, in the order given. Neither caller of this script can wait for
# them. Its own unit is stopped after ten minutes and the daily sync alone takes
# twenty, and sb-outlook-sync runs it as a pre-flight, where waiting would hold the
# mail sync and then wait on it. The transient unit is outside both, and shows in
# `systemctl --user list-units 'sb-auth-restore-*'` while it runs. No --collect,
# so one that fails stays listed. Returns non-zero when systemd did not take it.
hand_off_restore() {   # hand_off_restore <reason> <wrapper>...
  local reason="$1" script label unit name
  local units=()
  shift
  command -v systemd-run >/dev/null 2>&1 || return 1
  for script in "$@"; do
    job_ids "$script"
    [ -n "$unit" ] && units+=("$unit")
  done
  [ "${#units[@]}" -gt 0 ] || return 1
  name="sb-auth-restore-$(date +%Y%m%d%H%M%S)-$$"
  if systemd-run --user --unit="$name" \
       --description="second-brain: restart the jobs an auth outage held back, one at a time" \
       --setenv=AUTH_RESTORE_WAIT_S="$RESTORE_WAIT_S" --setenv=AUTH_RESTORE_POLL_S="$RESTORE_POLL_S" \
       /bin/bash "$SELF" --restore "$(date +%s)" "$GCLOUD_SET_AT" "${units[@]}" \
       >/dev/null 2>>"$LOG"; then
    log "auth-trigger: $name starts ${units[*]} one at a time (reason=$reason)"
    return 0
  fi
  log "auth-trigger: systemd-run did not take $name; starting the jobs together, as before"
  return 1
}

# Determine which wrappers should fire. A job runs at most once per auth-watch
# tick even if multiple sentinels were restored.
fire_daily=0
fire_calendar=0
fire_teams=0
fire_attachments=0
# Mail was missing from this list. A reauth restored every other outlook-gated
# job but left sb-outlook-sync waiting for its next tick, so the 2026-08-18
# lapse cost four hours of mail instead of minutes — and the overnight schedule
# (22:00 -> 01:00 -> 07:00) can stretch that to nine.
fire_outlook_sync=0
# News and conversation sync gate on needs_gcloud_reauth too, and were left to their next
# slot: on 2026-12-17 news went 4h 1m without a good run against a 3h allowance.
fire_news=0
fire_conversation=0
restored=""

if [ "$GCLOUD_WAS_BLOCKED" = "1" ] && [ ! -f "$GCLOUD_SENTINEL" ]; then
  log "auth-trigger: gcloud ADC restored — queueing all gcloud-gated jobs"
  fire_daily=1; fire_calendar=1; fire_teams=1; fire_attachments=1
  fire_outlook_sync=1; fire_news=1; fire_conversation=1
  restored="$restored gcloud"
fi
if [ "$OUTLOOK_WAS_BLOCKED" = "1" ] && [ ! -f "$SENTINEL" ]; then
  log "auth-trigger: outlook auth restored — queueing outlook-gated jobs"
  fire_calendar=1; fire_attachments=1; fire_outlook_sync=1
  restored="$restored outlook"
fi
if [ "$TEAMS_WAS_BLOCKED" = "1" ] && [ ! -f "$TEAMS_SENTINEL" ]; then
  log "auth-trigger: teams auth restored — queueing teams-sync"
  fire_teams=1
  restored="$restored teams"
fi

# A sync that ended failed for want of a credential is owed a run once that
# credential probes healthy, whether or not a sentinel ever went up (2026-10-23).
# The blocks above catch only a sentinel clearing, and most gaps never latch one:
# a token expires on this host, sb-teams-sync ends 69 or 75 on its own pre-flight,
# and the run waited for the next hourly tick although the laptop's push had fixed
# it. sb-creds-arrived.path now starts this script whenever a credential file
# changes, so the owed run follows the push within a minute.
#
# The codes are the ones a missing credential ends each wrapper with: Teams 69 (an
# expired token, or its sentinel) and 75 (a renew that did not take); mail 69 (its
# sentinel, or a load owed on gcloud) and 4 (the session died mid-export). Never
# while needs_gcloud_reauth is up: both would only end 69 again, every push.
_owed() {   # _owed <unit> <codes as an ERE alternation>
  local out
  command -v systemctl >/dev/null 2>&1 || return 1
  out=$(systemctl --user show -p ActiveState -p ExecMainStatus "$1" 2>/dev/null) || return 1
  grep -qx 'ActiveState=failed' <<< "$out" && grep -qxE "ExecMainStatus=($2)" <<< "$out"
}
if [ "$fire_teams" = "0" ] && [ ! -f "$TEAMS_SENTINEL" ] && [ ! -f "$TEAMS_SUSPECT" ] \
   && [ ! -f "$GCLOUD_SENTINEL" ] && _owed sb-teams-sync.service '69|75'; then
  log "auth-trigger: teams-sync failed waiting on a credential that probes healthy now; queueing it"
  fire_teams=1
  restored="$restored teams-owed"
fi
if [ "$fire_outlook_sync" = "0" ] && [ ! -f "$SENTINEL" ] && [ ! -f "$GCLOUD_SENTINEL" ] \
   && _owed sb-outlook-sync.service '69|4'; then
  log "auth-trigger: outlook-sync failed waiting on a credential that probes healthy now; queueing it"
  fire_outlook_sync=1
  restored="$restored outlook-owed"
fi

if [ "$fire_daily$fire_calendar$fire_teams$fire_attachments$fire_outlook_sync$fire_news$fire_conversation" != "0000000" ]; then
  echo "$(ts) — === auth-watch restoration trigger ===" >> "$TRIGGERED_LOG"
  # In the order the restore starts them: the daily sync, then mail, calendar,
  # Teams, news, conversations, and the attachment pass last.
  restore=()
  [ "$fire_daily" = "1" ]        && restore+=(sb-daily-sync.sh)
  [ "$fire_outlook_sync" = "1" ] && restore+=(sb-outlook-sync.sh)
  [ "$fire_calendar" = "1" ]     && restore+=(sb-calendar-sync.sh)
  [ "$fire_teams" = "1" ]        && restore+=(sb-teams-sync.sh)
  [ "$fire_news" = "1" ]         && restore+=(sb-news-sync.sh)
  [ "$fire_conversation" = "1" ] && restore+=(sb-conversation-sync.sh)
  [ "$fire_attachments" = "1" ]  && restore+=(sb-attachment-pass.sh)
  # Without systemd-run (a Mac, or a refusal), every job starts at once, as before.
  if ! hand_off_restore "${restored# }" "${restore[@]}"; then
    for script in "${restore[@]}"; do
      trigger_job "$script" "${restored# }"
    done
  fi
fi

exit 0
