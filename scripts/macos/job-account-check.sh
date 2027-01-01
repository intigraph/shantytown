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
#
# --groups-only runs just the group-membership check and its ACL probe for
# --user NAME with private --gid GID, against --operator-home and --target
# paths. --tool-dir DIR puts DIR first on PATH so the tests can stand in for
# dscl, id and ls; it is refused in any other mode, so a readiness run never
# reads accounts through substituted tools.
set -u
PATH=/usr/bin:/bin:/usr/sbin:/sbin
export PATH

JOBS="/Library/Application Support/Shantytown/jobs"
HELPER=/usr/local/libexec/st-job-launcher
PRINCIPAL=""
ISOLATION_ONLY=0
GROUPS_ONLY=0
TOOL_DIR=""
USERNAME=""
JOB_GID=""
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
        --groups-only) GROUPS_ONLY=1 ;;
        --tool-dir) shift; TOOL_DIR=${1:?--tool-dir needs a directory} ;;
        --user) shift; USERNAME=${1:?--user needs a name} ;;
        --gid) shift; JOB_GID=${1:?--gid needs a number} ;;
        --runner) shift; RUNNER=${1:?--runner needs a command} ;;
        --home) shift; JOB_HOME=${1:?--home needs a path} ;;
        --operator-home) shift; OPERATOR_HOME=${1:?--operator-home needs a path} ;;
        --target) shift; EXTRA="$EXTRA${1:?--target needs a path}$nl" ;;
        -*) echo "unknown option $1" >&2; exit 2 ;;
        *) PRINCIPAL=$1 ;;
    esac
    shift
done

if [ -n "$TOOL_DIR" ]; then
    [ "$GROUPS_ONLY" = 1 ] || { echo "--tool-dir is only for --groups-only" >&2; exit 2; }
    PATH=$TOOL_DIR:$PATH
fi

field() { plutil -extract "$1" raw -o - "$2" 2>/dev/null; }
attr() { dscl . -read "/Users/$USERNAME" "$1" 2>/dev/null | sed -n "s/^[^:]*$1: *//p" | head -1; }
# Values of one attribute in a `dscl -read` record held in $record: dscl puts
# them after "Key:" or, when long, on indented lines that follow it.
rec_attr() {
    printf '%s\n' "$record" | awk -v k="$1:" '
        $1 == k { f = 1; sub(/^[^:]*: ?/, ""); if ($0 != "") print; next }
        f && /^ / { sub(/^ /, ""); print; next }
        { f = 0 }'
}

# Every local account is in everyone (12) and localaccounts (61), and macOS
# nests those two into other groups: Public Folder sharing
# (com.apple.sharepoint.group.N) and _lpoperator. A correctly isolated job
# user was failed for being in them. A membership is accepted only when it
# is implied by that nesting, is named here, and the ACL probe below shows
# the group carries no entry on a protected path. A direct entry for the
# user in any group fails, and so does a membership the script cannot
# explain.
IMPLIED=""
check_groups() {
    user_uuid=$(dscl . -read "/Users/$USERNAME" GeneratedUID 2>/dev/null | awk '$1 == "GeneratedUID:" {print $2}')
    everyone_uuid=$(dscl . -read /Groups/everyone GeneratedUID 2>/dev/null | awk '$1 == "GeneratedUID:" {print $2}')
    local_uuid=$(dscl . -read /Groups/localaccounts GeneratedUID 2>/dev/null | awk '$1 == "GeneratedUID:" {print $2}')
    if ! by_name=$(dscl . -list /Groups GroupMembership 2>/dev/null) \
        || ! by_uuid=$(dscl . -list /Groups GroupMembers 2>/dev/null) \
        || ! by_gid=$(dscl . -list /Groups PrimaryGroupID 2>/dev/null) \
        || ! gids=$(id -G "$USERNAME" 2>/dev/null) \
        || [ -z "$user_uuid" ] || [ -z "$everyone_uuid" ] || [ -z "$local_uuid" ] || [ -z "$gids" ]; then
        fail "group memberships: cannot read the groups, the user's UUID or its GIDs"
        return
    fi
    direct=$( {
        printf '%s\n' "$by_name" | awk -v u="$USERNAME" '{for (i = 2; i <= NF; i++) if ($i == u) {print $1; break}}'
        printf '%s\n' "$by_uuid" | awk -v u="$user_uuid" '{for (i = 2; i <= NF; i++) if ($i == u) {print $1; break}}'
    } | sort -u | tr '\n' ' ')
    if [ -z "$direct" ]; then
        pass "no direct group memberships"
    else
        fail "direct member of: $direct(any group membership is a way out of isolation)"
    fi
    before=$FAILS
    for gid in $gids; do
        case $gid in "$JOB_GID"|12|61) continue ;; esac
        name=$(printf '%s\n' "$by_gid" | awk -v g="$gid" '$2 == g {print $1; exit}')
        if [ -z "$name" ]; then
            fail "group GID $gid: no group record names it"
            continue
        fi
        case " $direct" in *" $name "*) continue ;; esac
        if ! record=$(dscl . -read "/Groups/$name" 2>/dev/null); then
            fail "group $name (GID $gid): record unreadable"
            continue
        fi
        nested=" $(rec_attr NestedGroups | tr '\n' ' ') "
        via=""
        case $nested in *" $everyone_uuid "*) via=everyone ;; esac
        case $nested in *" $local_uuid "*) via="${via:+$via and }localaccounts" ;; esac
        if [ -z "$via" ]; then
            fail "group $name (GID $gid): membership is neither direct nor implied by everyone/localaccounts"
            continue
        fi
        what=$(rec_attr RealName | head -1)
        echo "NOTE implied group $name (GID $gid, \"${what:-no RealName}\"): every local account is in it because it nests $via"
        IMPLIED="$IMPLIED$name $(rec_attr GeneratedUID | head -1)$nl"
    done
    [ -n "$direct" ] || [ -n "$IMPLIED" ] || [ "$FAILS" != "$before" ] || pass "no group memberships beyond its own"
}

if [ "$ISOLATION_ONLY" = 0 ] && [ "$GROUPS_ONLY" = 0 ]; then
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
    check_groups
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
elif [ "$GROUPS_ONLY" = 1 ]; then
    [ -n "$USERNAME" ] && [ -n "$JOB_GID" ] || { echo "--groups-only needs --user and --gid" >&2; exit 2; }
    CONTROLLER_HOME=""
    check_groups
else
    [ -n "$JOB_HOME" ] || { echo "--isolation-only needs --home" >&2; exit 2; }
    [ -n "$RUNNER" ] || { echo "--isolation-only needs --runner" >&2; exit 2; }
    CONTROLLER_HOME=""
fi

as_job() { $RUNNER "$@" >/dev/null 2>&1; }

# Positive control: if the runner cannot even reach the job's own home, every
# "denied" below would be the runner failing, not isolation holding.
if [ "$GROUPS_ONLY" = 1 ]; then
    :
elif as_job /bin/test -w "$JOB_HOME"; then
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
# An implied group passes only when no protected path carries an ACL entry
# for it (ls -le shows the entry by name, or by UUID when it cannot resolve).
IFS=$nl
for group in $IMPLIED; do
    IFS=$old_ifs
    gname=${group%% *}
    guuid=${group#* }
    seen=0
    hits=""
    IFS=$nl
    for target in $targets; do
        IFS=$old_ifs
        [ -e "$target" ] || { IFS=$nl; continue; }
        if ! acl=$(ls -lde "$target" 2>/dev/null); then
            hits="${hits}unreadable ACL on $target; "
        elif printf '%s\n' "$acl" | grep -F -e "group:$gname " -e "${guuid:-group:$gname }" >/dev/null; then
            hits="${hits}ACL entry on $target; "
        fi
        seen=$((seen + 1))
        IFS=$nl
    done
    IFS=$old_ifs
    if [ -n "$hits" ]; then
        fail "implied group $gname: $hits"
    elif [ "$seen" -eq 0 ]; then
        fail "implied group $gname: no protected path exists to show it gives nothing"
    else
        pass "implied group $gname has no ACL entry on any of $seen protected paths"
    fi
    IFS=$nl
done
IFS=$old_ifs

IFS=$nl
[ "$GROUPS_ONLY" = 1 ] && targets=""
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
