#!/bin/bash
# scripts/deploy.sh: bring the producer level with this checkout, as one reconciliation
# (issue 173). Run by the hourly pull's hook when it brought new commits, from the
# checkout; safe to run by hand at any time, and a second run changes nothing.
#
#   1. the venv, from the lock: uv sync --frozen --no-dev --inexact
#   2. each systemd wrapper whose installed copy in ~/.local/bin differs (cmp); a wrapper
#      with no installed copy has no unit yet, which is a manual step, so it is named only
#   3. the schema, once, when the store is behind the code (`brain maint migrate --check`
#      exits 3): the active sb-*.timers stopped, the running sb-* jobs let finish (up to
#      SB_DEPLOY_WAIT_SECONDS; the migration is held, and the deploy fails, if one does not),
#      `brain maint migrate`, the same timers started again whatever happened. Numbered
#      migrations only: a gated one is the owner's step, after a backup and a dry run, and
#      this script never passes --apply-gated. Jobs refuse a behind store meanwhile
#      (src/store/schema.py ensure_schema), so none migrates it under the timers.
#      On a Mac launchd is asked instead, and there are no timers to stop: a job that
#      starts meanwhile refuses the store. On any host, when the state of the jobs cannot
#      be read the migration is held and the deploy fails: no answer is not "idle".
#   4. try-restart sb-mcp, which keeps serving the code it started with.
#
# Exits non-zero when a step failed, so the pull's hook counts the repo as failed.
# Log: ~/.second-brain/logs/deploy.log, and stdout.
set -uo pipefail

PROJECT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
VENV="${UV_PROJECT_ENVIRONMENT:-$HOME/.venvs/second-brain}"
PYTHON="$VENV/bin/python"
BIN="$HOME/.local/bin"
WRAPPERS="$PROJECT/scripts/wrappers/systemd"
LOG="$HOME/.second-brain/logs/deploy.log"
WAIT_S="${SB_DEPLOY_WAIT_SECONDS:-900}"
POLL_S="${SB_DEPLOY_POLL_SECONDS:-10}"
# The always-on server is no job to wait for.
LONG_RUNNING='^sb-mcp\.service$'
LAUNCHCTL="${SB_DEPLOY_LAUNCHCTL:-/bin/launchctl}"
ON_MAC=0
[ "$(uname -s)" != Darwin ] || ON_MAC=1

mkdir -p "$(dirname "$LOG")"
say() {
  local line
  line="[$(date '+%Y-%m-%d %H:%M:%S')] $*"
  echo "$line"
  echo "$line" >> "$LOG"
}

UV="$(command -v uv || true)"
[ -n "$UV" ] || UV="$HOME/.local/bin/uv"

cd "$PROJECT" || exit 1
say "deploy $(git rev-parse --short HEAD 2>/dev/null || echo '?') from $PROJECT"

# 1. The venv.
if ! UV_PROJECT_ENVIRONMENT="$VENV" "$UV" sync --frozen --no-dev --inexact; then
  say "FAILED: uv sync --frozen; nothing else done"
  exit 1
fi
say "venv in sync with uv.lock"

# 2. The wrappers.
failed=0
for src in "$WRAPPERS"/*.sh; do
  name="$(basename "$src")"
  dest="$BIN/$name"
  if [ ! -e "$dest" ]; then
    say "wrapper $name: not installed here (no unit yet), left alone"
  elif ! cmp -s "$src" "$dest"; then
    if install -m 755 "$src" "$dest"; then
      say "wrapper $name: installed"
    else
      say "FAILED: install $name"
      failed=1
    fi
  fi
done

# 3. The schema.
# "<pid> <label>" of every sb-* daemon launchd holds, pid 0 when it is not running.
# Fails when launchd does not answer; prints nothing when it holds none.
launchd_jobs() {
  local out
  out="$("$LAUNCHCTL" print system 2>/dev/null)" || return 1
  awk '/^\tservices = \{/ {inside = 1; next}
       inside && /^\t\}/ {exit}
       inside && $3 ~ /\.sb-[A-Za-z0-9_-]+$/ {print $1, $3}' <<< "$out"
}

# The running jobs, one per line. Fails when the host cannot say, so that silence never
# passes for "idle": a Mac that names no sb-* daemon at all is no producer we can read.
running_jobs() {
  local out
  if [ "$ON_MAC" -eq 1 ]; then
    out="$(launchd_jobs)" && [ -n "$out" ] || return 1
    awk '$1 != "0" && $1 != "-" && $2 !~ /\.sb-mcp$/ {print $2}' <<< "$out"
    return 0
  fi
  out="$(systemctl --user list-units --type=service --state=active,activating,deactivating \
    --plain --no-legend 'sb-*.service' 2>/dev/null)" || return 1
  awk '{print $1}' <<< "$out" | grep -Ev "$LONG_RUNNING" || true
}

hold_migration() {
  say "FAILED: cannot read which sb-* jobs are running on this host, migration held"
  exit 1
}

# The verdict is the first line on stdout; the CLI's own log lines go to stderr, kept
# for the failure message only.
check_err="$(mktemp)"
check_out="$("$PYTHON" -m src.cli maint migrate --check 2>"$check_err")"
check_rc=$?
check_stderr="$(cat "$check_err")"
rm -f "$check_err"
say "schema: $(printf '%s\n' "$check_out" | head -1)"
if [ "$check_rc" -eq 3 ]; then
  timers=""
  if [ "$ON_MAC" -eq 0 ]; then
    timers="$(systemctl --user list-units --type=timer --state=active --plain --no-legend \
      'sb-*.timer' 2>/dev/null)" || hold_migration
    timers="$(awk '{print $1}' <<< "$timers" | tr '\n' ' ')"
  fi
  restart_timers() {
    if [ -n "${timers// /}" ]; then
      # shellcheck disable=SC2086
      systemctl --user start $timers && say "timers started: $timers"
    fi
  }
  trap restart_timers EXIT
  if [ -n "${timers// /}" ]; then
    # shellcheck disable=SC2086
    systemctl --user stop $timers
    say "timers stopped: $timers"
  fi
  waited=0
  busy="$(running_jobs)" || hold_migration
  while [ -n "$busy" ] && [ "$waited" -lt "$WAIT_S" ]; do
    sleep "$POLL_S"
    waited=$((waited + POLL_S))
    [ "$POLL_S" -gt 0 ] || waited=$((waited + 1))
    busy="$(running_jobs)" || hold_migration
  done
  if [ -n "$busy" ]; then
    say "FAILED: still running after ${WAIT_S}s, migration held: $(echo "$busy" | tr '\n' ' ')"
    exit 1
  fi
  if "$PYTHON" -m src.cli maint migrate; then
    say "schema migrated"
  else
    say "FAILED: brain maint migrate"
    exit 1
  fi
  restart_timers
  trap - EXIT
elif [ "$check_rc" -ne 0 ]; then
  say "FAILED: brain maint migrate --check exited $check_rc: $check_out $check_stderr"
  exit 1
fi

# 4. The HTTP server.
if [ "$ON_MAC" -eq 1 ]; then
  if jobs="$(launchd_jobs)"; then
    server="$(awk '$2 ~ /\.sb-mcp$/ {print $2}' <<< "$jobs")"
    # A system daemon: restarting it takes root, through a sudoers rule for this command.
    [ -z "$server" ] || sudo -n "$LAUNCHCTL" kickstart -k "system/$server" || failed=1
  else
    say "FAILED: launchd does not answer, sb-mcp not restarted"
    failed=1
  fi
elif [ -e "$HOME/.config/systemd/user/sb-mcp.service" ]; then
  systemctl --user try-restart sb-mcp.service || failed=1
fi

if [ "$failed" -ne 0 ]; then
  say "deploy finished with failures"
  exit 1
fi
say "deploy done"
