#!/usr/bin/env bash
# st-history-stop-hook.sh — capture THIS agent's transcripts at its stop, and
# refresh the scrubbed derivative for the same agent (aegis-xfmon3, sattler's
# ruling 2026-09-02 05:05Z).
#
# It is the Stop-hook face of two scripts that already exist and stay usable on
# their own; it adds identity resolution and exit-code discipline, nothing else.
#
# ⚠️ THIS HOOK MUST NEVER BE ABLE TO STOP AN AGENT FROM STOPPING.
#
# Claude Code's Stop contract reads exit 2 as a BLOCKING error — the hook's
# stderr is fed back to the model and the stop is refused. st-history-scrub.sh
# exits 2 on purpose, and correctly: 2 means "residual credential-shaped hits
# survived into the derivative, do NOT index it". That is a real finding about
# an ARCHIVE, and it must not be spelled the same way as "this agent may not
# finish its turn". So 2 is remapped to 1 here — still nonzero, still loud, no
# longer a veto on the stop path.
#
# This is the aegis-ovffp hazard in miniature: the stop event is how a lead
# learns an agent finished, and a fault on the stop path is a coordinator going
# blind. A transcript archiver is not important enough to hold a turn boundary
# open, under ANY of its failure modes.
set -uo pipefail

HERE="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"

# Identity comes from the launcher, exactly as shantytown.stop_event reads it.
# Unset is REFUSED rather than defaulted: the scripts below treat an empty
# --agent as a fleet-wide sweep, which on the stop path would be a 21s re-scrub
# of every agent's archive on somebody else's turn boundary.
AGENT="${SHANTY_AGENT:-}"
if [ -z "$AGENT" ]; then
  echo "st-history: \$SHANTY_AGENT unset — captured nothing" >&2
  exit 1
fi

[[ "$AGENT" =~ ^[a-zA-Z0-9_-]+$ ]] || { echo 'st-history: invalid agent' >&2; exit 1; }

# Archival cost grows with transcript history. The Stop budget does not.
# Detach both inherited pipes and the session: a background shell alone leaves
# stdout/stderr open, so the harness still waits until its 30s deadline.
# The worker retains the existing scoped capture + scrub + residual gate.
if [ "${1:-}" != "--worker" ]; then
  python3 - "$0" "$AGENT" <<'PY_LAUNCH'
import os
from pathlib import Path
import subprocess
import sys

raw = Path(os.environ.get("ST_HISTORY_DIR", str(Path.home() / "gt/shantytown/.shanty/history")))
try:
    raw.mkdir(parents=True, exist_ok=True)
    raw.chmod(0o700)
    # A pipe-draining supervisor bounds diagnostics while the capture runs.
    # Direct O_APPEND descriptors left worker.log growing without a limit.
    helper = Path(sys.argv[1]).resolve().with_name('history_worker.py')
    if not helper.is_file():
        raise OSError('history worker helper missing')
    subprocess.Popen([sys.executable, str(helper), str(raw), sys.argv[1]],
                     stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                     stderr=subprocess.DEVNULL, start_new_session=True,
                     close_fds=True)
except OSError as exc:
    print(f"st-history: worker launch failed: {exc}", file=sys.stderr)
    sys.exit(1)
PY_LAUNCH
  exit "$?"
fi

# One capture and one scrub per agent, never a queue of archive rescans after
# rapid stops. An overlapping launch leaves a mark and exits; the active worker
# sees the mark when it is done and runs once more, for however many stops came in
# between. Without the mark, the records of an agent's LAST stop stayed uncaptured
# when that stop overlapped: there was no next stop to pick them up.
#
# The two have SEPARATE locks because only the scrub waits for other agents. With
# one lock for both, a worker that waited there kept its own agent's later stops
# from capturing, so one stuck scrub stopped the raw archive of every agent.
RAW="${ST_HISTORY_DIR:-$HOME/gt/shantytown/.shanty/history}"
record_run() {   # <rc> [reason]
  { printf '%s\t%s\t%s\trc=%s%s\n' \
      "$(date -u +%Y-%m-%dT%H:%M:%SZ)" "$AGENT" "${SHANTY_ROLE:-?}" "$1" "${2:+$'\t'$2}" \
      >> "$RAW/hook.log" && chmod 600 "$RAW/hook.log"; } 2>/dev/null || true
}
mkdir -p "$RAW" || exit 1
exec 9> "$RAW/.stop-worker-$AGENT.lock" || { record_run 1; exit 1; }
chmod 600 "$RAW/.stop-worker-$AGENT.lock" || { record_run 1; exit 1; }
PENDING="$RAW/.stop-worker-$AGENT.pending"
SCRUB_PENDING="$RAW/.stop-scrub-$AGENT.pending"
# Seconds a scrub waits for those of other agents. MEASURED: a full scrub of a
# 2.4 GB folder takes 150 CPU seconds, about four minutes on a loaded host, and
# after a policy change every agent needs one. 1800 s is seven of those in a row.
# Less would log a healthy queue as a failure; more would only delay the notice,
# because the capture does not wait. The next stop tries again in either case.
SCRUB_WAIT="${ST_HISTORY_SCRUB_WAIT:-1800}"
# Mark first, then try the lock: in the other order the active worker could look
# for the mark and leave between the two steps.
(umask 077; : > "$PENDING") || { record_run 1; exit 1; }

# ⚠️ STDOUT BELONGS TO THE HARNESS ON A STOP HOOK — SEND THE CHILDREN TO STDERR.
#
# Both scripts below print a human summary on stdout when run by hand
# ("captured=1 skipped_unchanged=18 bytes=5831700 agent=ian ...", "scrubbed 1
# file(s) ..."). That is right for a terminal and WRONG here: codex parses a Stop
# hook's stdout as JSON, so 405 bytes of plain text is a FAILED hook —
#   "• Stop hook (failed)  error: hook returned invalid stop hook JSON output"
# — on every codex stop, while the hook itself exits 0 and logs rc=0 (aegis-6ab8hd).
#
# MEASURED, codex-cli 0.152.1, scripts/probe-codex-stop-stdout.sh, two arms:
#   silent hooks (0 bytes)      -> "hook: Stop Completed"
#   one hook printing plain text-> "hook: Stop Failed"
# So it is NOT that codex rejects empty stdout — the first hypothesis, and the
# expensive one, because it points at shantytown.stop_event (which correctly
# writes zero bytes on the ordinary path) instead of at this hook.
#
# The diagnostics are not lost, they are re-routed: stderr is what a human sees
# when running the hook by hand, and it is what both harnesses surface on a
# failure. Claude Code discards a non-blocking Stop hook's stdout, so nothing
# depended on these lines being there.
#
# WHY THIS IS LOUD RATHER THAN A ONE-CHARACTER FIX. The failure is silent in the
# only place anyone looks: hook.log records rc=0 (the hook DID succeed — the
# capture happened), the stop event is persisted, and the agent stops. The only
# symptom is a red line in a pane, and it is buried whenever a later hook in the
# group blocks. It was visible for ~16h before anyone read a pane at the one
# moment — an empty haul — when nothing followed it to push it off screen.
#
# NO CHILD INHERITS AN AGENT LOCK (7 and 9 are closed for each). When a worker
# shell was killed, its waiting `flock` lived on with the lock: every later stop
# saw an active worker, left its mark for nobody and was lost.
capture_once() {
  local phase_start=$SECONDS run=0
  "$HERE/st-history-capture.sh" --agent "$AGENT" >&2 9>&- || run=$?
  echo "st-history: agent=$AGENT phase=capture seconds=$((SECONDS-phase_start)) rc=$run" >&2
  if [ "$run" -eq 0 ]; then
    (umask 077; : > "$SCRUB_PENDING") || run=1
  fi
  [ "$run" -eq 0 ] || { rc=1; record_run 1; }
}

# ONE SCRUB AT A TIME PER HOST. Six stops ran six scrubs at once, and a policy
# change makes every agent's next one a full scrub. The kernel drops the lock with
# the last process that holds it, so a killed holder cannot block. A holder that is
# alive but stuck can, so the wait has a limit and its end is a logged failure.
# The scrub does inherit 8: if this shell is killed, the lock lasts as long as it.
scrub_once() {
  local phase_start=$SECONDS run=0 reason="" waited
  if (umask 077; : >> "$RAW/.scrub.lock") && exec 8< "$RAW/.scrub.lock"; then
    flock -w "$SCRUB_WAIT" -E 200 8 7>&- 9>&- || run=$?
  else
    run=1
  fi
  waited=$((SECONDS-phase_start))
  if [ "$run" -eq 0 ]; then
    echo "st-history: agent=$AGENT phase=scrub-wait seconds=$waited" >&2
    phase_start=$SECONDS
    # Stops during the wait have captured already, so this scrub covers them.
    if rm -f -- "$SCRUB_PENDING"; then
      "$HERE/st-history-scrub.sh" --agent "$AGENT" >&2 7>&- 9>&- || run=$?
    else
      run=1
    fi
    echo "st-history: agent=$AGENT phase=scrub seconds=$((SECONDS-phase_start)) rc=$run" >&2
  elif [ "$run" -eq 200 ]; then
    reason="not scrubbed: another scrub held .scrub.lock for the whole wait of ${waited}s"
    echo "st-history: agent=$AGENT $reason; the next stop tries again" >&2
  else
    echo "st-history: scrub lock failed for $AGENT" >&2
  fi
  exec 8<&-

  # The remap. See the warning above — 2 is Claude Code's blocking code and this
  # hook has no business using it.
  [ "$run" -eq 0 ] || { run=1; rc=1; }

  # A RUN LOG, and it is not test scaffolding — it is the only thing that can tell
  # "the hook is live" from "the */30 timer is quietly covering for it". Both
  # produce archive entries; only the hook writes here. That distinction is the
  # precondition for retiring the timer at all: without it, removing the timer and
  # watching captures continue would prove nothing, because a working timer and a
  # working hook leave the same archive behind.
  #
  # Failure to log is never allowed to change the hook's verdict — an unwritable
  # log is not a reason to disturb a stop.
  record_run "$run" "$reason"
}

take() {   # <fd>: false when another worker of this agent holds it
  # Use an explicit conflict code outside flock's sysexits error range. Missing
  # flock (127), I/O failures and usage errors are failures, not active workers.
  local lock_rc=0
  flock -n -E 200 "$1" || lock_rc=$?
  [ "$lock_rc" -ne 200 ] || return 1
  [ "$lock_rc" -ne 0 ] || return 0
  echo "st-history: worker lock failed for $AGENT (flock rc=$lock_rc)" >&2
  record_run 1
  exit 1
}

# Both loops unlock BEFORE they look for a mark: a stop that marks after the look
# then finds the lock free and does the run itself. A mark that cannot be removed
# would repeat a loop for ever, so that ends the worker.
rc=0
while :; do
  if ! take 9; then
    echo "st-history: capture already active for $AGENT; it will run once more" >&2
    break
  fi
  rm -f -- "$PENDING" || { record_run 1; exit 1; }
  capture_once
  flock -u 9 || exit 1
  [ -e "$PENDING" ] || break
done

while [ -e "$SCRUB_PENDING" ]; do
  exec 7> "$RAW/.stop-scrub-$AGENT.lock" || { record_run 1; exit 1; }
  chmod 600 "$RAW/.stop-scrub-$AGENT.lock" || { record_run 1; exit 1; }
  if ! take 7; then
    echo "st-history: scrub already active for $AGENT; it will cover this stop" >&2
    break
  fi
  rm -f -- "$SCRUB_PENDING" || { record_run 1; exit 1; }
  scrub_once
  flock -u 7 || exit 1
done
exit "$rc"
