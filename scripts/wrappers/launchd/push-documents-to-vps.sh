#!/bin/zsh
# Push the documents changed in the National OneDrive tree to the producer's document inbox.
# Runs every 6h via LaunchAgent com.plessas.document-push-vps (2026-11-11).
#
# It replaces the mirror retired on 2026-10-07 (sync-documents-to-vps.sh, plus the
# producer's scheduled scan of the copy), which ingested a file saved from mail as a
# second document beside its attachment. Two things are different now:
#   - only the files changed since the last successful push go, into
#     ~/.second-brain/doc-inbox/National/ on the producer, with their path under National;
#     nothing is mirrored and nothing is kept there once read;
#   - the producer's nightly sb-attachment-pass reads the inbox with
#     `reverse-ingest --remove-ingested --no-summary`, and ingest_document skips a file
#     whose bytes a mail attachment already holds (attachments.sha256).
#
# The first run (no stamp) takes the files changed since SB_DOCS_SINCE, by default the
# day the mirror was retired. The stamp is the mark taken at the START of the last
# successful run, so a file saved during a run goes next time. Additive: nothing is
# deleted on either side by this script.
#
# Since the stamp, "changed" means a newer mtime OR a newer status-change time (ctime): a
# file copied or synced in keeping its original date has an old mtime, and was never
# pushed while the scan read mtime alone. The ctime moves on a chmod or an xattr too, so
# each candidate is checked against a manifest of what went (path -> size:mtime,
# NUL-separated, document-push.manifest), written only after rsync succeeded: a file
# already sent unchanged is not sent again. The first run (no stamp) reads mtime alone.
#
# rsync keeps an interrupted file in .rsync-partial/ inside the inbox (--partial-dir) and
# writes each file under a hidden temporary name; reverse-ingest skips hidden paths
# (src/ingest/reverse_scan.py scan_roots), so a half-sent file is never ingested.
#
# Two lessons kept from the retired mirror:
#   - launchd children cannot read a dataless OneDrive placeholder (EDEADLK) unless the
#     process opts in to materialising it; the re-exec below sets that io-policy once,
#     and every child inherits it. Fails open, logged.
#   - the LaunchAgent runs /bin/zsh because zsh holds Full Disk Access here and bash
#     does not; a denied enumeration looks like an empty tree, so it is checked.

set -uo pipefail
umask 077
export PATH="$HOME/.local/bin:/opt/homebrew/bin:/usr/local/bin:/usr/bin:/bin:$PATH"

if [ -z "${DOCPUSH_MATERIALIZE_ON:-}" ]; then
  if /usr/bin/python3 -c 'import ctypes; ctypes.CDLL("/usr/lib/libSystem.B.dylib")' 2>/dev/null; then
    export DOCPUSH_MATERIALIZE_ON=pending
    exec /usr/bin/python3 -c 'import ctypes, os, sys
libc = ctypes.CDLL("/usr/lib/libSystem.B.dylib", use_errno=True)
# setiopolicy_np(IOPOL_TYPE_VFS_MATERIALIZE_DATALESS_FILES=3, IOPOL_SCOPE_PROCESS=0,
#                IOPOL_MATERIALIZE_DATALESS_FILES_ON=2), from sys/resource.h.
os.environ["DOCPUSH_MATERIALIZE_ON"] = "1" if libc.setiopolicy_np(3, 0, 2) == 0 else "failed"
os.execv(sys.argv[1], sys.argv[1:])' /bin/zsh "$0" "$@"
  fi
  export DOCPUSH_MATERIALIZE_ON=unavailable
fi

VPS="${SB_DOCS_VPS:-mini}"  # wave 6: the VPS is a hop; nothing is pushed there
# Overridable so a test can stand in for the transport by name (a stub on PATH is not
# enough: the PATH line above puts Homebrew and /usr/bin first).
SSH="${SB_DOCS_SSH:-ssh}"
# Homebrew rsync by name: the system openrsync failed deltas past 4 GiB on this Mac.
RSYNC="${SB_DOCS_RSYNC:-/opt/homebrew/bin/rsync}"
SRC="${SB_DOCS_ROOT:-$HOME/Library/CloudStorage/OneDrive-Personal/Documents/National}"
SINCE="${SB_DOCS_SINCE:-202610070000}"
LOG="${SB_DOCS_LOG:-$HOME/Library/Logs/document-push-vps.log}"
STATE="${SB_DOCS_STATE:-$HOME/.second-brain}"
STAMP="$STATE/document-push.stamp"
FAIL="$STATE/document-push.fail"
REMOTE_DIR=".second-brain/doc-inbox/National"
SSH_OPTS=(-o ConnectTimeout=10 -o BatchMode=yes)
# Not $TMPDIR: launchd does not always set it, which left the lock in /tmp, where any
# local user can create it first and hold this job off, and an interactive run and a
# launchd run then used different locks (security audit 2026-11-01).
LOCK_ROOT="$STATE/locks"
mkdir -p "$LOCK_ROOT" && chmod 700 "$LOCK_ROOT"
LOCK="$LOCK_ROOT/document-push-vps.lock"

mkdir -p "$STATE" "$(dirname "$LOG")"
log() { echo "[doc-push] $(date '+%Y-%m-%d %H:%M:%S') $*" >>"$LOG"; }

case "${DOCPUSH_MATERIALIZE_ON:-}" in
  failed) log "WARN: setiopolicy_np refused; dataless placeholders will fail with EDEADLK" ;;
  unavailable) log "WARN: no usable /usr/bin/python3; dataless placeholders will fail with EDEADLK" ;;
esac

if ! mkdir "$LOCK" 2>/dev/null; then
  pid=$(cat "$LOCK/pid" 2>/dev/null || echo "")
  if [ -n "$pid" ] && kill -0 "$pid" 2>/dev/null; then
    log "already running (pid $pid), skipping"
    exit 0
  fi
  rm -rf "$LOCK"
  mkdir "$LOCK" 2>/dev/null || exit 0
fi
echo $$ >"$LOCK/pid"
WORK=$(mktemp -d)
trap 'rm -rf "$LOCK" "$WORK"' EXIT INT TERM

# A laptop off the network is this job's normal state: skip quietly, and write the failure
# marker only once the last push is 24h old or after 4 unreachable runs (4 x 6h).
# ---- UNREACHABLE-GATE-BEGIN ----
UNREACHABLE_RUNS_FILE="$STATE/document-push.unreachable-runs"
UNREACHABLE_MAX_RUNS=4
UNREACHABLE_MAX_AGE=86400

unreachable_verdict() {
  local runs last_ok since=-1 ago reason
  runs=$(cat "$UNREACHABLE_RUNS_FILE" 2>/dev/null)
  case "$runs" in '' | *[!0-9]*) runs=0 ;; esac
  runs=$((runs + 1))
  printf '%s\n' "$runs" >"$UNREACHABLE_RUNS_FILE"
  last_ok=$(/usr/bin/stat -f %m "$STAMP" 2>/dev/null)
  [ -n "$last_ok" ] && since=$(($(date +%s) - last_ok))
  if [ "$runs" -lt "$UNREACHABLE_MAX_RUNS" ] && [ "$since" -lt "$UNREACHABLE_MAX_AGE" ]; then
    log "producer unreachable: skipping ($runs consecutive; pages at $UNREACHABLE_MAX_RUNS, or 24h after the last successful push)"
    return 0
  fi
  if [ "$since" -ge 0 ]; then ago="$((since / 3600))h ago"; else ago="never recorded here"; fi
  reason="unreachable: ssh to $VPS failed on $runs consecutive runs, last successful push $ago"
  printf '%s\n%s\n' "$(date -u '+%Y-%m-%dT%H:%M:%S+00:00')" "$reason" >"$FAIL"
  log "producer unreachable: $reason; failure marker written"
  return 1
}
# ---- UNREACHABLE-GATE-END ----
if ! "$SSH" "${SSH_OPTS[@]}" "$VPS" true 2>/dev/null; then
  unreachable_verdict
  exit $?
fi
rm -f "$UNREACHABLE_RUNS_FILE"

now=$(date -u '+%Y-%m-%dT%H:%M:%S+00:00')
# Reasons are fixed strings plus numbers: they go inside single quotes on the producer.
fail() {
  printf '%s\n%s\n' "$now" "$1" >"$FAIL"
  "$SSH" "${SSH_OPTS[@]}" "$VPS" \
    "umask 077; mkdir -p ~/.second-brain && printf '%s\n%s\n' '$now' '$1' > ~/.second-brain/document-push.fail" 2>>"$LOG" ||
    log "WARN: failure marker write to the producer failed"
  log "FAIL: $1; failure marker written"
  exit 1
}

[ -d "$SRC" ] || fail "MISSING local root National"
ls "$SRC" >/dev/null 2>&1 || fail "DENIED reading National (grant Full Disk Access to /bin/zsh)"

# The mark for the next run, taken before the scan.
MARK="$WORK/mark"
touch "$MARK"
REF="$STAMP"
CHANGED=(-newer "$REF" -o -cnewer "$REF")
if [ ! -f "$REF" ]; then
  REF="$WORK/since"
  touch -t "$SINCE" "$REF" || fail "bad SB_DOCS_SINCE"
  CHANGED=(-newer "$REF")
fi

# The extensions reverse-ingest reads; Office lock files, temp files and hidden files never.
LIST="$WORK/files"
(cd "$SRC" && find . -type f \( "${CHANGED[@]}" \) \
  \( -iname '*.pdf' -o -iname '*.pptx' -o -iname '*.xlsx' -o -iname '*.docx' \
  -o -iname '*.md' -o -iname '*.txt' \) \
  ! -name '~$*' ! -name '.*' ! -name '*.tmp' ! -path '*/.git/*' -print0) >"$LIST" ||
  fail "scan of National failed"

# Leave out a candidate the manifest says went already with this size and mtime.
MANIFEST="$STATE/document-push.manifest"
zmodload -F zsh/stat b:zstat || fail "zsh/stat unavailable"
typeset -A sent going st
if [ -s "$MANIFEST" ]; then
  while IFS= read -r -d '' k && IFS= read -r -d '' v; do sent[$k]=$v; done <"$MANIFEST"
fi
SEND="$WORK/send"
: >"$SEND"
while IFS= read -r -d '' f; do
  zstat -H st -- "$SRC/$f" 2>/dev/null || continue
  sig="$st[size]:$st[mtime]"
  [ "${sent[$f]-}" = "$sig" ] && continue
  going[$f]=$sig
  print -rN -- "$f" >>"$SEND"
done <"$LIST"
count=${#going}

if [ "$count" -gt 0 ]; then
  "$SSH" "${SSH_OPTS[@]}" "$VPS" "umask 077; mkdir -p ~/$REMOTE_DIR" 2>>"$LOG" ||
    fail "could not create the inbox on the producer"
  out=$("$RSYNC" -rt --from0 --files-from="$SEND" --partial-dir=.rsync-partial \
    --chmod=Du=rwx,Fu=rw -e "$SSH ${SSH_OPTS[*]}" "$SRC/" "$VPS:$REMOTE_DIR/" 2>&1)
  rc=$?
  if [ "$rc" -ne 0 ]; then
    log "rsync failed (rc=$rc): $(printf '%s\n' "$out" | grep -iE 'rsync|error|failed' | head -5 | tr '\n' ' ')"
    fail "rsync failed with rc $rc for $count files"
  fi
  sent+=("${(@kv)going}")
  for k v in "${(@kv)sent}"; do print -rN -- "$k" "$v"; done >"$MANIFEST.tmp" &&
    mv "$MANIFEST.tmp" "$MANIFEST" || log "WARN: manifest write failed; these files may go again"
fi

# Success: the mark becomes the stamp, on both hosts the stamp says when.
mv "$MARK" "$STAMP"
rm -f "$FAIL"
"$SSH" "${SSH_OPTS[@]}" "$VPS" \
  "mkdir -p ~/.second-brain && printf '%s\n' '$now' > ~/.second-brain/document-push.stamp && rm -f ~/.second-brain/document-push.fail" 2>>"$LOG" ||
  log "WARN: stamp write to the producer failed"
log "pushed $count file(s) to the document inbox"
exit 0
