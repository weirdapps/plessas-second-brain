#!/bin/bash
# Hourly Outlook ingest — launchd surface for com.plessas.second-brain.sync.
#
# Lives at ~/.local/bin/ (legacy from the OneDrive era when launchd-spawned
# bash couldn't read CloudStorage paths via TCC). Source is now local at
# ~/SourceCode/plessas-second-brain so the constraint no longer applies.
#
# Notification logic lives here (not in scripts/outlook-sync.sh) so it fires
# even when the upstream sync script is unreachable.

set -uo pipefail

PROJECT="$HOME/SourceCode/plessas-second-brain"
PYTHON="$HOME/.venvs/second-brain/bin/python"
# The data home as src/config.py resolves it: BRAIN_DATA_DIR, else the repo's.
DATA_DIR="${BRAIN_DATA_DIR:-$PROJECT/data}"
DB="$DATA_DIR/brain.db"
SENTINEL="$HOME/.second-brain/needs_reauth"
STATE="$HOME/.second-brain/outlook_sync_wrapper.json"
LOG_DIR="$HOME/.second-brain/logs"
LOG="$LOG_DIR/outlook-sync.log"
NOTIFY_THRESHOLD=3

mkdir -p "$LOG_DIR" "$(dirname "$STATE")"
# fnm 'default' alias (not a pinned version) so the path follows node upgrades and
# never goes stale — outlook-cli lives under the default node's bin, on Mac and VPS.
export PATH="$PATH:$HOME/.local/share/fnm/aliases/default/bin"

ts() { date '+%Y-%m-%d %H:%M:%S'; }

read_failures() {
  [ -f "$STATE" ] || { echo 0; return; }
  /usr/bin/jq -r '.consecutive_failures // 0' "$STATE" 2>/dev/null || echo 0
}

write_state() {
  printf '{"consecutive_failures": %d, "last_run_at": "%s", "last_status": "%s"}\n' \
    "$1" "$(ts)" "$2" > "$STATE"
}

notify() {
  /usr/bin/osascript -e "display notification \"\" with title \"$1\" sound name \"Basso\"" 2>/dev/null || true
  command -v terminal-notifier >/dev/null 2>&1 && \
    terminal-notifier -title "$1" -message " " -sound Basso 2>/dev/null || true
}

# Whether this run reads mail through the Graph CLI, so the outlook-cli sentinel does
# not stop it. Under SB_MAIL_BACKEND=auto or graph the Graph CLI answers every call
# the passes below make (src/export/outlook_cli.py) and outlook-cli is at most the
# per-call fallback; shadow and outlook-cli read through outlook-cli. The CLI must
# also be signed in: `status` exits 0 then, and 2 when it wants a login.
graph_reads_mail() {
  local backend cli="${GRAPH_CLI_PATH:-}"
  backend=$(printf '%s' "${SB_MAIL_BACKEND:-}" | tr '[:upper:]' '[:lower:]' | tr -d '[:space:]')
  case "$backend" in auto|graph) ;; *) return 1 ;; esac
  [ -n "$cli" ] && [ -x "$cli" ] || return 1
  if command -v timeout >/dev/null 2>&1; then
    timeout 60 "$cli" status --json >/dev/null 2>&1
  else
    "$cli" status --json >/dev/null 2>&1
  fi
}

# Self-heal: ensure auth is valid. auth-watch handles silent renewal when
# possible and only sets the sentinel when interactive login is truly required.
if [ -x "$HOME/.local/bin/sb-auth-watch.sh" ]; then
  "$HOME/.local/bin/sb-auth-watch.sh" >> "$LOG" 2>&1 || true
fi
# The sentinel says outlook-cli is signed out. That stops the run only when the run
# reads through outlook-cli: until 2026-12-14 it also stopped a run whose primary
# backend, the Graph CLI, was signed in and answering. Such a run now goes on with
# no fallback; a call the Graph CLI cannot answer fails with outlook-cli's own
# code (4), which is the honest result. sb-auth-watch still owns the sentinel.
if [ -f "$SENTINEL" ] && graph_reads_mail; then
  echo "$(ts) — reauth sentinel present; continuing on the Graph CLI, no outlook-cli fallback" >> "$LOG"
elif [ -f "$SENTINEL" ]; then
  echo "$(ts) — skip (reauth sentinel present after auth-watch)" >> "$LOG"
  # exit 75 (EX_TEMPFAIL), not 0, for the reason sb-teams-sync.sh records at its
  # own sentinel branch. Exiting 0 made systemd log SUCCESS for a sync that never
  # ran, fired OnSuccess=hc-success@ and pinged the dead-man's switch green.
  # On 2026-09-02 that hid a 24-hour outage: the session died at 13:19, this
  # branch reported success every hour until 12:32 the next day, and Inbox,
  # Archive, Sent, calendar and curate-docs (all gated on this same file) were
  # frozen the whole time while every unit read green. Only a human asking how
  # fresh the database was surfaced it.
  # The sentinel clears only on a successful auth-watch renew or an interactive
  # `outlook-cli login`, so the honest signal while it is latched is RED.
  #
  # 69 (EX_UNAVAILABLE) rather than 75 (EX_TEMPFAIL), for the reason
  # sb-teams-sync.sh now records at its own sentinel branch, and this unit is
  # the more exposed of the two: retry.conf here carries Restart=on-failure with
  # StartLimitBurst=2 in a 30min window, and this branch exits in under a
  # second, so TWO of them spend the whole budget in about ninety seconds. Every
  # start requested inside the rest of that window is then refused with "Start
  # request repeated too quickly" -- including the one sb-auth-watch issues the
  # moment it renews the session, which is precisely the start that matters.
  # This unit fires seventeen times a day, so it meets the window far more often
  # than teams-sync does.
  #
  # A restart could never have helped here either: the sentinel is owned by
  # sb-auth-watch, whose timer is 4-hourly, so nothing ninety seconds from now
  # changes this branch's answer.
  #
  # RestartPreventExitStatus=69 in retry.conf is the other half. The unit still
  # goes failed and still fires OnFailure, so this stays RED; what stops is the
  # pointless restart that eats the budget a real transient failure needs. 75
  # keeps its meaning and its retry everywhere else in this script.
  exit 69
fi

cd "$PROJECT"

# Four passes — separate cursors per folder so none blocks the others:
#   1. Inbox   — fresh arrivals
#   2. Archive — direct-Archive arrivals + server-side rules
#   3. Sent Items — authoritative record of outbound mail. External replies sent
#      without self-CC never land in Inbox→Archive, so they were previously missed
#      entirely; Sent also carries the commitments the user makes.
#   4. Reconcile — list current Inbox via outlook-cli; any DB row still
#      labelled 'Inbox' but no longer there has been moved (assume → Archive,
#      matches /triage-inbox flow). Without this, mailbox_name goes stale
#      forever the moment the user triages. Deleted Items and Junk are listed
#      too (one call each): stored mail found there is recorded where it is
#      (sync_metadata mail_location:<message_id>), not relabelled Archive.
overall_rc=0
# The first auth failure (4, re-authenticate) sticks. Any other non-zero code
# replaces the one before it. The reconcile runs last, so its code used to
# become the unit's exit status even after an export pass had reported a dead
# session, and the unit then exited 2 for an auth loss.
note_rc() {
  [ "$1" -eq 0 ] && return 0
  [ "$overall_rc" -eq 4 ] && return 0
  overall_rc=$1
}

echo "$(ts) — start folder=Inbox" >> "$LOG"
"$PYTHON" -m src.export.outlook_export \
  --mode hourly --concurrency 2 \
  --folder Inbox --state-path "$DATA_DIR/state/outlook_sync.json" >> "$LOG" 2>&1
rc1=$?
note_rc "$rc1"

echo "$(ts) — start folder=Archive" >> "$LOG"
"$PYTHON" -m src.export.outlook_export \
  --mode hourly --concurrency 2 --bootstrap \
  --folder Archive --state-path "$DATA_DIR/state/outlook_sync_archive.json" >> "$LOG" 2>&1
rc2=$?
note_rc "$rc2"

echo "$(ts) — start folder=Sent Items" >> "$LOG"
"$PYTHON" -m src.export.outlook_export \
  --mode hourly --concurrency 2 --bootstrap \
  --folder "Sent Items" --state-path "$DATA_DIR/state/outlook_sync_sent.json" >> "$LOG" 2>&1
rc_sent=$?
note_rc "$rc_sent"

echo "$(ts) — start reconcile (Inbox moves, Deleted Items, Junk)" >> "$LOG"
"$PYTHON" -m src.export.inbox_reconcile >> "$LOG" 2>&1
rc3=$?
note_rc "$rc3"

# 4. Drain staged batches into the DB (extract + load) every hour.
#    The three passes above only *stage* bodies to data/staging; loading used to
#    happen only in the 07:00 daily + 12:00 noon batch runs, so mail arriving
#    after midday sat unloaded → "Emails STALE" by evening. sync stages no mail
#    itself (--skip-export is kept and ignored): it extracts the staged bodies
#    and loads them. The load rc is
#    logged but deliberately NOT folded into overall_rc — export health (Outlook
#    reachable) drives the wrapper's failure notifications; load has the
#    daily/noon batch runs plus the 23:55 health-check backstop behind it.
# Guards:
#   - needs_gcloud_reauth: extraction needs Vertex ADC; skip until auth-watch clears it.
#   - pgrep: at 07:00/12:00 a daily/noon load is already running (and a long prior
#     hourly load could still be going) — defer rather than double-extract or
#     fight for the DB lock.
#   - A load skipped on the sentinel makes the unit red (69) once the exports were
#     fine. It used to leave it green, which was true while the daily and noon runs
#     were the loaders; the hourly load is the main loader now, and on 2026-10-20,
#     with the credential dead for 9.6 hours, the runs that staged mail and loaded
#     none of it read green. A load skipped
#     for another sync stays green: that sync drains the same staging. An export
#     failure keeps its own code, which says more than this.
rc4=0
load_owed=0
if [ -f "$HOME/.second-brain/needs_gcloud_reauth" ]; then
  echo "$(ts) — load skipped (needs_gcloud_reauth sentinel)" >> "$LOG"
  load_owed=1
elif pgrep -f "src\.cli sync" >/dev/null 2>&1; then
  echo "$(ts) — load skipped (another sync already running)" >> "$LOG"
else
  echo "$(ts) — start load (sync --skip-export)" >> "$LOG"
  "$PYTHON" -m src.cli sync --engine claude --workers 8 --skip-export >> "$LOG" 2>&1
  rc4=$?
  # Retry once on DB-lock contention (mirrors sb-daily-sync.sh).
  if [ "$rc4" -ne 0 ] && tail -20 "$LOG" | grep -qi "database is locked"; then
    echo "$(ts) — load retry after database-lock" >> "$LOG"
    sleep 10
    "$PYTHON" -c "import sqlite3,sys; c=sqlite3.connect(sys.argv[1]); c.execute('PRAGMA wal_checkpoint(TRUNCATE)'); c.close()" "$DB" 2>/dev/null || true
    "$PYTHON" -m src.cli sync --engine claude --workers 8 --skip-export >> "$LOG" 2>&1
    rc4=$?
  fi
  echo "$(ts) — load done (rc=$rc4)" >> "$LOG"
fi

# Files are inputs, never stored: delete the attachment files whose content the load above
# stored. Report-only until data/state/sweep-policy.json turns deletion on
# (src/store/file_sweep.py). A failure is logged and not folded into rc: the health check's
# "Files on disk" row catches a sweep that stops working.
echo "$(ts) - start file sweep" >> "$LOG"
"$PYTHON" -m src.cli sweep-files --policy >> "$LOG" 2>&1
rc_sweep=$?
echo "$(ts) - file sweep done (rc=$rc_sweep)" >> "$LOG"

rc=$overall_rc
if [ "$rc" -eq 0 ] && [ "$load_owed" -eq 1 ]; then
  rc=69
fi

failures=$(read_failures)
if [ "$rc" -eq 0 ]; then
  write_state 0 ok
  echo "$(ts) — ok (Inbox + Archive + Sent + reconcile)" >> "$LOG"
else
  failures=$((failures + 1))
  write_state "$failures" "fail rc=$rc"
  echo "$(ts) — fail rc=$rc (inbox=$rc1 archive=$rc2 sent=$rc_sent reconcile=$rc3) consecutive=$failures" >> "$LOG"
  if [ "$failures" -ge "$NOTIFY_THRESHOLD" ]; then
    notify "second-brain: $failures sync failures (rc=$rc)"
  fi
fi

exit "$rc"
