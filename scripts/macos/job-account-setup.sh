#!/bin/sh
# Make or repair the hidden macOS account behind one protected job slot.
#
#   sudo sh scripts/macos/job-account-setup.sh PRINCIPAL
#
# The operator runs this with an admin password. No agent runs it: an agent
# that could create accounts or sudo rules would be the controller it is meant
# to be isolated from. It reads the root-owned manifest and catalog that name
# the slot, and changes only what that manifest says the account must be. It
# never edits shantytown.toml, so ephemeral.unattended_uid_ready stays false
# until the operator sets it after job-account-check.sh passes.
#
# Undo: sudo sh scripts/macos/job-account-undo.sh PRINCIPAL
set -eu

PRINCIPAL=${1:-}
JOBS="/Library/Application Support/Shantytown/jobs"
HELPER=/usr/local/libexec/st-job-launcher
SUDOERS=/etc/sudoers.d/shantytown-job-launcher
PATH=/usr/bin:/bin:/usr/sbin:/sbin
export PATH

die() { echo "refused: $*" >&2; exit 1; }
say() { echo "setup: $*"; }

[ "$(uname -s)" = Darwin ] || die "this script is for macOS; Linux slots come from the deployment's own provisioning"
[ "$(id -u)" = 0 ] || die "run it with sudo; it changes local accounts"
case $PRINCIPAL in ''|*[!a-z0-9-]*) die "principal must be lowercase letters, digits and dashes" ;; esac

MANIFEST="$JOBS/$PRINCIPAL.json"
CATALOG="$JOBS/slots.json"

# A manifest a non-root user could edit would let that user choose the UID
# and home this script then grants; the launcher refuses the same chain.
root_only() {
    [ -e "$1" ] || die "$1 is missing"
    [ ! -L "$1" ] || die "$1 is a symlink"
    owner=$(stat -f %u "$1")
    mode=$(stat -f %Lp "$1")
    [ "$owner" = 0 ] || die "$1 is not owned by root"
    [ $((0$mode & 022)) -eq 0 ] || die "$1 is writable by group or others"
}
for path in "/Library/Application Support/Shantytown" "$JOBS" "$MANIFEST" "$CATALOG" "$HELPER"; do
    root_only "$path"
done

field() { plutil -extract "$1" raw -o - "$2" 2>/dev/null; }

USERNAME=$(field username "$MANIFEST") || die "manifest has no username"
JOB_UID=$(field uid "$MANIFEST") || die "manifest has no uid"
JOB_GID=$(field gid "$MANIFEST") || die "manifest has no gid"
JOB_HOME=$(field home "$MANIFEST") || die "manifest has no home"
CONTROLLER_UID=$(field controller_uid "$MANIFEST") || die "manifest has no controller_uid"
[ "$(field principal "$MANIFEST")" = "$PRINCIPAL" ] || die "manifest names another principal"

PINNED=$(field "slots.$PRINCIPAL.sha256" "$CATALOG") || die "catalog does not list $PRINCIPAL"
ACTUAL=$(shasum -a 256 "$MANIFEST" | cut -d' ' -f1)
[ "$PINNED" = "$ACTUAL" ] || die "manifest bytes differ from the catalog pin"
[ "$(field "slots.$PRINCIPAL.uid" "$CATALOG")" = "$JOB_UID" ] || die "catalog reserves another UID"

case $USERNAME in _*) ;; *) die "job account names start with an underscore" ;; esac
case $USERNAME in *[!a-z0-9_-]*) die "unexpected characters in $USERNAME" ;; esac
case $JOB_HOME in /var/lib/shantytown/agents/*|/private/var/lib/shantytown/agents/*) ;;
    *) die "job home must be under /var/lib/shantytown/agents" ;; esac
[ "$JOB_UID" -ge 10000 ] || die "job UID must be at least 10000"
[ "$JOB_GID" = "$JOB_UID" ] || die "job GID must equal its UID (a private group)"
[ "$CONTROLLER_UID" -ge 10000 ] || die "controller UID must be at least 10000"
[ "$CONTROLLER_UID" != "$JOB_UID" ] || die "job and controller UIDs must differ"

# A consumed UID belongs to a job that already ran; reusing it would let a
# new job signal or read what the old one left behind.
if [ -d "$JOBS/used" ] && grep -lqs "\"uid\": *$JOB_UID[,}]" "$JOBS"/used/*.json; then
    die "UID $JOB_UID is consumed; never reuse it"
fi

owner_of_uid() { dscl . -search /Users UniqueID "$1" 2>/dev/null | awk 'NR==1{print $1}'; }
owner_of_gid() { dscl . -search /Groups PrimaryGroupID "$1" 2>/dev/null | awk 'NR==1{print $1}'; }

taken=$(owner_of_uid "$JOB_UID")
[ -z "$taken" ] || [ "$taken" = "$USERNAME" ] || die "UID $JOB_UID already belongs to $taken"
taken=$(owner_of_gid "$JOB_GID")
[ -z "$taken" ] || [ "$taken" = "$USERNAME" ] || die "GID $JOB_GID already belongs to group $taken"
if dscl . -read "/Users/$USERNAME" UniqueID >/dev/null 2>&1; then
    current=$(dscl . -read "/Users/$USERNAME" UniqueID | awk '{print $2}')
    [ "$current" = "$JOB_UID" ] || die "$USERNAME exists with UID $current, not $JOB_UID"
fi
others=$(dscl . -list /Users PrimaryGroupID | awk -v g="$JOB_GID" -v u="$USERNAME" '$2==g && $1!=u {print $1}')
[ -z "$others" ] || die "other users already use GID $JOB_GID as their primary group: $others"
CONTROLLER=$(owner_of_uid "$CONTROLLER_UID")
[ -n "$CONTROLLER" ] || die "no local account has controller UID $CONTROLLER_UID"

say "slot $PRINCIPAL: account $USERNAME uid $JOB_UID, controller $CONTROLLER ($CONTROLLER_UID)"

# The private group first: a user whose primary group is staff can read the
# group-readable parts of every admin's home, which is the hole this closes.
dscl . -create "/Groups/$USERNAME"
dscl . -create "/Groups/$USERNAME" PrimaryGroupID "$JOB_GID"
dscl . -create "/Groups/$USERNAME" Password '*'
dscl . -create "/Groups/$USERNAME" RealName "shantytown job $PRINCIPAL"
dscl . -delete "/Groups/$USERNAME" GroupMembership >/dev/null 2>&1 || true
dscl . -delete "/Groups/$USERNAME" GroupMembers >/dev/null 2>&1 || true
dscl . -delete "/Groups/$USERNAME" NestedGroups >/dev/null 2>&1 || true

# dscl, not sysadminctl: sysadminctl makes a login user with a password and
# may grant a secure token; this account must never sign in at all.
dscl . -create "/Users/$USERNAME"
dscl . -create "/Users/$USERNAME" UniqueID "$JOB_UID"
dscl . -create "/Users/$USERNAME" PrimaryGroupID "$JOB_GID"
dscl . -create "/Users/$USERNAME" UserShell /usr/bin/false
dscl . -create "/Users/$USERNAME" NFSHomeDirectory "$JOB_HOME"
dscl . -create "/Users/$USERNAME" RealName "shantytown job $PRINCIPAL"
dscl . -create "/Users/$USERNAME" Password '*'
dscl . -create "/Users/$USERNAME" AuthenticationAuthority ';DisabledUser;'
dscl . -create "/Users/$USERNAME" IsHidden 1

# Remove the account from every group that names it as a member, admin and
# staff included. Primary-group and computed memberships are handled above.
for group in $(dscl . -list /Groups GroupMembership | awk -v u="$USERNAME" \
        '{for (i = 2; i <= NF; i++) if ($i == u) {print $1; break}}'); do
    [ "$group" = "$USERNAME" ] && continue
    say "removing $USERNAME from group $group"
    dseditgroup -o edit -d "$USERNAME" -t user "$group"
done
if dseditgroup -o checkmember -m "$USERNAME" admin 2>/dev/null | grep -q '^yes'; then
    die "$USERNAME is still an admin after removal; stop and inspect"
fi

case $JOB_HOME in /private/*) REAL_HOME=$JOB_HOME ;; *) REAL_HOME=/private$JOB_HOME ;; esac
for dir in /private/var/lib /private/var/lib/shantytown /private/var/lib/shantytown/agents; do
    if [ ! -d "$dir" ]; then mkdir -m 755 "$dir"; chown 0:0 "$dir"; fi
    root_only "$dir"
done
if [ -e "$REAL_HOME" ]; then
    [ ! -L "$REAL_HOME" ] || die "$REAL_HOME is a symlink"
    [ "$(stat -f %u "$REAL_HOME")" = "$JOB_UID" ] || die "$REAL_HOME exists and belongs to someone else"
else
    mkdir -m 700 "$REAL_HOME"
fi
chown "$JOB_UID:$JOB_GID" "$REAL_HOME"
chmod 700 "$REAL_HOME"

dscacheutil -flushcache

# Sudo rules only for a slot that can actually launch. An identity-only
# manifest (no argv) is refused by the helper for every operation, so a rule
# for it would be dead text that still looks like a grant.
if plutil -extract argv json -o - "$MANIFEST" >/dev/null 2>&1; then
    tmp="/etc/sudoers.d/.shantytown-job-launcher.$$"
    {
        echo "# Written by scripts/macos/job-account-setup.sh for $PRINCIPAL ($ACTUAL)."
        echo "# The helper re-checks the inventory, digest and SUDO_UID itself."
        echo "Defaults!$HELPER env_reset"
        line="$CONTROLLER ALL=(root) NOPASSWD:"
        sep=" "
        for op in prepare check launch stop poll; do
            line="$line$sep$HELPER $op $PRINCIPAL $ACTUAL"
            sep=", "
        done
        echo "$line"
        echo "$USERNAME ALL=(root) NOPASSWD: $HELPER submit $PRINCIPAL $ACTUAL"
    } > "$tmp"
    chown 0:0 "$tmp"
    chmod 440 "$tmp"
    if ! visudo -cf "$tmp" >/dev/null; then
        rm -f "$tmp"
        die "generated sudo rule did not parse; nothing installed"
    fi
    mv -f "$tmp" "$SUDOERS"
    visudo -c >/dev/null || die "sudo configuration does not parse; run job-account-undo.sh"
    say "installed $SUDOERS (fixed launcher operations only)"
else
    say "manifest is identity-only (no launch capability yet): no sudo rule written"
    say "rerun this script after the launch capability for $PRINCIPAL is installed"
fi

say "done. Next: sudo sh scripts/macos/job-account-check.sh $PRINCIPAL"
say "readiness is unchanged; set ephemeral.unattended_uid_ready only after the check passes"
