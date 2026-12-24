#!/bin/sh
# Undo job-account-setup.sh for one slot.
#
#   sudo sh scripts/macos/job-account-undo.sh PRINCIPAL [--delete-account]
#
# Without --delete-account it removes only the sudo rule, which is enough to
# stop every launch through the protected helper. With it, the account and its
# private group are deleted too and the home is moved aside, not erased, so a
# later review can still read what a job left there. The catalog, manifest and
# receipts stay: the UID stays reserved and is never handed to a new account.
# Set ephemeral.unattended_uid_ready back to false yourself if you had set it.
set -eu
PATH=/usr/bin:/bin:/usr/sbin:/sbin
export PATH

JOBS="/Library/Application Support/Shantytown/jobs"
SUDOERS=/etc/sudoers.d/shantytown-job-launcher
PRINCIPAL=""
DELETE=0
for arg in "$@"; do
    case $arg in
        --delete-account) DELETE=1 ;;
        -*) echo "unknown option $arg" >&2; exit 2 ;;
        *) PRINCIPAL=$arg ;;
    esac
done

die() { echo "refused: $*" >&2; exit 1; }
say() { echo "undo: $*"; }
[ "$(uname -s)" = Darwin ] || die "this script is for macOS"
[ "$(id -u)" = 0 ] || die "run it with sudo"
case $PRINCIPAL in ''|*[!a-z0-9-]*) die "principal must be lowercase letters, digits and dashes" ;; esac

if [ -e "$SUDOERS" ]; then
    rm -f "$SUDOERS"
    say "removed $SUDOERS"
else
    say "no sudo rule at $SUDOERS"
fi
visudo -c >/dev/null || die "sudo configuration does not parse after removal; inspect /etc/sudoers.d"

[ "$DELETE" = 1 ] || { say "account kept; pass --delete-account to remove it"; exit 0; }

USERNAME=$(plutil -extract username raw -o - "$JOBS/$PRINCIPAL.json") || die "manifest for $PRINCIPAL unreadable"
case $USERNAME in _*) ;; *) die "refusing to delete $USERNAME: job accounts start with an underscore" ;; esac
[ "$USERNAME" != "${SUDO_USER:-}" ] || die "refusing to delete the account running sudo"
JOB_UID=$(plutil -extract uid raw -o - "$JOBS/$PRINCIPAL.json")

if pgrep -U "$JOB_UID" >/dev/null 2>&1; then
    die "processes still run as $USERNAME; stop the job (st agent stop) first"
fi
home=$(dscl . -read "/Users/$USERNAME" NFSHomeDirectory 2>/dev/null | awk '{print $2}') || home=""
dscl . -delete "/Users/$USERNAME" 2>/dev/null && say "deleted user $USERNAME" || say "no user $USERNAME"
dscl . -delete "/Groups/$USERNAME" 2>/dev/null && say "deleted group $USERNAME" || say "no group $USERNAME"
if [ -n "$home" ]; then
    case $home in /private/*) ;; *) home=/private$home ;; esac
    if [ -d "$home" ]; then
        retired=/private/var/lib/shantytown/retired
        [ -d "$retired" ] || { mkdir -m 700 "$retired"; chown 0:0 "$retired"; }
        dest="$retired/$(basename "$home").$(date -u +%Y%m%dT%H%M%SZ)"
        mv "$home" "$dest"
        chown -R 0:0 "$dest"
        say "moved home to $dest (root-owned; delete it after review)"
    fi
fi
dscacheutil -flushcache
say "UID $JOB_UID stays reserved in the catalog; it is not reused"
