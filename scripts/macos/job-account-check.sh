#!/bin/sh
# Prove a macOS job account is isolated before anyone declares readiness.
#
#   sudo sh scripts/macos/job-account-check.sh PRINCIPAL [--target PATH]...
#
# Every line is PASS, FAIL or SKIP; the exit status is 0 only when nothing
# failed. Something this script cannot establish counts as FAIL, never as a
# pass. A pass does not change readiness: the operator still decides whether
# to set ephemeral.unattended_uid_ready, and the launcher still runs its own
# native check at every launch.
#
# --isolation-only runs just the read-denial probes, with --home naming the
# job's own home and --runner the command prefix that runs a probe as the job
# user (default: sudo -n -u USER --). The test suite uses these to show the
# probes turning red when the "job user" can read a controller file.
set -u
PATH=/usr/bin:/bin:/usr/sbin:/sbin
export PATH

JOBS="/Library/Application Support/Shantytown/jobs"
HELPER=/usr/local/libexec/st-job-launcher
PRINCIPAL=""
ISOLATION_ONLY=0
RUNNER=""
JOB_HOME=""
OPERATOR_HOME=""
EXTRA=""
FAILS=0

pass() { echo "PASS $*"; }
fail() { echo "FAIL $*"; FAILS=$((FAILS + 1)); }
skip() { echo "SKIP $*"; }
nl='
'

while [ $# -gt 0 ]; do
    case $1 in
        --isolation-only) ISOLATION_ONLY=1 ;;
        --runner) shift; RUNNER=${1:?--runner needs a command} ;;
        --home) shift; JOB_HOME=${1:?--home needs a path} ;;
        --operator-home) shift; OPERATOR_HOME=${1:?--operator-home needs a path} ;;
        --target) shift; EXTRA="$EXTRA${1:?--target needs a path}$nl" ;;
        -*) echo "unknown option $1" >&2; exit 2 ;;
        *) PRINCIPAL=$1 ;;
    esac
    shift
done

field() { plutil -extract "$1" raw -o - "$2" 2>/dev/null; }
attr() { dscl . -read "/Users/$USERNAME" "$1" 2>/dev/null | sed -n "s/^[^:]*$1: *//p" | head -1; }

if [ "$ISOLATION_ONLY" = 0 ]; then
    [ "$(uname -s)" = Darwin ] || { fail "platform: not macOS, cannot read native accounts"; echo "CHECK FAILED $FAILS"; exit 1; }
    [ "$(id -u)" = 0 ] || { fail "privilege: run with sudo so probes can run as the job user"; echo "CHECK FAILED $FAILS"; exit 1; }
    case $PRINCIPAL in ''|*[!a-z0-9-]*) fail "usage: name the slot principal (lowercase, digits, dashes)"; echo "CHECK FAILED $FAILS"; exit 1 ;; esac
    MANIFEST="$JOBS/$PRINCIPAL.json"
    CATALOG="$JOBS/slots.json"
    USERNAME=$(field username "$MANIFEST") || { fail "manifest: $MANIFEST unreadable"; echo "CHECK FAILED $FAILS"; exit 1; }
    JOB_UID=$(field uid "$MANIFEST")
    JOB_GID=$(field gid "$MANIFEST")
    MANIFEST_HOME=$(field home "$MANIFEST")
    CONTROLLER_UID=$(field controller_uid "$MANIFEST")
    [ -n "$JOB_HOME" ] || JOB_HOME=$MANIFEST_HOME

    pinned=$(field "slots.$PRINCIPAL.sha256" "$CATALOG")
    actual=$(shasum -a 256 "$MANIFEST" | cut -d' ' -f1)
    [ -n "$pinned" ] && [ "$pinned" = "$actual" ] && pass "manifest matches its catalog pin" \
        || fail "manifest bytes differ from the catalog pin (or the catalog lacks $PRINCIPAL)"
    for path in "$JOBS" "$MANIFEST" "$CATALOG" "$HELPER"; do
        mode=$(stat -f %Lp "$path" 2>/dev/null)
        if [ -n "$mode" ] && [ "$(stat -f %u "$path")" = 0 ] && [ $((0$mode & 022)) -eq 0 ] && [ ! -L "$path" ]; then
            pass "root-owned, not group/other writable: $path"
        else
            fail "not root-owned and protected: $path"
        fi
    done

    [ "$(attr UniqueID)" = "$JOB_UID" ] && pass "UID is $JOB_UID" || fail "UID of $USERNAME is '$(attr UniqueID)', manifest says $JOB_UID"
    [ "$JOB_UID" -ge 10000 ] 2>/dev/null && pass "UID is at least 10000" || fail "UID $JOB_UID is below 10000"
    [ "$JOB_UID" != "$CONTROLLER_UID" ] && pass "job UID differs from controller UID" || fail "job UID equals controller UID"
    [ "$(attr PrimaryGroupID)" = "$JOB_GID" ] && [ "$JOB_GID" = "$JOB_UID" ] \
        && pass "primary group is private (GID $JOB_GID)" \
        || fail "primary group is '$(attr PrimaryGroupID)'; must be the private GID $JOB_UID, not staff"
    [ "$(attr UserShell)" = /usr/bin/false ] && pass "no login shell" || fail "login shell is '$(attr UserShell)'"
    [ "$(attr NFSHomeDirectory)" = "$MANIFEST_HOME" ] && pass "home is exactly $MANIFEST_HOME" \
        || fail "home is '$(attr NFSHomeDirectory)', manifest says $MANIFEST_HOME (the launcher compares exactly)"
    dscl . -read "/Users/$USERNAME" IsHidden 2>/dev/null | grep -q ': *1$' && pass "account is hidden" || fail "account is not hidden"
    attr AuthenticationAuthority | grep -q DisabledUser && pass "password sign-in is disabled" \
        || fail "AuthenticationAuthority lacks ;DisabledUser;"
    if dseditgroup -o checkmember -m "$USERNAME" admin 2>/dev/null | grep -q '^no'; then
        pass "not an admin"
    else
        fail "admin membership is yes or unknown"
    fi
    # everyone (12) and localaccounts (61) are computed for every local user.
    extra=$(id -G "$USERNAME" 2>/dev/null | tr ' ' '\n' | grep -vx -e "$JOB_GID" -e 12 -e 61 | tr '\n' ' ')
    if id -G "$USERNAME" >/dev/null 2>&1 && [ -z "$extra" ]; then
        pass "no group memberships beyond its own"
    else
        fail "extra group memberships: ${extra:-unknown} ($(id -Gn "$USERNAME" 2>/dev/null))"
    fi
    real=$JOB_HOME
    case $real in /private/*) ;; *) real=/private$real ;; esac
    if [ -d "$real" ] && [ "$(stat -f %u "$real")" = "$JOB_UID" ] && [ "$(stat -f %Lp "$real")" = 700 ]; then
        pass "home is private to the job (0700, owned by $JOB_UID)"
    else
        fail "home $real is missing, not owned by $JOB_UID or not 0700"
    fi
    grants=$(sudo -n -l -U "$USERNAME" 2>/dev/null | sed -n '/may run the following/,$p' | sed 1d | tr -s ' ')
    if [ -z "$grants" ]; then
        pass "job user has no sudo rights"
    elif echo "$grants" | grep -v "^ *$" | grep -v "NOPASSWD: $HELPER submit $PRINCIPAL [0-9a-f]\{64\}$" | grep -q .; then
        fail "job user has sudo rights beyond the fixed submit operation: $grants"
    else
        pass "job user may only run: $HELPER submit $PRINCIPAL"
    fi
    if [ -z "$OPERATOR_HOME" ] && [ -n "${SUDO_USER:-}" ]; then
        OPERATOR_HOME=$(dscl . -read "/Users/$SUDO_USER" NFSHomeDirectory 2>/dev/null | awk '{print $2}')
    fi
    CONTROLLER=$(dscl . -search /Users UniqueID "$CONTROLLER_UID" 2>/dev/null | awk 'NR==1{print $1}')
    CONTROLLER_HOME=""
    [ -n "$CONTROLLER" ] && CONTROLLER_HOME=$(dscl . -read "/Users/$CONTROLLER" NFSHomeDirectory 2>/dev/null | awk '{print $2}')
    [ -n "$RUNNER" ] || RUNNER="sudo -n -u $USERNAME --"
else
    [ -n "$JOB_HOME" ] || { echo "--isolation-only needs --home" >&2; exit 2; }
    [ -n "$RUNNER" ] || { echo "--isolation-only needs --runner" >&2; exit 2; }
    CONTROLLER_HOME=""
fi

as_job() { $RUNNER "$@" >/dev/null 2>&1; }

# Positive control: if the runner cannot even reach the job's own home, every
# "denied" below would be the runner failing, not isolation holding.
if as_job /bin/test -w "$JOB_HOME"; then
    pass "probe control: job user can write its own home"
else
    fail "probe control: job user cannot write $JOB_HOME, so denials below prove nothing"
fi

targets=""
for home in "$OPERATOR_HOME" "$CONTROLLER_HOME"; do
    [ -n "$home" ] || continue
    targets="$targets$home$nl$home/.ssh$nl$home/.claude$nl$home/.claude.json$nl$home/.config$nl"
    targets="$targets$home/.config/aegis$nl$home/.config/shantytown$nl$home/.config/gh$nl"
    targets="$targets$home/.netrc$nl$home/.git-credentials$nl$home/Library/Keychains$nl"
    for key in "$home"/.ssh/id_*; do
        [ -e "$key" ] && targets="$targets$key$nl"
    done
done
targets="$targets$EXTRA"

if [ -z "$targets" ]; then
    fail "no controller paths to probe (run under sudo from the operator account, or pass --target)"
fi

old_ifs=$IFS
IFS=$nl
for target in $targets; do
    IFS=$old_ifs
    if [ ! -e "$target" ]; then
        skip "absent: $target"
    elif [ -d "$target" ]; then
        if as_job /bin/test -r "$target"; then
            fail "job user can list $target"
        elif as_job /bin/test -x "$target"; then
            fail "job user can enter $target and open files by name"
        else
            pass "job user cannot list or enter $target"
        fi
    elif as_job /bin/test -r "$target"; then
        fail "job user can read $target"
    else
        pass "job user cannot read $target"
    fi
    IFS=$nl
done
IFS=$old_ifs

if [ "$FAILS" -eq 0 ]; then
    echo "CHECK PASSED"
    exit 0
fi
echo "CHECK FAILED $FAILS"
exit 1
