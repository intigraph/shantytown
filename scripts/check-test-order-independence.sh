#!/usr/bin/env bash
# Detect ORDER DEPENDENCE in the test suite, in both directions.
#
# WHY (aegis-rig9vu). The suite's pass/fail was found to depend on which tests
# ran before it, both ways: tests that FAIL alone and PASS in the full run, and
# tests that PASS alone and FAIL in it. That makes a red suite unattributable
# -- you cannot tell your diff from the house's -- and, the worse half, makes a
# GREEN suite not evidence either, because the full run can conceal a test that
# is genuinely broken when run on its own.
#
# Four full-suite runs once produced four different failure sets, with the
# "extra" failure moving between four unrelated files. Nobody could name the
# shared state, and by the time anyone went looking it no longer reproduced.
# This is the instrument that would have caught it while it was live: it does
# not need the cause to be guessable, only for the two runs to disagree.
#
# WHAT IT DOES
#   run W   the whole suite in ONE process       -> set of failing test ids
#   run A   every test file ALONE, own process   -> set of failing test ids
#   diff    the two sets and name every test that disagrees
#   confirm re-measure each disagreement before naming it (see below)
#
#   HIDDEN   fails alone, passes whole -> a real failure the suite CONCEALS
#   INDUCED  passes alone, fails whole -> pollution from an earlier test
#   FLAKY    disagreed, but is not stable within a mode either
#
# This is deliberately NOT a fix by pinning the order. Pinning makes the suite
# reproducible and leaves it order-dependent; the point is to find the coupling
# and say which test carries it.
#
# USAGE   check-test-order-independence.sh [--selftest]
#
# EXIT  0 order-independent (the two runs agree)
#       1 ORDER DEPENDENCE or FLAKINESS FOUND (tests named on stdout)
#       2 CANNOT TELL -- a run did not produce a usable result
#
# 2 is kept distinct from 1 on purpose: "the instrument could not see" and
# "the instrument saw nothing" are different answers, and collapsing them is
# how a broken check reports green.
set -uo pipefail

PYTEST=${PYTEST:-"python3 -m pytest --timeout=120 --timeout-method=thread"}
# Overridable so --selftest can point the same logic at a synthetic suite.
# Without this the disagreement paths below would never execute anywhere, and a
# detector whose finding path has never run is not evidence of anything.
ROOT=${ORDERCHECK_ROOT:-"$(cd "$(dirname "$0")/.." && pwd)"}
TESTS=${ORDERCHECK_TESTS:-tests}
# Each file retains its own interpreter; cap fan-out independently of xdist.
JOBS=${ORDERCHECK_JOBS:-4}
PHASE=${ORDERCHECK_PHASE:-all}
SHARDS=${ORDERCHECK_SHARDS:-1}
SHARD=${ORDERCHECK_SHARD:-0}
case "$PHASE" in all|whole|alone|compare) ;; *) echo "CANNOT TELL: invalid phase" >&2; exit 2;; esac
if ! [[ "$SHARDS" =~ ^[1-9][0-9]*$ && "$SHARD" =~ ^[0-9]+$ ]] || ((SHARD >= SHARDS)); then
    echo "CANNOT TELL: invalid shard coordinates" >&2; exit 2
fi
if ! [[ "$JOBS" =~ ^[1-9][0-9]*$ ]]; then
    echo "CANNOT TELL: ORDERCHECK_JOBS must be a positive integer." >&2
    exit 2
fi

# ---------------------------------------------------------------- selftest --
if [ "${1:-}" = "--selftest" ]; then
    tmp=$(mktemp -d); trap 'rm -rf "$tmp"' EXIT
    # A module the synthetic tests share, so "state left by an earlier test"
    # is modelled the way it really happens: at IMPORT time, which is what
    # makes it visible in a whole run and invisible when a file runs alone.
    cat > "$tmp/helper_state.py" <<'PY'
TOUCHED = []
BROKEN = False
PY
    # HIDDEN: passes only because another module's import ran first.
    cat > "$tmp/test_a_setter.py" <<'PY'
import helper_state
helper_state.TOUCHED.append(1)
def test_setter_itself_is_fine(): assert True
PY
    cat > "$tmp/test_b_dependent.py" <<'PY'
import helper_state
def test_needs_the_setter(): assert helper_state.TOUCHED, "no earlier import"
PY
    # INDUCED: broken only because another module's import ran first.
    cat > "$tmp/test_c_polluter.py" <<'PY'
import helper_state
helper_state.BROKEN = True
def test_polluter_itself_is_fine(): assert True
PY
    cat > "$tmp/test_d_victim.py" <<'PY'
import helper_state
def test_clean_state(): assert not helper_state.BROKEN, "polluted"
PY
    # FLAKY: alternates on a counter, so three consecutive runs are never all
    # the same -- a random one could land PPP and be misreported as stable.
    cat > "$tmp/test_e_flaky.py" <<'PY'
import pathlib
def test_alternates():
    c = pathlib.Path(__file__).parent / ".counter"
    n = int(c.read_text()) if c.exists() else 0
    c.write_text(str(n + 1))
    assert n % 2 == 0, "odd invocation"
PY
    cat > "$tmp/test_g_clean.py" <<'PY'
def test_always_passes(): assert True
PY
    if [ "${ORDERCHECK_SELFTEST_SPLIT:-0}" = 1 ]; then
        mkdir "$tmp/results"
        split_check() {
            local phase shard
            for phase in whole alone compare; do
                if [ "$phase" = alone ]; then
                    for shard in 0 1; do
                        ORDERCHECK_ROOT="$tmp" ORDERCHECK_TESTS=. ORDERCHECK_PHASE=alone ORDERCHECK_SHARDS=2 ORDERCHECK_SHARD="$shard" ORDERCHECK_OUTDIR="$tmp/results" "$0" || return $?
                    done
                else
                    ORDERCHECK_ROOT="$tmp" ORDERCHECK_TESTS=. ORDERCHECK_PHASE="$phase" ORDERCHECK_SHARDS=2 ORDERCHECK_OUTDIR="$tmp/results" "$0" || return $?
                fi
            done
        }
        out=$(split_check 2>&1); rc=$?
    else
        out=$(ORDERCHECK_ROOT="$tmp" ORDERCHECK_TESTS=. "$0" 2>&1); rc=$?
    fi
    fail=0
    chk() { if printf '%s' "$out" | grep -q "$1"; then echo "  ok   $2"
            else echo "  FAIL $2"; fail=1; fi; }
    echo "$out" | sed 's/^/    | /'
    echo "selftest assertions:"
    chk "test_needs_the_setter confirmation 3" "confirms the third isolated failure"
    chk "failure trace: confirming whole suite" "replays the suite for stable disagreements"
    chk "HIDDEN"                      "reports HIDDEN"
    chk "test_b_dependent.py::test_needs_the_setter"  "names the hidden test"
    chk "INDUCED"                     "reports INDUCED"
    chk "test_d_victim.py::test_clean_state"          "names the induced test"
    chk "FLAKY"                       "reports FLAKY"
    chk "odd invocation"               "preserves the failing assertion"
    chk "test_e_flaky.py::test_alternates"            "names the flaky test"
    # Match a test ID ("file.py::test_x"), not a bare filename: run A prints
    # every file it visits as progress, so grepping the filename asserts
    # nothing about the findings.
    if printf '%s' "$out" | grep -q "test_g_clean.py::"; then
        echo "  FAIL a clean test was named as a finding"; fail=1
    else echo "  ok   the clean test is not named as a finding"; fi
    [ "$rc" = "1" ] && echo "  ok   exit 1 on a finding" || { echo "  FAIL exit was $rc, want 1"; fail=1; }
    # Replay a shard that failed both tests against a passing whole run.
    # No stable disagreement remains to justify a second whole run.
    probe="$tmp/probe"
    mkdir "$probe"
    cat > "$probe/test_retry.py" <<'PY'
from pathlib import Path

def test_ppp():
    pass

def test_ppf():
    counter = Path(".attempts")
    n = int(counter.read_text()) if counter.exists() else 0
    counter.write_text(str(n + 1))
    assert n < 2
PY
    echo '2 passed' > "$probe/whole.log"
    : > "$probe/whole.ids"
    echo './test_retry.py' > "$probe/alone-0.files"
    printf '%s\n' test_retry.py::test_ppp test_retry.py::test_ppf > "$probe/alone-0.ids"
    started=$SECONDS
    out=$(ORDERCHECK_ROOT="$probe" ORDERCHECK_TESTS=. ORDERCHECK_PHASE=compare \
        ORDERCHECK_SHARDS=1 ORDERCHECK_SHARD=0 ORDERCHECK_OUTDIR="$probe" "$0" 2>&1)
    rc=$?
    echo "unstable confirmation wall seconds: $((SECONDS-started))"
    chk 'FLAKY --' 'reports unstable retries'
    chk 'test_ppp (alone over 3 runs: PPP' 'failed alone then PPP is flaky'
    chk 'test_ppf (alone over 3 runs: PPF' 'failed alone then PPF is flaky'
    if [ "$rc" != 1 ] || [ -e "$probe/whole2.log" ] || [[ "$out" == *"HIDDEN --"* ]]; then
        echo "$out"
        echo "  FAIL expected only flaky findings without a second suite"
        fail=1
    fi
    [ "$fail" = "0" ] && { echo "SELFTEST PASSED"; exit 0; } || { echo "SELFTEST FAILED"; exit 1; }
fi

# -------------------------------------------------------------------- main --
cd "$ROOT" || exit 2
if [ "$PHASE" = all ]; then
    outdir=$(mktemp -d)
    trap 'rm -rf "$outdir"' EXIT
else
    outdir=${ORDERCHECK_OUTDIR:?split phases require ORDERCHECK_OUTDIR}
    mkdir -p "$outdir"
    outdir=$(cd "$outdir" && pwd)
fi

# Read the short-summary lines: we need the IDENTITY of each failure, and a
# count cannot be diffed.
ids_from() { grep -E '^(FAILED|ERROR) ' "$1" | awk '{print $2}' | sort -u; }
# A file may be entirely skipped -- that is a RESULT, not a failure to run.
usable() { grep -qE '[0-9]+ (passed|failed|skipped|error)|no tests ran' "$1"; }

# Preserve the actual assertion before temporary logs are removed. Verdict
# classification still uses the same test IDs, never a traceback heuristic.
failure_trace() {
    if grep -qE '^(FAILED|ERROR) ' "$1"; then
        printf '\n== failure trace: %s ==\n' "$2"
        sed -n '/^=\{1,\} \(FAILURES\|ERRORS\) /,$p' "$1"
    fi
}


if [ "$PHASE" = all ] || [ "$PHASE" = whole ]; then
phase_start=$SECONDS
echo "== run W: the whole suite in one process =="
# shellcheck disable=SC2086
$PYTEST -q --tb=short -rfE "$TESTS" > "$outdir/whole.log" 2>&1
rc=$?
if { [ "$rc" -ne 0 ] && [ "$rc" -ne 1 ] && [ "$rc" -ne 5 ]; } || ! usable "$outdir/whole.log"; then
    echo "CANNOT TELL: the whole-suite run produced no result line." >&2
    cat "$outdir/whole.log" >&2; exit 2
fi
failure_trace "$outdir/whole.log" "whole suite"
ids_from "$outdir/whole.log" > "$outdir/whole.ids"
tail -1 "$outdir/whole.log"
echo "run W wall seconds: $((SECONDS-phase_start))"
[ "$PHASE" = whole ] && exit 0
fi

if [ "$PHASE" = all ] || [ "$PHASE" = alone ]; then
echo
phase_start=$SECONDS
echo "== run A: each test file alone =="
all_files=("$TESTS"/test_*.py)
files=()
for i in "${!all_files[@]}"; do
    if ((i % SHARDS == SHARD)); then files+=("${all_files[$i]}"); fi
done
n=${#files[@]}
if ((n == 0)); then echo "CANNOT TELL: empty file shard" >&2; exit 2; fi
# Disjoint logs prevent concurrent writers from losing findings. Disable the
# shared pytest cache; tmp_path and runtime fixtures isolate each interpreter.
run_file() {
    local f=$1 log="$outdir/$(basename "$1").log"
    # shellcheck disable=SC2086
    $PYTEST -q -p no:cacheprovider --tb=short -rfE "$f" > "$log" 2>&1
    local rc=$?
    if { [ "$rc" -ne 0 ] && [ "$rc" -ne 1 ] && [ "$rc" -ne 5 ]; } || ! usable "$log"; then
        echo "CANNOT TELL: $f produced no usable result (exit $rc)." >&2
        cat "$log" >&2
        return 2
    fi
}
export PYTEST outdir
export -f run_file usable
if ! printf '%s\0' "${files[@]}" | xargs -0 -n 1 -P "$JOBS" bash -c 'run_file "$1"' _; then
    exit 2
fi
: > "$outdir/alone-$SHARD.ids"
for f in "${files[@]}"; do
    log="$outdir/$(basename "$f").log"
    failure_trace "$log" "$f alone"
    ids_from "$log" >> "$outdir/alone-$SHARD.ids"
done
printf '  %d/%d files run (%d parallel interpreters)\n' "$n" "$n" "$JOBS"
sort -u "$outdir/alone-$SHARD.ids" -o "$outdir/alone-$SHARD.ids"
# Publish coverage only after every interpreter produced a usable result.
printf '%s\n' "${files[@]}" > "$outdir/alone-$SHARD.files"
echo "run A shard $SHARD/$SHARDS wall seconds: $((SECONDS-phase_start))"
[ "$PHASE" = alone ] && exit 0
fi

# Artifact transport must never turn a missing shard into a clean verdict.
if ! usable "$outdir/whole.log" || [ ! -f "$outdir/whole.ids" ]; then
    echo "CANNOT TELL: missing whole-suite result" >&2; exit 2
fi
: > "$outdir/alone.ids"
: > "$outdir/covered.files"
for ((shard=0; shard<SHARDS; shard++)); do
    if [ ! -f "$outdir/alone-$shard.ids" ] || [ ! -s "$outdir/alone-$shard.files" ]; then
        echo "CANNOT TELL: missing alone shard $shard" >&2; exit 2
    fi
    cat "$outdir/alone-$shard.ids" >> "$outdir/alone.ids"
    cat "$outdir/alone-$shard.files" >> "$outdir/covered.files"
done
printf '%s\n' "$TESTS"/test_*.py | sort > "$outdir/expected.files"
sort "$outdir/covered.files" -o "$outdir/covered.files"
if ! diff -u "$outdir/expected.files" "$outdir/covered.files"; then
    echo "CANNOT TELL: alone coverage is incomplete or duplicated" >&2; exit 2
fi
sort -u "$outdir/alone.ids" -o "$outdir/alone.ids"

echo
echo "whole-suite failures: $(wc -l < "$outdir/whole.ids")"
echo "alone      failures: $(wc -l < "$outdir/alone.ids")"
echo

hidden=$(comm -23 "$outdir/alone.ids" "$outdir/whole.ids")
induced=$(comm -13 "$outdir/alone.ids" "$outdir/whole.ids")

# ---- confirm -------------------------------------------------------------
# A disagreement between ONE whole run and ONE alone run has two causes with
# OPPOSITE remedies, and a single pair of runs cannot tell them apart:
#
#   ORDER-DEPENDENT  stable in each mode, differs between them -> real
#                    coupling; go and find the shared state.
#   FLAKY            not stable within a mode -> nondeterminism; the ordering
#                    is a red herring and there is no shared state to find.
#
# Reporting the second as the first sends the next reader hunting for
# something that does not exist, which is the exact cost this bead was filed
# for. So every disagreement is re-measured before it is named.
disagree=$(printf '%s\n%s\n' "$hidden" "$induced" | grep -v '^$' | sort -u)
flaky=""
if [ -n "$disagree" ]; then
    echo "== confirm: re-measuring $(printf '%s\n' "$disagree" | wc -l) disagreement(s) =="
    stable=()
    : > "$outdir/flaky.ids"
    for id in $disagree; do
        seen=""
        for confirm_round in 1 2 3; do
            # shellcheck disable=SC2086
            $PYTEST -q --tb=short -rfE "$id" > "$outdir/c.log" 2>&1
            rc=$?
            if { [ "$rc" -ne 0 ] && [ "$rc" -ne 1 ]; } || ! usable "$outdir/c.log"; then
                echo "CANNOT TELL: $id confirmation produced no usable result." >&2
                cat "$outdir/c.log" >&2
                exit 2
            fi
            if [ "$rc" -eq 0 ]; then seen="${seen}P"; else seen="${seen}F"; fi
            failure_trace "$outdir/c.log" "$id confirmation $confirm_round"
        done
        expected=PPP
        if grep -qxF "$id" "$outdir/alone.ids"; then expected=FFF; fi
        if [ "$seen" != "$expected" ]; then
            flaky="$flaky    $id (alone over 3 runs: $seen -- expected $expected)"$'\n'
            echo "$id" >> "$outdir/flaky.ids"
        else
            stable+=("$id")
        fi
    done

    # One expensive replay serves all remaining candidates in a mixed batch.
    if (( ${#stable[@]} )); then
        echo "== confirm: repeating whole suite =="
        # shellcheck disable=SC2086
        $PYTEST -q --tb=short -rfE "$TESTS" > "$outdir/whole2.log" 2>&1
        rc=$?
        if { [ "$rc" -ne 0 ] && [ "$rc" -ne 1 ] && [ "$rc" -ne 5 ]; } || ! usable "$outdir/whole2.log"; then
            echo "CANNOT TELL: the confirming whole-suite run produced no result line." >&2
            cat "$outdir/whole2.log" >&2
            exit 2
        fi
        failure_trace "$outdir/whole2.log" "confirming whole suite"
        ids_from "$outdir/whole2.log" > "$outdir/whole2.ids"
        for id in "${stable[@]}"; do
            w1=N; grep -qxF "$id" "$outdir/whole.ids"  && w1=Y
            w2=N; grep -qxF "$id" "$outdir/whole2.ids" && w2=Y
            if [ "$w1" != "$w2" ]; then
                flaky="$flaky    $id (whole run failed=$w1 then $w2 -- not stable)"$'\n'
                echo "$id" >> "$outdir/flaky.ids"
            fi
        done
    fi
    if [ -s "$outdir/flaky.ids" ]; then
        # Drop them from both order sets: a different defect, and leaving them
        # here would bury the real ones.
        hidden=$(printf '%s\n' "$hidden"  | grep -v '^$' | grep -vxF -f "$outdir/flaky.ids")
        induced=$(printf '%s\n' "$induced" | grep -v '^$' | grep -vxF -f "$outdir/flaky.ids")
    fi
    echo
fi

rc=0
if [ -n "$flaky" ]; then
    rc=1
    echo "FLAKY -- these disagreed between the two modes, but their verdict is"
    echo "  not stable WITHIN a mode either. That is nondeterminism, not order"
    echo "  dependence: do NOT go looking for shared state for these."
    printf '%s' "$flaky"
    echo
fi
if [ -n "$hidden" ]; then
    rc=1
    echo "HIDDEN -- these FAIL ALONE and PASS in the full suite."
    echo "  The full suite is CONCEALING a real failure. A green run is not"
    echo "  evidence for these tests; run them alone before believing them."
    printf '%s\n' "$hidden" | sed 's/^/    /'
    echo
fi
if [ -n "$induced" ]; then
    rc=1
    echo "INDUCED -- these PASS ALONE and FAIL in the full suite."
    echo "  Something earlier in the run leaves state these tests can see. The"
    echo "  failure belongs to the coupling, so do not attribute it to your"
    echo "  diff without checking here first."
    printf '%s\n' "$induced" | sed 's/^/    /'
    echo
fi

if [ $rc -eq 0 ]; then
    echo "ORDER-INDEPENDENT: the whole-suite and run-alone failure sets agree."
    echo "That says the two runs AGREE. It is not a claim that the suite is"
    echo "green -- read the counts above for that."
else
    echo "FINDINGS ABOVE. Each test named is a place where 'the suite passed'"
    echo "and 'this test passes' are different statements."
fi
exit $rc
