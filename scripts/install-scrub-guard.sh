#!/usr/bin/env bash
# install-scrub-guard — arm the pre-push scrub guard on every repo with a PUBLIC
# remote, and make that arming a re-runnable MECHANISM rather than a one-time
# manual state.
#
# WHY THIS EXISTS AND NOT JUST `cp`. The bead this closes is about decay: a scrub
# is a state and states rot. A hook hand-installed into .git/hooks is exactly such
# a state — it does not survive a reclone, and nobody re-does it by morning. This
# script is the anti-decay step for the INSTALL itself: run it any time (after a
# clone, on a new host, from cron) and every public-remote repo is armed again.
# It is idempotent and reports what it changed.
#
# WHAT COUNTS AS PUBLIC. A repo is public if ANY of its remotes is NOT the
# internal forge. The internal-forge pattern is read from the SAME generated
# config the guard uses (internal_host_re), so this installer and the guard agree
# on "internal" by construction — the one-rule-one-place requirement
# applied to the installer too.
#
# INSTALLATION BY REFERENCE. Every repo hook is an absolute symlink to one
# ownership-neutral, read-only source under ~/.local/share. A guard update is
# published there once and every armed repo sees the same inode immediately;
# there are no per-repo copies to decay independently. --check also compares the
# neutral source with this reviewed source, so a missed publish is loud.
#
# Usage:
#   install-scrub-guard.sh [--root DIR]... [--check] [--selftest]
#     (no args)   arm every public-remote checkout under $HOME, at ANY depth
#     --root DIR  repeatable; REPLACES the default root rather than adding to it
#     --check     report armed / unarmed / not-public, change nothing; exit 1 if
#                 any public repo is unarmed
#                 Right after a clean default sweep it reuses that sweep's verified
#                 result, and still walks everything itself once a day. Set
#                 SCRUB_GUARD_RECEIPT_MAX_AGE=0 to force the full walk.
#     --selftest  prove the discovery + arm logic on throwaway repos, no network
#
# WHY THE SWEEP IS HOST-WIDE AND UNBOUNDED IN DEPTH. This walked
# `<root>/*/.git` — ONE level — so a repo whose only checkout is a worktree at
# `~/gt/<repo>-wt/<agent>` was INVISIBLE. On 2026-09-04 that put six public
# checkouts (five under ~/gt/camayoc-wt, one under ~/gt/desire-path-wt) outside
# the sweep entirely, while it reported `repos seen: 51 ... unarmed: 0`. A commit
# carrying .svc hostnames reached camayoc's own pre-commit and would have reached
# a PUBLIC remote unguarded.
#
# `unarmed: 0` was TRUE and meaningless: it is computed over what the sweep
# FOUND, so a checkout it cannot see is not a gap — it is absent from the
# denominator. That is the same shape as a coverage check that passes while zero
# guards compile and a collector reading green over blind hosts.
# The fix is therefore NOT another named root — a root list you
# must remember to extend is the thing that failed twice (once for roots, then
# this) — it is to make the default root $HOME and the depth unbounded, so a new
# tree cannot appear outside the sweep's scope without leaving $HOME.
#
# COVERAGE IS PUBLISHED, NOT JUST LOGGED. Every run writes
# scrub_guard_*.prom (see emit_metrics) with ABSOLUTE counts, not a ratio: a
# ratio would have read 32/32 = 100% while five repos were invisible, i.e. it
# would have reproduced the bug it exists to catch. A drop in
# scrub_guard_persistent_repos_total is the shrink-alert denominator: producer
# scratch clones remain in repos_total and are armed, but their normal cleanup
# is reported separately instead of looking like persistent coverage loss.
set -uo pipefail

CONF="${SCRUB_PATTERNS_FILE:-${XDG_CONFIG_HOME:-$HOME/.config}/shantytown/scrub-patterns.conf}"
SELF="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
GUARD="$SELF/pre-push-scrub-guard.sh"
SOURCE_DIR="${SCRUB_GUARD_SOURCE_DIR:-$HOME/.local/share/shantytown-guard}"
LIVE_GUARD="$SOURCE_DIR/pre-push-scrub-guard.sh"
# Credentials are gitleaks' job, chained after the scrub: the scrub
# patterns are identifier regexes and never recognised a secret.
GITLEAKS_HOOK="$SELF/pre-push-gitleaks.sh"
LIVE_GITLEAKS="$SOURCE_DIR/pre-push-gitleaks.sh"

# ONE SWEEP, TWO READERS. The schedule arms, then runs --check; each walk
# took five minutes of CPU. A clean arming sweep leaves a receipt, and the --check that
# follows reuses it. Only a CLEAN result is ever stored: a failed, crashed, stale or
# different sweep leaves nothing to reuse, so --check walks everything as before.
STATE_DIR="${SCRUB_GUARD_STATE_DIR:-$HOME/.local/state/shantytown-guard}"
RECEIPT="$STATE_DIR/clean-sweep"
FULL_CHECK_STAMP="$STATE_DIR/last-full-check"
RECEIPT_MAX_AGE="${SCRUB_GUARD_RECEIPT_MAX_AGE:-300}"
FULL_CHECK_EVERY="${SCRUB_GUARD_FULL_CHECK_EVERY:-86400}"

# Everything the verdict depends on besides the repos: script, guards, config, roots.
sweep_key() {
  { cat "$SELF/install-scrub-guard.sh" "$GUARD" "$LIVE_GUARD" "$GITLEAKS_HOOK" "$LIVE_GITLEAKS" "$CONF" \
      && printf '%s\n' "$LIVE_GUARD" "${ROOTS[@]}"; } 2>/dev/null | sha256sum | cut -d' ' -f1
}

# Atomic, and never fatal: without a receipt the next --check does the full walk.
save_state() {
  local tmp
  mkdir -p "$STATE_DIR" 2>/dev/null && tmp="$(mktemp "$STATE_DIR/.new.XXXXXX" 2>/dev/null)" || return 0
  cat > "$tmp" && mv -f "$tmp" "$1" || rm -f "$tmp"
}

is_recent() { # <epoch> <max age>; a future or malformed time is not recent
  local age
  [[ "$1" =~ ^[0-9]{1,12}$ && "$2" =~ ^[0-9]{1,9}$ ]] || return 1
  age=$(( $(date +%s) - 10#$1 ))
  [ "$age" -ge 0 ] && [ "$age" -lt "$2" ]
}

# Any run that sees an unguarded repo, scoped or not, disproves the clean receipt.
# Withdraw it at once, so an interrupted walk cannot leave it behind either.
note_unarmed() {
  rm -f "$RECEIPT"
  unarmed=$((unarmed+1)); unarmed_labels+=("$(repo_label "$1")")
}

reusable_receipt() {
  local magic at key full=""
  [ -f "$RECEIPT" ] && [ -O "$RECEIPT" ] || return 1
  read -r magic at key < "$RECEIPT" || return 1
  [ "$magic" = "#scrub-sweep/1" ] && is_recent "$at" "$RECEIPT_MAX_AGE" || return 1
  [ "$key" = "$(sweep_key)" ] || return 1
  [ -f "$FULL_CHECK_STAMP" ] && read -r full < "$FULL_CHECK_STAMP"
  is_recent "$full" "$FULL_CHECK_EVERY"
}

internal_re() {
  # The forge that may receive internal names, from the generated config. If the
  # config is absent we cannot tell internal from public, so we refuse to guess
  # (a wrong guess arms nothing or arms the internal forge pointlessly).
  local re=""
  [ -r "$CONF" ] && while IFS='=' read -r k v; do
    [ "$k" = "internal_host_re" ] && re="$v"
  done < "$CONF"
  printf '%s' "$re"
}

is_public() {
  # A repo is public if it has a remote whose URL does NOT match the internal
  # forge. No remotes -> not public (nothing to leak to). We read every remote URL
  # from config (fetch and push URLs both), because `remote get-url` needs a name
  # and a repo can have several remotes.
  local dir="$1" re="$2" url
  while read -r _k url; do
    [ -n "$url" ] || continue
    printf '%s' "$url" | grep -qE "$re" || return 0
  done < <(git -C "$dir" config --get-regexp '^remote\..*\.(push)?url$' 2>/dev/null)
  return 1
}

publish_source() {
  local staged="$SOURCE_DIR/.pre-push-scrub-guard.sh.new"
  mkdir -p "$SOURCE_DIR"
  chmod u+w "$LIVE_GUARD" 2>/dev/null || true
  install -m 0555 "$GUARD" "$staged" || return
  mv -f "$staged" "$LIVE_GUARD"
  chmod a-w "$LIVE_GUARD"
  local gstaged="$SOURCE_DIR/.pre-push-gitleaks.sh.new"
  chmod u+w "$LIVE_GITLEAKS" 2>/dev/null || true
  install -m 0555 "$GITLEAKS_HOOK" "$gstaged" || return
  mv -f "$gstaged" "$LIVE_GITLEAKS"
  chmod a-w "$LIVE_GITLEAKS"
}

hook_path() {
  local common
  common="$(git -C "$1" rev-parse --path-format=absolute --git-common-dir 2>/dev/null)" || return
  printf '%s/hooks/pre-push\n' "$common"
}

# Trees never walked into: dependency and build caches hold no checkout we push.
# Pruning them is what makes a $HOME-wide sweep cost ~0.3s rather than minutes.
PRUNE_NAMES=(node_modules target .venv venv __pycache__ .cargo .rustup .terraform .tox .mypy_cache)

# Third-party upstreams this host never pushes to: a plugin manager's clones and
# pre-commit's hook cache. These are EXCLUDED BY NAME, COUNTED, and reported —
# never silently dropped. An uncounted skip is the exact defect this file is
# about, so the exclusion is literal path prefixes rather than a wildcard
# over ~/.local/share (which would also swallow ~/.local/share/creel-src, a repo
# that does need arming).
# The bobbin calibration work dir holds a transient SNAPSHOT of a public repo that
# is never pushed from; it appears and disappears every calibration cycle, so
# counting it made the coverage total drop on every cleanup and page as shrinking.
EXCLUDE_PREFIXES=("$HOME/.local/share/nvim/lazy/" "$HOME/.cache/pre-commit/" "$HOME/.local/state/bobbin-calibration/")

find_checkouts() {
  # Every .git under $1, at ANY depth, dir or file (a linked worktree's .git is a
  # FILE). Prints one working-tree path per line.
  local root="$1" prune=() n
  for n in "${PRUNE_NAMES[@]}"; do prune+=(-name "$n" -o); done
  unset 'prune[${#prune[@]}-1]'
  find "$root" -xdev \( "${prune[@]}" \) -prune -o -name .git -print -prune 2>/dev/null \
    | while IFS= read -r g; do dirname "$g"; done
}

is_excluded() {
  local dir="$1/" p
  for p in ${EXCLUDE_PREFIXES[@]+"${EXCLUDE_PREFIXES[@]}"}; do
    case "$dir" in "$p"*) return 0 ;; esac
  done
  # The HOME guard gives tests private homes under this managed fixture pool.
  # Their pre-commit dependency caches have the same never-pushed contract as
  # the real HOME cache; ordinary test repos and caches elsewhere stay in scope.
  case "$dir" in
    "$HOME"/.cache/aegis-metric-fixtures/*/home-escape-*/.cache/pre-commit/*) return 0 ;;
  esac
  return 1
}

# A sanctioned test namespace is physically owned/private and disposable. A
# checkout sharing hooks with a repository outside it remains real coverage.
is_owned_metric_fixture() {
  local dir="$1" physical prefix rest suite root common hooks
  prefix="$HOME/.cache/aegis-metric-fixtures/"
  case "$dir/" in "$prefix"*) ;; *) return 1 ;; esac
  physical="$(physical_path "$dir" 2>/dev/null)" || return 1
  case "$physical" in "$prefix"*) ;; *) return 1 ;; esac
  rest="${physical#"$prefix"}"
  suite="${rest%%/*}"
  [[ "$suite" =~ ^suite-[A-Za-z0-9_]{8}$ ]] || return 1
  root="$prefix$suite"
  [ ! -L "$root" ] || return 1
  [ "$(owner_mode "$root" 2>/dev/null)" = "$(id -u):700" ] || return 1
  common="$(git -C "$dir" rev-parse --path-format=absolute --git-common-dir 2>/dev/null)" || return 1
  common="$(physical_path "$common" 2>/dev/null)" || return 1
  case "$common" in "$root"/*) ;; *) return 1 ;; esac
  hooks="$(git -C "$dir" rev-parse --path-format=absolute --git-path hooks 2>/dev/null)" || return 1
  hooks="$(physical_path "$hooks" 2>/dev/null)" || return 1
  [ -d "$hooks" ] || return 1
  case "$hooks" in "$root"/*) return 0 ;; *) return 1 ;; esac
}

# Pytest's retention-managed generations can live under a short private TMPDIR
# (Unix socket path limits). Names alone are not custody: require private owned
# physical roots, pytest's current-generation link, and repository/hooks custody.
is_owned_pytest_fixture() {
  local dir="$1" physical generation parent tmp current common hooks uid user
  physical="$(physical_path "$dir" 2>/dev/null)" || return 1
  [ "$physical" = "$dir" ] || return 1
  generation="$physical"
  while [[ "${generation##*/}" != pytest-[0-9]* ]]; do
    [ "$generation" != / ] || return 1
    generation="${generation%/*}"; [ -n "$generation" ] || return 1
  done
  [[ "${generation##*/}" =~ ^pytest-[0-9]+$ ]] || return 1
  parent="${generation%/*}"; tmp="${parent%/*}"
  user="$(id -un)"; uid="$(id -u)"
  [ "${parent##*/}" = "pytest-of-$user" ] || return 1
  case "$tmp" in "$HOME"/*) ;; *) return 1 ;; esac
  for current in "$tmp" "$parent" "$generation"; do
    [ ! -L "$current" ] || return 1
    [ "$(owner_mode "$current" 2>/dev/null)" = "$uid:700" ] || return 1
  done
  [ -L "$parent/pytest-current" ] || return 1
  [ "$(owner_uid "$parent/pytest-current" 2>/dev/null)" = "$uid" ] || return 1
  current="$(physical_path "$parent/pytest-current" 2>/dev/null)" || return 1
  [ "${current%/*}" = "$parent" ] || return 1
  [[ "${current##*/}" =~ ^pytest-[0-9]+$ ]] || return 1
  [ "$(owner_mode "$current" 2>/dev/null)" = "$uid:700" ] || return 1
  common="$(git -C "$dir" rev-parse --path-format=absolute --git-common-dir 2>/dev/null)" || return 1
  common="$(physical_path "$common" 2>/dev/null)" || return 1
  case "$common" in "$generation"/*) ;; *) return 1 ;; esac
  hooks="$(git -C "$dir" rev-parse --path-format=absolute --git-path hooks 2>/dev/null)" || return 1
  hooks="$(physical_path "$hooks" 2>/dev/null)" || return 1
  [ -d "$hooks" ] || return 1
  case "$hooks" in "$generation"/*) return 0 ;; *) return 1 ;; esac
}

# A producer's private per-run clone still needs arming, but its cleanup must
# not look like losing persistent coverage. Names alone are not custody: shared
# repositories, redirected hooks and symlink escapes stay in the persistent set.
is_ephemeral_producer_checkout() {
  local dir="$1" common="$2" prefix physical rest root hooks
  prefix="$HOME/.local/state/quipu-share-producer/"
  case "$dir" in "$prefix"*) ;; *) return 1 ;; esac
  physical="$(physical_path "$dir" 2>/dev/null)" || return 1
  [ "$physical" = "$dir" ] || return 1
  case "$physical" in "$prefix"*) ;; *) return 1 ;; esac
  rest="${physical#"$prefix"}"
  # Both the repository dispatcher and the single-repository producer use
  # private temporary clones; neither cleanup is lost persistent coverage.
  [[ "$rest" =~ ^[^/]+/source-[A-Za-z0-9_]{8}/source$ ||
     "$rest" =~ ^produce-[A-Za-z0-9_]{8}/source$ ]] || return 1
  root="${physical%/source}"
  [ "$(owner_mode "$root" 2>/dev/null)" = "$(id -u):700" ] || return 1
  common="$(physical_path "$common" 2>/dev/null)" || return 1
  case "$common" in "$root"/*) ;; *) return 1 ;; esac
  # Common Git/hooks may live inside scratch while a persistent checkout
  # outside it shares them. SEEN_COMMON can hide that checkout later in the
  # sweep, so any linked-worktree registry (even stale/unknown) is persistent.
  [ ! -e "$common/worktrees" ] && [ ! -L "$common/worktrees" ] || return 1
  hooks="$(git -C "$dir" rev-parse --path-format=absolute --git-path hooks 2>/dev/null)" || return 1
  hooks="$(physical_path "$hooks" 2>/dev/null)" || return 1
  [ -d "$hooks" ] || return 1
  case "$hooks" in "$root"/*) return 0 ;; *) return 1 ;; esac
}

# GNU coreutils and the BSD userland (macOS) spell these reads differently: GNU
# `stat -c` and `realpath -e` exit 1 on a Mac, so every custody check above
# refused and every private fixture was counted as persistent coverage there.
# GNU is tried first, so a Linux host runs exactly the commands it ran before.
# Defined here, beside the checks, because the custody tests load this block.
physical_path() {
  realpath -e -- "$1" 2>/dev/null && return 0
  # BSD realpath has no -e; it already refuses a missing component.
  ! realpath -e -- / >/dev/null 2>&1 && realpath -- "$1"
}
owner_mode() {
  local out mode
  out="$(stat -c '%u:%a' -- "$1" 2>/dev/null)" && { printf '%s\n' "$out"; return 0; }
  # %Mp%Lp is special bits then permissions ("0700"); GNU %a drops the zero.
  out="$(stat -f '%u:%Mp%Lp' -- "$1" 2>/dev/null)" || return 1
  mode="${out#*:}"
  printf '%s:%s\n' "${out%%:*}" "${mode#0}"
}
physical_dir_of() {
  local dir
  dir="$(physical_path "$(dirname -- "$1")" 2>/dev/null)" || return 1
  printf '%s/%s\n' "${dir%/}" "$(basename -- "$1")"
}
owner_uid() {
  stat -c '%u' -- "$1" 2>/dev/null || stat -f '%u' -- "$1" 2>/dev/null
}

repo_label() {
  # A stable, topology-free name for a metric label: the repo name from any
  # remote URL. Basenames of checkouts are agent names under a *-wt/ tree and
  # would collide across repos.
  local url
  url="$(git -C "$1" config --get-regexp '^remote\..*\.url$' 2>/dev/null | awk 'NR==1{print $2}')"
  [ -n "$url" ] || { printf 'unknown'; return; }
  url="${url%.git}"
  printf '%s' "${url##*[/:]}" | tr -c 'A-Za-z0-9_.-' '_'
}

render_metrics() {
  echo "# HELP scrub_guard_repos_total Distinct public-remote repos the sweep discovered."
  echo "# TYPE scrub_guard_repos_total gauge"
  echo "scrub_guard_repos_total $repos"
  echo "# HELP scrub_guard_persistent_repos_total Public repos excluding proven private producer scratch clones. Unknown custody stays persistent."
  echo "# TYPE scrub_guard_persistent_repos_total gauge"
  echo "scrub_guard_persistent_repos_total $persistent_repos"
  echo "# HELP scrub_guard_ephemeral_repos_total Public producer scratch clones, still armed and checked for missing guards."
  echo "# TYPE scrub_guard_ephemeral_repos_total gauge"
  echo "scrub_guard_ephemeral_repos_total $ephemeral_repos"
  echo "# HELP scrub_guard_armed_total Discovered public repos whose pre-push hook is the current guard."
  echo "# TYPE scrub_guard_armed_total gauge"
  echo "scrub_guard_armed_total $armed"
  echo "# HELP scrub_guard_missing_total Discovered public repos with NO current guard. Alert on > 0."
  echo "# TYPE scrub_guard_missing_total gauge"
  echo "scrub_guard_missing_total $unarmed"
  echo "# HELP scrub_guard_excluded_total Checkouts skipped by a NAMED third-party exclusion, not by blindness."
  echo "# HELP scrub_guard_fixture_excluded_total Disposable owned test checkouts separately reported. Unknown custody stays in coverage."
  echo "# TYPE scrub_guard_fixture_excluded_total gauge"
  echo "scrub_guard_fixture_excluded_total ${fixture_excluded:-0}"
  echo "# TYPE scrub_guard_excluded_total gauge"
  echo "scrub_guard_excluded_total $excluded"
  echo "# HELP scrub_guard_internal_skipped_total Repos with no remote outside the internal forge."
  echo "# TYPE scrub_guard_internal_skipped_total gauge"
  echo "scrub_guard_internal_skipped_total $skipped"
  echo "# HELP scrub_guard_checkouts_scanned_total Working trees walked, including several sharing one repo."
  echo "# TYPE scrub_guard_checkouts_scanned_total gauge"
  echo "scrub_guard_checkouts_scanned_total $checkouts"
  echo "# HELP scrub_guard_source_current 1 if the neutral guard source matches the reviewed source."
  echo "# TYPE scrub_guard_source_current gauge"
  echo "scrub_guard_source_current $source_current"
  echo "# HELP scrub_guard_last_run_timestamp_seconds Unix time of the last completed sweep."
  echo "# TYPE scrub_guard_last_run_timestamp_seconds gauge"
  echo "scrub_guard_last_run_timestamp_seconds $(date +%s)"
  # COUNT per repo name, not one series per repo. Several distinct checkouts
  # legitimately share a repo NAME (four independent yupana clones, two
  # desire-path, two tapestry), and node_exporter DISCARDS THE WHOLE FILE on a
  # duplicate series — so the naive one-line-per-repo form would have silenced
  # every metric here at exactly the moment it had something to report.
  # Measured on the first real run: 18 unarmed collapsed to 12 names, 6 dupes.
  echo "# HELP scrub_guard_repo_unarmed Public repos of this name left without a current guard."
  echo "# TYPE scrub_guard_repo_unarmed gauge"
  printf '%s\n' ${unarmed_labels[@]+"${unarmed_labels[@]}"} \
    | sort | uniq -c \
    | while read -r n r; do [ -n "$r" ] && echo "scrub_guard_repo_unarmed{repo=\"$r\"} $n"; done
}

emit_metrics() {
  # Prometheus textfile. ABSOLUTE counts by design — see the header.
  #
  # TWO PUBLISH PATHS, AND THE SECOND ONE IS NOT OPTIONAL (sattler, 2026-09-05).
  # The first version gated on `[ -w "$dir" ]` alone. On this host the textfile
  # directory is root-owned and NOT writable while the .prom file inside it is
  # owned by the operator account and IS — the established shape, because collectors render to
  # /tmp and a `sudo mv` in the crontab does the one privileged step. So a
  # direct run against the real path found the DIRECTORY unwritable, printed
  # "not writable — coverage not published", and skipped a file it could have
  # written. Only runs that went through the render+sudo path published, and a
  # reader of the log could not tell that from a metric that never publishes at
  # all — the note said the coverage was absent when the coverage was fine.
  # That is this bead's own defect wearing a different hat: an instrument
  # reporting its own inability as the estate's condition.
  #
  # Rename first (atomic, needs a writable DIR). Failing that, write in place
  # when the FILE is writable — one small write of a pre-built buffer, so a
  # concurrent scrape sees whole content in practice, and node_exporter's own
  # node_textfile_scrape_error reports it if it ever does not. Only when
  # NEITHER works is the note true.
  # The text comes on stdin, so a reused receipt publishes the same way.
  local out="${SCRUB_GUARD_TEXTFILE:-$DEFAULT_TEXTFILE}"
  local dir tmp
  dir="$(dirname "$out")"
  tmp="$(mktemp)" || return 0
  cat > "$tmp"
  chmod 0644 "$tmp" 2>/dev/null
  if [ -d "$dir" ] && [ -w "$dir" ] && mv -f "$tmp" "$out" 2>/dev/null; then
    echo "  coverage published: $out"
  elif [ -f "$out" ] && [ -w "$out" ] && cat "$tmp" > "$out" 2>/dev/null; then
    rm -f "$tmp"
    echo "  coverage published in place (directory read-only, file writable): $out"
  else
    rm -f "$tmp"
    echo "  note: $out not writable — coverage not published"
  fi
}

arm_one() {
  local dir="$1" hook
  hook="$(hook_path "$dir")" || return 1
  mkdir -p "$(dirname "$hook")"
  ln -sfn "$LIVE_GUARD" "$hook"
  mkdir -p "$(dirname "$hook")/pre-push.d"
  ln -sfn "$LIVE_GITLEAKS" "$(dirname "$hook")/pre-push.d/50-gitleaks"
}

is_armed() {
  local dir="$1" hook target
  hook="$(hook_path "$dir")" || return 1
  [ -L "$hook" ] || return 1
  target="$(readlink -f "$hook")" || return 1
  # readlink -f returns the physical path, so compare it with the physical form of
  # the live directory: a HOME below a linked directory (macOS /var is a link to
  # /private/var) read every armed hook as UNARMED. The file itself stays exact.
  [ "$target" = "$(physical_dir_of "$LIVE_GUARD")" ] || return 1
  [ -x "$target" ] && [ ! -w "$target" ] || return 1
  cmp -s "$GUARD" "$target" || return 1
  # The credential scan is part of "armed": a repo with the scrub but without the
  # gitleaks link pushes secrets unchecked, so it must count as UNARMED.
  local gl
  gl="$(dirname "$hook")/pre-push.d/50-gitleaks"
  [ -L "$gl" ] && [ "$(readlink -f "$gl")" = "$(physical_dir_of "$LIVE_GITLEAKS")" ] && cmp -s "$GITLEAKS_HOOK" "$LIVE_GITLEAKS"
}

if [ "${1:-}" = "--selftest" ]; then
  tmp=$(mktemp -d); trap 'rm -rf "$tmp"' EXIT
  export SCRUB_GUARD_TEXTFILE="$tmp/metrics/scrub_guard.prom"
  export SCRUB_GUARD_STATE_DIR="$tmp/state"  # never the host's own receipt
  mkdir -p "$tmp/metrics"
  # HERMETIC, OR IT IS NOT A TEST YOU CAN WIRE INTO CI.
  # The in-process arms below pass their own `re`, but every SUB-INVOCATION
  # re-reads the config from $HOME and REFUSES when internal_host_re is absent —
  # arming nothing and reporting it politely. So this selftest passed on a
  # developer box purely because the deployed scrub-patterns.conf happened to
  # exist there, and failed three assertions under `env -i` with a clean HOME.
  # Measured before wiring it into CI, which is the only reason it was found:
  # the whole point of adding it to CI is that it runs somewhere I do not control.
  # patterns= too: the guard refuses a file that names none, and the installer
  # asks the guard before arming anything.
  printf 'internal_host_re=forge\.invalid\npatterns=[a-z0-9-]+\\.invalid\\b\n' > "$tmp/scrub-patterns.conf"
  export SCRUB_PATTERNS_FILE="$tmp/scrub-patterns.conf"
  SOURCE_DIR="$tmp/neutral-source"
  LIVE_GUARD="$SOURCE_DIR/pre-push-scrub-guard.sh"
  LIVE_GITLEAKS="$SOURCE_DIR/pre-push-gitleaks.sh"
  re='forge\.invalid'
  fail=0
  # A "public" repo: remote on a non-invalid host.
  git init -q "$tmp/pub"; git -C "$tmp/pub" remote add origin https://example.com/x.git
  # An "internal" repo: remote on the reserved internal forge only.
  git init -q "$tmp/int"; git -C "$tmp/int" remote add origin ssh://git@forge.invalid/x.git
  # A repo with no remote.
  git init -q "$tmp/bare"
  is_public "$tmp/pub" "$re" && echo "ok   public repo detected" || { echo "FAIL public missed"; fail=1; }
  is_public "$tmp/int" "$re" && { echo "FAIL internal treated as public"; fail=1; } || echo "ok   internal repo skipped"
  is_public "$tmp/bare" "$re" && { echo "FAIL no-remote treated as public"; fail=1; } || echo "ok   no-remote skipped"
  publish_source || { echo "FAIL neutral source publish"; exit 1; }
  arm_one "$tmp/pub" || { echo "FAIL public repo arm"; exit 1; }
  if is_armed "$tmp/pub"; then
    echo "ok   by-reference hook is current and locked"
  else
    echo "FAIL by-reference hook did not arm"; fail=1
  fi

  # Recreate the old defect: replace the link with a byte-identical copy. It
  # passes the guard's own behavioural selftest, but installation validation
  # must reject it because it can now rot independently.
  pub_hook="$(hook_path "$tmp/pub")"
  rm -f "$pub_hook"
  cp "$LIVE_GUARD" "$pub_hook"
  chmod 0755 "$pub_hook"
  if is_armed "$tmp/pub"; then
    echo "FAIL stale copied hook reported armed"; fail=1
  else
    echo "ok   stale copied hook is detected"
  fi

  # A changed reviewed source without republishing must also go red. This is
  # the cadence acceptance: source drift cannot hide behind healthy symlinks.
  GUARD="$tmp/reviewed-new"
  cp "$LIVE_GUARD" "$GUARD"
  chmod u+w "$GUARD"
  printf '\n# synthetic source update\n' >> "$GUARD"
  arm_one "$tmp/pub"
  if is_armed "$tmp/pub"; then
    echo "FAIL unpublished source change reported current"; fail=1
  else
    echo "ok   unpublished source change is detected"
  fi
  # ── MULTI-ROOT DISCOVERY ────────────────────────────────────
  # The arms above all call arm_one on a known path, so NONE of them exercise
  # the discovery loop — which is exactly why a single default root sat here
  # unnoticed while ~/workspace went unswept and the summary reported green.
  # A selftest that never asks "did you FIND it" cannot catch a blind sweep.
  #
  # Two throwaway roots, one public repo in each. The sweep must see BOTH, and
  # must report a nonzero repos-seen — a scan of nothing also prints 0 unarmed.
  mkdir -p "$tmp/rootA" "$tmp/rootB"
  git init -q "$tmp/rootA/alpha"; git -C "$tmp/rootA/alpha" remote add origin https://example.com/a.git
  git init -q "$tmp/rootB/beta";  git -C "$tmp/rootB/beta"  remote add origin https://example.com/b.git
  sweep=$("$SELF/install-scrub-guard.sh" --root "$tmp/rootA" --root "$tmp/rootB" --check 2>&1)
  if printf '%s' "$sweep" | grep -q 'alpha' && printf '%s' "$sweep" | grep -q 'beta'; then
    echo "ok   discovery reaches BOTH roots (repeatable --root)"
  else
    echo "FAIL a repo outside the first root was not discovered"; fail=1
  fi
  if printf '%s' "$sweep" | grep -qE 'public: [1-9]'; then
    echo "ok   sweep reports a nonzero public-repo count (a scan of nothing cannot pass)"
  else
    echo "FAIL sweep did not report a public-repo count"; fail=1
  fi
  # The DEFAULT must be $HOME, or the fix is a flag nobody passes rather than a
  # behaviour change — and $HOME is what subsumes ~/gt, ~/workspace and ~/src,
  # the three roots the earlier fix had to name one at a time. Checked against the
  # source text because DEFAULT_ROOTS is not assigned this early in the script.
  if grep -q '^DEFAULT_ROOTS=("\$HOME")$' "$SELF/install-scrub-guard.sh"; then
    echo "ok   default root is \$HOME (subsumes gt / workspace / src)"
  else
    echo "FAIL default root is not \$HOME"; fail=1
  fi

  # ── DEPTH: A REPO WHOSE ONLY CHECKOUT IS A WORKTREE ─────────
  # THE regression. Every arm above, and every discovery assertion above, uses a
  # repo sitting one level under its root — which is why a one-level glob passed
  # this selftest for weeks while five public camayoc checkouts and one
  # desire-path checkout were invisible to the real sweep. The fixture is the
  # real shape: the repository lives OUTSIDE the swept root and the only thing
  # inside it is a linked worktree two levels down, whose .git is a FILE.
  mkdir -p "$tmp/outside" "$tmp/wtroot"
  git init -q "$tmp/outside/proj"
  git -C "$tmp/outside/proj" remote add origin https://example.com/proj.git
  git -C "$tmp/outside/proj" -c user.email=s@t -c user.name=s commit -q --allow-empty -m seed
  git -C "$tmp/outside/proj" worktree add -q -b wt/agentx "$tmp/wtroot/proj-wt/agentx" 2>/dev/null

  # NEGATIVE CONTROL: prove the fixture actually reproduces the bug. If a .git
  # existed one level under the root, the old glob would have found it and this
  # test would pass for the wrong reason.
  if [ -e "$tmp/wtroot/proj-wt/.git" ]; then
    echo "FAIL fixture does not reproduce the depth bug (a depth-1 .git exists)"; fail=1
  else
    echo "ok   fixture has no depth-1 .git (the old glob would find nothing here)"
  fi

  "$SELF/install-scrub-guard.sh" --root "$tmp/wtroot" >/dev/null 2>&1
  common="$(git -C "$tmp/wtroot/proj-wt/agentx" rev-parse --path-format=absolute --git-common-dir 2>/dev/null)"
  if [ -L "$common/hooks/pre-push" ]; then
    echo "ok   worktree-only repo two levels deep is DISCOVERED and armed"
  else
    echo "FAIL worktree-only repo two levels deep was not armed"; fail=1
  fi

  # ── THE COVERAGE METRIC ───────────────────────────────────────────────────
  # It must exist, and it must carry ABSOLUTE counts. A ratio would have read
  # 32/32 = 100% while those six repos were invisible.
  m="$SCRUB_GUARD_TEXTFILE"
  if [ -s "$m" ] && grep -q '^scrub_guard_missing_total ' "$m" \
     && grep -q '^scrub_guard_repos_total ' "$m" \
     && grep -q '^scrub_guard_excluded_total ' "$m"; then
    echo "ok   coverage metric published with absolute counts"
  else
    echo "FAIL coverage metric missing or incomplete"; fail=1
  fi
  if grep -qE '^scrub_guard_repos_total [1-9]' "$m"; then
    echo "ok   the worktree-only repo is IN the denominator"
  else
    echo "FAIL the worktree-only repo is not counted in scrub_guard_repos_total"; fail=1
  fi

  # NO DUPLICATE SERIES, EVER. node_exporter discards an entire textfile that
  # contains one, so a duplicate would blank every metric above at precisely the
  # moment the sweep had something to report — the metric would fail in the same
  # reassuring direction as the sweep it exists to watch. Measured on the first
  # real host run: 18 unarmed repos collapsed to 12 distinct names, 6 duplicates.
  dupes=$(grep -v '^#' "$m" | awk '{print $1}' | sort | uniq -d)
  if [ -z "$dupes" ]; then
    echo "ok   metric file has no duplicate series"
  else
    echo "FAIL duplicate series would make node_exporter drop the file: $dupes"; fail=1
  fi

  # A DENOMINATOR OF ZERO MUST BE PUBLISHED AS ZERO, NOT OMITTED. This is the
  # whole point of the metric: an absent series is invisible in Prometheus,
  # whereas scrub_guard_repos_total dropping to 0 — or from 84 to 30 — is the
  # alertable event that a tree has gone out of the sweep's sight. A metric that
  # only appears when there is something to report cannot report disappearance.
  mkdir -p "$tmp/emptyroot"
  "$SELF/install-scrub-guard.sh" --root "$tmp/emptyroot" >/dev/null 2>&1
  if grep -q '^scrub_guard_repos_total 0$' "$m"; then
    echo "ok   an empty sweep publishes repos_total 0 (disappearance is visible)"
  else
    echo "FAIL an empty sweep did not publish a zero denominator"; fail=1
  fi

  # ── PUBLISHING INTO A ROOT-OWNED DIRECTORY (sattler, 2026-09-05) ──────────
  # The real textfile directory is root-owned and NOT writable; the .prom file
  # inside it is owned by the operator account and IS. The first gate tested the directory only,
  # so a direct run printed "not writable — coverage not published" over a file
  # it could have written, and every metric assertion above still PASSED —
  # because they all run against a tmp dir the selftest itself created writable.
  # A test that only ever exercises the easy permission shape cannot see this.
  mkdir -p "$tmp/rodir"
  : > "$tmp/rodir/scrub_guard.prom"
  chmod 0644 "$tmp/rodir/scrub_guard.prom"
  chmod a-w "$tmp/rodir"
  out=$(SCRUB_GUARD_TEXTFILE="$tmp/rodir/scrub_guard.prom" \
        "$SELF/install-scrub-guard.sh" --root "$tmp/emptyroot" 2>&1)
  chmod u+w "$tmp/rodir"
  if grep -q '^scrub_guard_repos_total ' "$tmp/rodir/scrub_guard.prom" 2>/dev/null; then
    echo "ok   publishes into an existing writable file inside a read-only dir"
  else
    echo "FAIL a writable target file inside a read-only dir was not published"; fail=1
  fi
  if printf '%s' "$out" | grep -q 'coverage not published'; then
    echo "FAIL claimed 'coverage not published' about a file it could write"; fail=1
  else
    echo "ok   does not claim 'not published' about a file it can write"
  fi
  # And the note must still be TRUE when neither path works.
  mkdir -p "$tmp/nodir"; chmod a-w "$tmp/nodir"
  out=$(SCRUB_GUARD_TEXTFILE="$tmp/nodir/absent.prom" \
        "$SELF/install-scrub-guard.sh" --root "$tmp/emptyroot" 2>&1)
  chmod u+w "$tmp/nodir"
  if printf '%s' "$out" | grep -q 'coverage not published'; then
    echo "ok   the note is still emitted when nothing is writable"
  else
    echo "FAIL a genuinely unwritable target was reported as published"; fail=1
  fi

  # ── A SCOPED RUN NEVER OVERWRITES THE FLEET GAUGE ─────────
  # Arming ONE new repo with --root published "1 repo" as the host's coverage and
  # fired a false ScrubGuardCoverageShrinking. Stand a pre-seeded file in for the
  # fleet gauge and prove a --root run leaves it byte-identical, while the
  # default-roots sweep still publishes (the control) and an explicit
  # SCRUB_GUARD_TEXTFILE is still honoured for a scoped run.
  mkdir -p "$tmp/fleet"
  printf 'scrub_guard_repos_total 80\n' > "$tmp/fleet/scrub_guard.prom"
  before=$(sha256sum "$tmp/fleet/scrub_guard.prom")
  out=$(env -u SCRUB_GUARD_TEXTFILE SCRUB_GUARD_DEFAULT_TEXTFILE="$tmp/fleet/scrub_guard.prom" \
        "$SELF/install-scrub-guard.sh" --root "$tmp/emptyroot" 2>&1)
  if [ "$(sha256sum "$tmp/fleet/scrub_guard.prom")" = "$before" ] \
     && printf '%s' "$out" | grep -q 'fleet coverage NOT published'; then
    echo "ok   a --root run leaves the fleet gauge byte-identical and says so"
  else
    echo "FAIL a scoped --root run overwrote (or silently skipped) the fleet gauge"; fail=1
  fi
  mkdir -p "$tmp/scopedhome"
  env -u SCRUB_GUARD_TEXTFILE SCRUB_GUARD_DEFAULT_TEXTFILE="$tmp/fleet/scrub_guard.prom" \
      HOME="$tmp/scopedhome" "$SELF/install-scrub-guard.sh" >/dev/null 2>&1
  if [ "$(sha256sum "$tmp/fleet/scrub_guard.prom")" != "$before" ] \
     && grep -q '^scrub_guard_last_run_timestamp_seconds' "$tmp/fleet/scrub_guard.prom"; then
    echo "ok   CONTROL: a default-roots sweep still publishes the fleet gauge"
  else
    echo "FAIL the default-roots sweep no longer publishes (the fix went too far)"; fail=1
  fi
  rm -f "$tmp/metrics/explicit.prom"
  SCRUB_GUARD_TEXTFILE="$tmp/metrics/explicit.prom" \
      "$SELF/install-scrub-guard.sh" --root "$tmp/emptyroot" >/dev/null 2>&1
  if [ -s "$tmp/metrics/explicit.prom" ]; then
    echo "ok   an explicit SCRUB_GUARD_TEXTFILE is honoured for a scoped run"
  else
    echo "FAIL a scoped run with an explicit textfile published nothing"; fail=1
  fi

  # ── NAMED EXCLUSIONS ARE COUNTED, NEVER SILENTLY DROPPED ──────────────────
  # An uncounted skip is the defect this whole file is about, one layer down.
  # A BROKEN HOOK MUST DECIDE THE EXIT CODE, AND PAGE. With a directory
  # where the hook belongs, `ln -sfn` links INSIDE it and succeeds: the arming run
  # said "armed (installed)" and exited 0 over an unguarded public repo.
  bh="$tmp/brokenhome"; mkdir -p "$bh"
  git init -q "$bh/pub"; git -C "$bh/pub" remote add origin https://example.com/b.git
  guard_run() {
    env -u SCRUB_GUARD_STATE_DIR -u SCRUB_GUARD_SOURCE_DIR HOME="$bh" \
      SCRUB_GUARD_TEXTFILE="$tmp/metrics/reuse.prom" "$SELF/install-scrub-guard.sh" "$@" 2>&1
  }
  # The schedule's shape: arm, ignore its status, then page on what --check returns.
  scheduled() { guard_run >/dev/null; guard_run --check >/dev/null || echo PAGED; }
  expect() { if [ "$2" = "$3" ]; then echo "ok   $1"; else echo "FAIL $1 (got $2, want $3)"; fail=1; fi; }
  reused() { guard_run --check | grep -c 'reusing the clean sweep'; }

  hooks="$bh/pub/.git/hooks"; rm -f "$hooks/pre-push"; mkdir -p "$hooks/pre-push"
  out=$(guard_run); expect "arming over a broken hook exits nonzero" "$?" 1
  expect "...and reports it UNARMED" "$(printf '%s' "$out" | grep -c 'UNARMED  pub')" 1
  expect "...and leaves no receipt" "$([ -e "$bh/.local/state/shantytown-guard/clean-sweep" ] && echo receipt)" ""
  expect "...and the scheduled pair pages" "$(scheduled)" PAGED
  rm -rf "$hooks/pre-push"
  expect "the scheduled pair is quiet once the hook is repaired" "$(scheduled)" ""

  guard_run >/dev/null; rm -f "$tmp/metrics/reuse.prom"
  expect "--check reuses a fresh clean sweep" "$(reused)" 1
  expect "...and publishes its coverage" "$(grep -c '^scrub_guard_armed_total 1$' "$tmp/metrics/reuse.prom" 2>/dev/null)" 1
  expect "a scoped --check never reuses" "$(guard_run --root "$bh" --check | grep -c 'reusing the clean sweep')" 0
  expect "an expired receipt is not reused" "$(SCRUB_GUARD_RECEIPT_MAX_AGE=0 reused)" 0
  expect "a due daily check walks everything" "$(SCRUB_GUARD_FULL_CHECK_EVERY=0 reused)" 0
  rm -f "$bh/.local/state/shantytown-guard/last-full-check"
  expect "a missing daily check walks everything" "$(reused)" 0
  expect "...and that walk satisfies it" "$(reused)" 1
  cp "$tmp/scrub-patterns.conf" "$tmp/conf.keep"; echo '# changed' >> "$tmp/scrub-patterns.conf"
  expect "a changed config is not covered by the receipt" "$(reused)" 0
  mv "$tmp/conf.keep" "$tmp/scrub-patterns.conf"
  # A check that finds a gap disproves the receipt for every later check.
  for scope in "" "--root $bh"; do
    guard_run >/dev/null; rm -f "$hooks/pre-push"
    # shellcheck disable=SC2086 # an empty scope must vanish
    SCRUB_GUARD_RECEIPT_MAX_AGE=0 guard_run $scope --check >/dev/null
    guard_run --check >/dev/null
    expect "a failed ${scope:+scoped }--check withdraws the receipt" "$?" 1
  done
  # A sweep that dies must not leave the previous clean result behind.
  guard_run >/dev/null; rm -f "$hooks/pre-push"; mkdir "$hooks/pre-push"; guard_run >/dev/null
  expect "a failed sweep withdraws the earlier receipt" "$(scheduled)" PAGED

  EXCLUDE_PREFIXES=("$tmp/vendorland/")
  if is_excluded "$tmp/vendorland/plugin" && ! is_excluded "$tmp/outside/proj"; then
    echo "ok   exclusion matches its prefix and nothing else"
  else
    echo "FAIL exclusion prefix matching is wrong"; fail=1
  fi
  if printf '%s' "$sweep" | grep -q 'third-party excluded:'; then
    echo "ok   the summary states the excluded count and the prefixes"
  else
    echo "FAIL the summary does not report exclusions"; fail=1
  fi

  # Owned disposable fixture repos do not participate in fleet coverage.
  fh="$tmp/fixture-custody-home"
  fr="$fh/.cache/aegis-metric-fixtures/suite-abcd1234"
  mkdir -p "$fr/private" "$fh/regular" "$fh/.cache/aegis-metric-fixtures-lookalike/suite-abcd1234/repo"
  chmod 700 "$fr"
  git init -q "$fr/private"
  git -C "$fr/private" remote add origin https://github.com/example/owned.git
  git init -q "$fh/regular"
  git -C "$fh/regular" remote add origin https://github.com/example/regular.git
  git -C "$fh/regular" -c user.name=test -c user.email=test@example.org commit --allow-empty -qm initial
  git -C "$fh/regular" worktree add -q "$fr/shared" -b owned-test
  ln -s "$fh/regular" "$fr/escaped"
  if HOME="$fh" is_owned_metric_fixture "$fr/private" \
     && ! HOME="$fh" is_owned_metric_fixture "$fh/regular" \
     && ! HOME="$fh" is_owned_metric_fixture "$fr/shared" \
     && ! HOME="$fh" is_owned_metric_fixture "$fr/escaped" \
     && ! HOME="$fh" is_owned_metric_fixture "$fh/.cache/aegis-metric-fixtures-lookalike/suite-abcd1234/repo"; then
    echo "ok   owned fixture excluded; regular/shared/symlink/lookalike stay in coverage"
  else
    echo "FAIL fixture exclusion custody boundary"; fail=1
  fi
  # Git common storage does not prove the effective core.hooksPath.
  git -C "$fr/private" config core.hooksPath "$fh/regular/.git/hooks"
  if ! HOME="$fh" is_owned_metric_fixture "$fr/private"; then
    echo "ok   external absolute core.hooksPath stays in coverage"
  else
    echo "FAIL external effective hooks were excluded"; fail=1
  fi
  git -C "$fr/private" config core.hooksPath '../../../../regular/.git/hooks'
  if [ "$(physical_path "$(git -C "$fr/private" rev-parse --path-format=absolute --git-path hooks)")" = "$fh/regular/.git/hooks" ] \
     && ! HOME="$fh" is_owned_metric_fixture "$fr/private"; then
    echo "ok   actual external relative core.hooksPath stays in coverage"
  else
    echo "FAIL relative effective hook escape excluded"; fail=1
  fi
  git -C "$fr/private" config core.hooksPath unknown-missing-hooks
  if ! HOME="$fh" is_owned_metric_fixture "$fr/private"; then
    echo "ok   missing effective hooks stay in coverage"
  else
    echo "FAIL unknown effective hooks excluded"; fail=1
  fi
  ln -s "$fh/regular/.git/hooks" "$fr/private/escaped-hooks"
  git -C "$fr/private" config core.hooksPath escaped-hooks
  if ! HOME="$fh" is_owned_metric_fixture "$fr/private"; then
    echo "ok   physical hook-directory symlink escape stays in coverage"
  else
    echo "FAIL symlink effective hook escape excluded"; fail=1
  fi
  mkdir -p "$fr/private/private-hooks"
  git -C "$fr/private" config core.hooksPath private-hooks
  if HOME="$fh" is_owned_metric_fixture "$fr/private"; then
    echo "ok   explicit private effective hooks remain a fixture"
  else
    echo "FAIL known private hooks were not excluded"; fail=1
  fi
  git -C "$fr/private" config --unset core.hooksPath
  if ! HOME="$fh" is_owned_metric_fixture "$fr/private"; then
    echo "FAIL restored positive fixture exclusion"; fail=1
  fi
  git init -q "$fr/redirected"
  git -C "$fr/redirected" remote add origin https://github.com/example/redirected.git
  git -C "$fr/redirected" config core.hooksPath "$fh/regular/.git/hooks"
  chmod 755 "$fr"
  if ! HOME="$fh" is_owned_metric_fixture "$fr/private"; then
    echo "ok   unknown/nonprivate fixture custody stays in coverage"
  else
    echo "FAIL nonprivate fixture was excluded"; fail=1
  fi
  chmod 700 "$fr"
  fst="$tmp/fixture-census.prom"
  fslog="$(HOME="$fh" SCRUB_PATTERNS_FILE="$tmp/scrub-patterns.conf" SCRUB_GUARD_TEXTFILE="$fst" SCRUB_GUARD_SOURCE_DIR="$tmp/src" \
    "$SELF/install-scrub-guard.sh" --root "$fh" 2>&1)"
  if printf '%s' "$fslog" | grep -q 'owned metric fixtures excluded: 1 ' \
     && grep -q '^scrub_guard_fixture_excluded_total 1$' "$fst" \
     && grep -q '^scrub_guard_repos_total 2$' "$fst"; then
    echo "ok   exact fixture count reported separately with ordinary and redirected-hooks coverage preserved"
  else
    echo "FAIL fixture family reporting"; printf "%s\n" "$fslog"; cat "$fst"; fail=1
  fi

  # Only dependency caches inside managed test homes inherit the exclusion.
  fixture_home="$tmp/exclusion-home"
  nested="$fixture_home/.cache/aegis-metric-fixtures/suite-test/home-escape-test"
  if HOME="$fixture_home" is_excluded "$nested/.cache/pre-commit/repo-test" \
     && ! HOME="$fixture_home" is_excluded "$nested/public-repo" \
     && ! HOME="$fixture_home" is_excluded "$fixture_home/work/home-escape-test/.cache/pre-commit/public" \
     && ! HOME="$fixture_home" is_excluded "$nested/.cache/other/public"; then
    echo "ok   managed test dependency cache excluded; all other repo controls retained"
  else
    echo "FAIL managed test dependency cache exclusion escaped its scope"; fail=1
  fi

  # A re-run must republish a stale GITLEAKS copy even when the scrub guard is
  # current: that is how an installed guard picks up a fix to the gitleaks hook.
  gh_home="$tmp/gitleaks-refresh-home"; gl_src="$tmp/gitleaks-refresh-src"
  git init -q "$gh_home/pub"; git -C "$gh_home/pub" remote add origin https://example.com/g.git
  refresh() {
    HOME="$gh_home" SCRUB_GUARD_SOURCE_DIR="$gl_src" "$SELF/install-scrub-guard.sh" --root "$gh_home" "$@" 2>&1
  }
  refresh >/dev/null
  chmod u+w "$gl_src/pre-push-gitleaks.sh"
  printf '\n# the copy an older install published\n' >> "$gl_src/pre-push-gitleaks.sh"
  chmod a-w "$gl_src/pre-push-gitleaks.sh"
  gl_check="$(refresh --check)"  # exits 1 while the repo reads unarmed: not a pipe
  if printf '%s' "$gl_check" | grep -qF "SOURCE STALE  $gl_src/pre-push-gitleaks.sh"; then
    echo "ok   stale published gitleaks hook is reported by --check"
  else
    echo "FAIL stale published gitleaks hook not reported"; printf '%s\n' "$gl_check"; fail=1
  fi
  refresh >/dev/null
  if cmp -s "$SELF/pre-push-gitleaks.sh" "$gl_src/pre-push-gitleaks.sh" \
     && [ "$(readlink -f "$gh_home/pub/.git/hooks/pre-push.d/50-gitleaks")" = "$(physical_dir_of "$gl_src/pre-push-gitleaks.sh")" ]; then
    echo "ok   re-run republishes the gitleaks hook every armed repo links to"
  else
    echo "FAIL re-run left the published gitleaks hook stale"; fail=1
  fi

  [ "$fail" -eq 0 ] && echo "selftest PASSED" || echo "selftest FAILED"
  exit "$fail"
fi

# DEFAULT ROOTS ARE PLURAL. This was a single ROOT defaulting to
# the dir holding sibling repos — i.e. ~/gt — and NOTHING ELSE WAS EVER SWEPT.
# Public-remote repos also live under ~/workspace, and on 2026-08-31 all 13 of
# them were unarmed while the default sweep reported a clean 16 armed / 0 unarmed:
#
#     --check                      public armed: 16   unarmed:  0   EXIT 0
#     --check --root ~/workspace   public armed:  0   unarmed: 13   EXIT 1
#
# 16-for-16 was a true number and a green report that was structurally blind to a
# whole tree. ~/workspace/gastown is a PUBLIC repo and had no pre-push
# hook at all; a push went to it that day with no scrub guard in the path.
#
# A default you must remember to override is the thing that failed here, so the
# fix is to sweep both by default rather than to document the flag harder.
# --root is now REPEATABLE and REPLACES the defaults when given, so an explicit
# invocation still means exactly what it says.
# The roots are NAMED, not derived from where this file happens to sit. The old
# default was `dirname(dirname($SELF))`, so the sweep followed the SCRIPT: run
# from the canonical ~/gt/shantytown it swept ~/gt, but run from a worktree at
# ~/gt/shantytown-wt/<agent> it swept ~/gt/shantytown-wt — a tree of worktrees —
# and reported a confident green about the wrong thing. Measured 2026-08-31 while
# fixing the ~/workspace hole; same defect class, found only because this version
# prints the roots it swept.
#
# Script-relative survives only as a LAST RESORT, used when neither named root
# exists on this host. Keeping it in the normal list would reinstate the very
# location-dependence described above: run from a worktree it appends a tree of
# worktrees, so the sweep's scope would again depend on which copy you invoked.
# The list is de-duplicated by real path.
# ONE ROOT, AND IT IS $HOME. The previous list — ~/gt, ~/workspace,
# ~/src — was itself the second attempt at naming the right places, and it was
# wrong again: it named the right TREES and still missed six public checkouts,
# because the miss was in DEPTH, not in breadth. Naming a fourth root would fix
# the six we happened to stumble into and nothing else. $HOME plus an unbounded
# depth is the only scope a new checkout cannot appear outside of without leaving
# the account. Measured: the full walk costs ~0.3s and finds ~300 checkouts.
DEFAULT_ROOTS=("$HOME")
FALLBACK_ROOT="$(dirname "$(dirname "$SELF")")"
# The FLEET coverage gauge. SCRUB_GUARD_DEFAULT_TEXTFILE exists only so the
# selftest can stand in for it; operators override with SCRUB_GUARD_TEXTFILE.
DEFAULT_TEXTFILE="${SCRUB_GUARD_DEFAULT_TEXTFILE:-/var/lib/node_exporter/textfile/scrub_guard.prom}"
ROOTS=()
CHECK=0
SCOPED=0
while [ $# -gt 0 ]; do
  case "$1" in
    --root)  ROOTS+=("$2"); SCOPED=1; shift 2 ;;
    --check) CHECK=1; shift ;;
    *) echo "unknown arg: $1" >&2; exit 64 ;;
  esac
done
[ ${#ROOTS[@]} -eq 0 ] && ROOTS=("${DEFAULT_ROOTS[@]}")

# A root that does not exist is skipped quietly (not every host has ~/workspace),
# but a root that exists and holds NO repo at all is reported: silence there is
# indistinguishable from the blindness this change exists to remove.
kept=()
for r in "${ROOTS[@]}"; do
  [ -d "$r" ] || continue
  r=$(cd "$r" 2>/dev/null && pwd -P) || continue
  dup=0
  for k in ${kept[@]+"${kept[@]}"}; do [ "$k" = "$r" ] && dup=1 && break; done
  [ "$dup" -eq 0 ] && kept+=("$r")
done
if [ ${#kept[@]} -eq 0 ] && [ -d "$FALLBACK_ROOT" ]; then
  echo "⚠ neither default root exists; falling back to $FALLBACK_ROOT" >&2
  kept=("$(cd "$FALLBACK_ROOT" && pwd -P)")
fi
if [ ${#kept[@]} -eq 0 ]; then
  echo "no sweepable root exists (looked in: ${ROOTS[*]})" >&2
  exit 1
fi
ROOTS=("${kept[@]}")

# Ask the guard itself whether the patterns file is usable, so --check and a push
# cannot disagree: a file the guard would refuse a push over arms nothing here.
if ! cfg_line=$(bash "$GUARD" --check-unconfigured 2>&1 >/dev/null); then
  printf '%s\n' "$cfg_line" >&2
  echo "  Nothing armed; installed guards refuse every push until this is fixed." >&2
  exit 1
fi
case "$cfg_line" in
  *"explicitly off"*) printf '%s\n' "$cfg_line" >&2; echo "  Nothing to arm." >&2; exit 0 ;;
esac

RE="$(internal_re)"
if [ -z "$RE" ]; then
  echo "⚠ no internal_host_re in $CONF — cannot tell internal from public." >&2
  echo "  Regenerate it (policy/emit-scrub-config.py) and re-run. Nothing armed." >&2
  exit 1
fi

# Both published hooks decide "current": a fix to the gitleaks hook alone left the
# scrub guard byte-identical, so a re-run skipped the publish and every armed repo
# kept linking to the old gitleaks copy.
live_current() {  # $1 reviewed source, $2 published copy
  [ -x "$2" ] && [ ! -w "$2" ] && cmp -s "$1" "$2"
}
source_current=0
if live_current "$GUARD" "$LIVE_GUARD" && live_current "$GITLEAKS_HOOK" "$LIVE_GITLEAKS"; then
  source_current=1
elif [ "$CHECK" -eq 1 ]; then
  live_current "$GUARD" "$LIVE_GUARD" || echo "  SOURCE STALE  $LIVE_GUARD" >&2
  live_current "$GITLEAKS_HOOK" "$LIVE_GITLEAKS" || echo "  SOURCE STALE  $LIVE_GITLEAKS" >&2
else
  publish_source || { echo "failed to publish locked guard source" >&2; exit 1; }
  source_current=1
fi

if [ "$SCOPED" -eq 0 ]; then
  if [ "$CHECK" -eq 0 ]; then
    rm -f "$RECEIPT"  # a sweep that dies part-way leaves nothing to reuse
  elif [ "$source_current" -eq 1 ] && reusable_receipt; then
    read -r _ at _ < "$RECEIPT"
    echo "  reusing the clean sweep that finished $(( $(date +%s) - at ))s ago: every public repo verified armed"
    tail -n +2 "$RECEIPT" | emit_metrics
    exit 0
  fi
fi

unarmed=0 armed=0 skipped=0 repos=0 checkouts=0 excluded=0 fixture_excluded=0
persistent_repos=0 ephemeral_repos=0
unarmed_labels=()
declare -A SEEN_COMMON=()

for ROOT in "${ROOTS[@]}"; do
  printf "  [%s]\n" "$ROOT"
  while IFS= read -r dir; do
    [ -n "$dir" ] || continue
    checkouts=$((checkouts+1))
    if is_owned_metric_fixture "$dir" || is_owned_pytest_fixture "$dir"; then
      fixture_excluded=$((fixture_excluded+1)); continue
    fi
    if is_excluded "$dir"; then
      excluded=$((excluded+1)); continue
    fi
    # DEDUPE BY REPOSITORY, NOT BY CHECKOUT. Linked worktrees share one hooks
    # directory, so arming any one of them arms all — but the repo must still be
    # FOUND, and a repo whose only checkout is a worktree is found only here.
    common="$(git -C "$dir" rev-parse --path-format=absolute --git-common-dir 2>/dev/null)" || continue
    [ -n "${SEEN_COMMON[$common]:-}" ] && continue
    SEEN_COMMON[$common]=1

    if ! is_public "$dir" "$RE"; then
      skipped=$((skipped+1)); continue
    fi
    repos=$((repos+1))
    if is_ephemeral_producer_checkout "$dir" "$common"; then
      ephemeral_repos=$((ephemeral_repos+1))
    else
      persistent_repos=$((persistent_repos+1))
    fi
    name="${dir#$HOME/}"
    if [ "$source_current" -eq 1 ] && is_armed "$dir"; then
      printf "  armed    %s\n" "$name"; armed=$((armed+1)); continue
    fi
    if [ "$CHECK" -eq 1 ]; then
      printf "  UNARMED  %s\n" "$name"
      note_unarmed "$dir"
    elif arm_one "$dir" && is_armed "$dir"; then
      printf "  armed    %s (installed)\n" "$name"; armed=$((armed+1))
    else
      printf "  UNARMED  %s (arm FAILED, or did not take effect)\n" "$name"
      note_unarmed "$dir"
    fi
  done < <(find_checkouts "$ROOT")
done

echo
# Name the roots AND the depth in the summary. A count with no scope is what
# made "16 armed, 0 unarmed" read as "the host is covered" and
# "51 seen, 0 unarmed" read the same way while six public repos were invisible.
# Both numbers were true; neither could state what it did not
# look at. Print the denominator's provenance next to the denominator.
echo "  roots swept: ${ROOTS[*]} (any depth)"
echo "  checkouts scanned: $checkouts   third-party excluded: $excluded (${EXCLUDE_PREFIXES[*]}; managed test HOME pre-commit caches)"
echo "  owned metric fixtures excluded: $fixture_excluded (private metric suites or pytest generations, owned physical roots, hooks contained)"
echo "  distinct repos: $((repos + skipped))   public: $repos   internal/none: $skipped"
echo "  public armed: $armed   unarmed: $unarmed"
echo "  public persistent: $persistent_repos   ephemeral producer clones (still armed): $ephemeral_repos"
# A --root run sees only its roots, so its counts are NOT the estate's coverage.
# Publishing them to the fleet gauge reported "1 repo" for the whole host the
# moment someone armed a single new repo (a false
# ScrubGuardCoverageShrinking). A scoped run publishes only where it is TOLD
# to. It also leaves last_run_timestamp alone, so a sweep that silently became
# scoped ages out through ScrubGuardSweepStale instead of reading healthy forever.
if [ "$SCOPED" -eq 1 ] && [ -z "${SCRUB_GUARD_TEXTFILE:-}" ]; then
  echo "  scoped run (--root): fleet coverage NOT published"
else
  metrics="$(render_metrics)"
  printf '%s\n' "$metrics" | emit_metrics
fi
if [ "$SCOPED" -eq 0 ] && [ "$unarmed" -eq 0 ] && [ "$source_current" -eq 1 ]; then
  if [ "$CHECK" -eq 1 ]; then
    date +%s | save_state "$FULL_CHECK_STAMP"
  else
    printf '#scrub-sweep/1 %s %s\n%s\n' "$(date +%s)" "$(sweep_key)" "$metrics" | save_state "$RECEIPT"
  fi
fi
if [ "$CHECK" -eq 1 ] && { [ "$unarmed" -gt 0 ] || [ "$source_current" -eq 0 ]; }; then
  echo "  run without --check to arm them." >&2
  exit 1
fi
[ "$unarmed" -eq 0 ] || exit 1
exit 0
