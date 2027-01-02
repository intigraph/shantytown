"""workspace — ensure an agent's DIRECTORY exists before anything is launched.

The workspace leg of #5 (split out from the session work). #5's session half
rules the pane; this is the DISTINCT concern deliberately kept out of session
lifecycle: the cwd the launch command runs in. Analogous to `gt crew add`'s clone
step, NOT to session lifecycle.

    Panes owns the SESSION.  runtime.compose owns the STRING.  This owns the DIR.

THE CONTRACT (one function, three outcomes):

    present  -> return the path, touch nothing.        IDEMPOTENT.
    absent   -> clone it from the card's source, then return the path.
    can't    -> RAISE. Never return a path we did not verify.

REFUSE RATHER THAN LAUNCH. Before this existed, runtime.compose blindly prefixed
`cd {card.workspace} && ...`; if that directory did not exist the whole launch
chain broke DOWNSTREAM — inside a tmux pane, as a shell error, after the session
had already been created. There was no ensure step and no clean refusal. A
missing workspace must be caught HERE, before any tmux mutation, so the refusal
creates nothing (arnold's #5 rule: "write nothing, launch nothing").

WHERE IT IS CALLED, AND WHY NOT INSIDE compose():
The bead sketched "called by Runtime.start before compose delivers". It is called
by the CLI instead, between compose's refusals and the tmux mutation. compose()
is a PURE STRING BUILDER whose invariant is asserted on its own return value; a
clone inside it would make composing — including `st agent new --dry-run`, which
composes and prints — mutate the disk. Dry-run must create NOTHING, and that is
exactly the property design.md names as a must-have test. So: compose stays pure,
the CLI ensures.

NEVER TOUCHES AN EXISTING DIRECTORY. No fetch, no pull, no clean, no checkout. An
agent's workspace may hold uncommitted work (a crew clone always does), and a
launcher that "helpfully" syncs it is a launcher that eats work. We measured that:
concurrent operations on a shared checkout swallowed one agent's commit and
BOTH SIDES reported success. Present means present. That is the whole check.
"""
from __future__ import annotations
import fcntl
import os
import re
import shutil
import subprocess
from dataclasses import dataclass
from pathlib import Path
from typing import Callable
from urllib.parse import urlsplit

from .protocols import Agent
from . import worktree_storage


class WorkspaceError(RuntimeError):
    """The workspace could not be guaranteed. REFUSE: launch nothing.

    Same shape as CapabilityError/SettingsError, and for the same reason — the
    failure we do not ship is the silent one. An agent launched into a missing or
    wrong directory is worse than an agent that never launched: it comes up, it
    looks alive in `st crew`, and it reads someone else's CLAUDE.md or none at
    all. The loud refusal IS the feature.
    """


class WorktreeConfigBusy(WorkspaceError):
    """Another Git writer prevented worktree setup."""


class WorktreeDamage(WorkspaceError):
    """A removal FAILED PART-WAY: files are already gone. Never report as refused.

    aegis-5ox: `git worktree remove` on a relocated (symlinked) worktree deleted
    every file THROUGH the link and only then failed on the link itself. The CLI
    printed "refused:", so the agent and two reviewers read it as "nothing ran"
    while 284 MB had been deleted. A refusal means the state is unchanged; this
    exception exists so a partial delete can never be worded as one.
    """


# Cloning is INJECTED so the whole contract is testable without a network, a
# remote, or git itself. The default is the real thing.
Cloner = Callable[[str, Path], None]


def configure_beads_role(path: Path) -> None:
    """Make a freshly cloned crew workspace able to send durable Beads mail."""
    r = subprocess.run(
        ["git", "-C", str(path), "config", "beads.role", "maintainer"],
        capture_output=True, text=True,
    )
    if r.returncode != 0:
        raise WorkspaceError(
            f"could not configure beads.role in fresh workspace {path} "
            f"(exit {r.returncode}): {(r.stderr or r.stdout).strip()}"
        )


def git_clone(source: str, dest: Path) -> None:
    """The default cloner: `git clone <source> <dest>`. Raises on failure.

    Output is captured and folded into the exception rather than printed — a
    launcher that spews clone chatter into the operator's terminal buries the one
    line that matters. If it fails, the stderr comes back attached to the refusal.
    """
    # Bounded and group-killed for the same reason as the provisioning fetch
    # above (aegis-ujz5gf): `git clone` is a NETWORK call that spawns ssh, and an
    # unbounded one against an unreachable forge hangs a launch forever instead
    # of failing with the refusal this function is written to raise. The timeout
    # is generous because a first clone legitimately moves a lot of data.
    try:
        r = run_with_group_timeout(
            ["git", "clone", source, str(dest)], 600,
            stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True,
        )
    except subprocess.TimeoutExpired:
        # Reported as the refusal this function already contracts to raise, so a
        # caller gets one failure type rather than a bare TimeoutExpired escaping
        # from a helper it never called.
        raise WorkspaceError(
            f"git clone {source!r} -> {dest} timed out after 600s and its "
            f"process group was killed (unreachable remote?)")
    if r.returncode != 0:
        raise WorkspaceError(
            f"git clone {source!r} -> {dest} failed (exit {r.returncode}): "
            f"{(r.stderr or r.stdout).strip()}"
        )


def normalize_source(url: str) -> str:
    """Reduce a git URL to something two spellings of the SAME repo agree on.

    Deliberately CONSERVATIVE. It strips only what is provably cosmetic — a
    trailing slash and a trailing `.git`, which git itself treats as the same
    remote — and lowercases nothing else. It does NOT try to equate
    ssh://git@host/x with https://host/x: those CAN be the same repo, but they
    can also be a fork on a different host, and this function's answer decides
    whether we refuse a launch. An over-eager normalizer would hand back the
    silent adopt we are here to remove, just with extra steps.

    The cost of being conservative is a false refusal, which is loud, names both
    URLs, and a human fixes in one edit. The cost of being clever is launching an
    agent into the wrong tree, which nothing detects. Not a close call.
    """
    u = (url or "").strip()
    while u.endswith("/"):
        u = u[:-1]
    if u.endswith(".git"):
        u = u[:-4]
    return u


def git_origin(path: Path) -> str | None:
    """The `origin` remote of an existing tree, or None if there isn't one.

    None means CANNOT TELL — not a repo, no origin, or git unavailable. The
    caller keeps that distinct from a mismatch, because they warrant different
    sentences: "this is a clone of something else" and "I could not establish
    what this is" are different facts, and collapsing them is how a checker
    starts lying.
    """
    r = subprocess.run(
        ["git", "-C", str(path), "remote", "get-url", "origin"],
        capture_output=True, text=True,
    )
    if r.returncode != 0:
        return None
    return r.stdout.strip() or None


# Reading the origin is INJECTED for the same reason cloning is: the refusal has
# to be testable without a network or a real remote.
OriginReader = Callable[[Path], "str | None"]


def _refuse_wrong_tree(card: Agent, path: Path, origin: OriginReader) -> None:
    """RAISE if an existing workspace is not a clone of the card's source.

    Returns silently on a match. Two distinct failures, named separately on
    purpose — an operator fixes them differently:

      MISMATCH     the tree is a clone of a different remote. We can say exactly
                   what we expected and what we found, so we do.
      CANNOT TELL  no origin readable (not a repo, no remote). We refuse too, but
                   we do NOT claim it is the wrong repo, because we do not know
                   that. "There but WRONG is an error" covers this: a directory
                   we cannot identify is not a directory we have verified, and
                   the whole contract of this module is "never return a path we
                   did not verify".
    """
    found = origin(path)
    if found is None:
        raise WorkspaceError(
            f"workspace for {card.name} already exists at {path}, but it has no "
            f"readable git origin, so it CANNOT be confirmed as a clone of "
            f"{card.workspace_source!r}. Refusing to adopt an unverifiable tree. "
            f"Fix: point workspace at the right directory, clear workspace_source "
            f"if this tree is deliberately not a clone, or move {path} aside."
        )
    if normalize_source(found) != normalize_source(card.workspace_source):
        raise WorkspaceError(
            f"workspace for {card.name} at {path} is a clone of the WRONG repo. "
            f"expected: {card.workspace_source!r}  found: {found!r}. "
            f"Refusing to launch into it — an agent in the wrong tree looks "
            f"exactly like an agent in the right one. Fix: move {path} aside, or "
            f"correct workspace_source on the card."
        )


def unlaunchable(card: Agent) -> str | None:
    """Why an UNATTENDED respawn of this card would not land in its own tree —
    or None if it would. PURE: no clone, no mkdir, no network, no git.

    THE ASYMMETRY THIS EXISTS FOR (aegis-6hfmi). `ensure_workspace` below is
    right that `workspace=None` is not a failure: it means "launch in the
    default cwd", and for a HAND launch that is a real election — the operator
    is standing in the directory they meant. But a card armed for AUTOMATIC
    respawn is launched by a supervisor, and the supervisor's cwd is whatever
    systemd handed it. Nobody elected that. So the same value is a considered
    choice on one path and an unnoticed gap on the other, and only the caller
    knows which path it is on. That is why this is a SEPARATE, opt-in check and
    not a new refusal inside ensure_workspace: making it unconditional would
    break the legitimate hand launch, and leaving it out is what let ian be
    re-armed for respawn into a directory it does not live in.

    Consequently this is a question about ARMING, not about launching. It is
    the check `st fleet tend --unretire` runs, because un-retiring is the moment a
    card goes from "the supervisor ignores it" to "the supervisor will start
    it", and that transition had no pre-flight at all: `--unretire` re-armed
    whatever it was pointed at and nothing warned.

    ABSENT-BUT-CLONABLE IS NOT A FAULT. A card with a workspace_source and no
    directory yet is exactly the case ensure_workspace was built to handle; it
    clones at respawn. Reporting that as unlaunchable would refuse the working
    path and teach operators to reach for --force, which is how a gate stops
    being read.

    WHAT IT DELIBERATELY DOES NOT CHECK: whether an existing tree is a clone of
    the RIGHT remote. That answer needs git, and this runs in front of an
    interactive command that must stay instant and offline. ensure_workspace
    still makes that call at launch, where it is a refusal that creates
    nothing. So None here means "no fault visible without touching the disk",
    never "verified launchable" — the narrower claim is the honest one.
    """
    if not card.workspace:
        return (f"{card.name} carries NO workspace, so a respawn would launch "
                f"it in whatever directory the supervisor happens to run in — "
                f"not in its own tree, and not with its own CLAUDE.md or "
                f".mcp.json. An agent launched there comes up, looks alive in "
                f"`st crew`, and reads someone else's charter or none at all. "
                f"Fix: `st role set {card.name} --workspace <dir>`")

    path = Path(card.workspace).expanduser()
    if path.is_dir():
        return None                      # present — the launch has a tree to use
    if path.exists():
        return (f"{card.name}'s workspace is not a directory: {path}. A "
                f"respawn would refuse at launch. Fix: point workspace at a "
                f"directory, or move {path} aside.")
    if not card.workspace_source:
        return (f"{card.name}'s workspace does not exist: {path}, and the card "
                f"carries no workspace_source to clone it from — so a respawn "
                f"would refuse at launch, every time, forever. Fix: create the "
                f"directory, or set workspace_source on the card.")
    return None                          # absent but clonable — the designed path


def ensure_workspace(card: Agent, clone: Cloner = git_clone,
                     origin: OriginReader = git_origin) -> str | None:
    """Guarantee card.workspace exists AND IS THE RIGHT TREE; return it as cwd.

    Returns None when the card elects no workspace — that is not a failure, it is
    "launch in the default cwd", which is what compose() already does when
    card.workspace is None. Nothing to ensure, nothing to refuse.
    """
    if not card.workspace:
        return None                      # no workspace elected — nothing to ensure

    path = Path(card.workspace).expanduser()

    if path.is_dir():
        # PRESENT IS NOT THE SAME AS CORRECT (aegis-8p0j gap 2). This used to be a
        # bare `return str(path)` — idempotence read as "present -> leave it
        # alone". But dearing's rule is: already there AND CORRECT is success;
        # there but WRONG is an error, never a silent adopt. If the card names a
        # workspace_source and this tree is a clone of something ELSE, adopting it
        # launches the agent into the wrong repo — and a wrong workspace is
        # indistinguishable from a right one once the agent is up. That is the
        # SAME justification already written below for refusing a guessed remote;
        # it was simply never applied to the directory that already existed.
        if card.workspace_source:
            _refuse_wrong_tree(card, path, origin)
        # No workspace_source: nothing to check it AGAINST, and inventing a
        # expectation from a naming convention is the guessed-remote failure
        # again. Adopt, exactly as before.
        return str(path)

    if path.exists():
        # A file (or socket, or symlink to one) sitting where the workspace should
        # be. `cd` into it fails; cloning onto it would fail too. This is not a
        # missing workspace, it is a WRONG one, and it needs a human.
        raise WorkspaceError(
            f"workspace for {card.name} is not a directory: {path}. "
            f"Refusing to launch into it."
        )

    if not card.workspace_source:
        # The refusal the bead names: dir absent, and the card carries no clone
        # source, so there is nothing to create it FROM. We do not invent one from
        # a naming convention — a guessed remote is how an agent gets launched
        # into the wrong repo, and a wrong workspace is indistinguishable from a
        # right one once the agent is up.
        raise WorkspaceError(
            f"workspace for {card.name} does not exist: {path}, and the card "
            f"carries no workspace_source to clone it from. Refusing to launch "
            f"into a missing workspace. Fix: create the directory, or set "
            f"workspace_source on the card."
        )

    # Clone into a STAGING sibling and rename into place. A `git clone` that dies
    # partway (network drop, bad ref, disk full) leaves a partial tree behind; if
    # that tree were at the final path, the NEXT run would take the `is_dir()`
    # branch above and launch an agent into a broken half-clone — idempotence
    # turned into a trap. The rename is the atomic step, so the final path either
    # does not exist or is a completed clone. Never both.
    staging = path.parent / f".st-clone-{card.name}"
    path.parent.mkdir(parents=True, exist_ok=True)
    if staging.exists():
        shutil.rmtree(staging)           # debris from an earlier crash
    try:
        clone(card.workspace_source, staging)
        if not staging.is_dir():
            # A cloner that reported success and produced nothing. Trusting it
            # would return a path that does not exist — the exact lie this
            # function exists to prevent.
            raise WorkspaceError(
                f"clone of {card.workspace_source!r} for {card.name} reported "
                f"success but produced no directory at {staging}. Refusing."
            )
        # Configure before the atomic rename: a failed provision is discarded
        # rather than becoming a present-but-broken workspace on the next launch.
        if (staging / ".git").exists():
            configure_beads_role(staging)
        try:
            staging.rename(path)
        except OSError:
            # Lost a race: someone else materialized the workspace while we
            # cloned. Theirs wins (it may already be in use); ours is discarded.
            if not path.is_dir():
                raise
            shutil.rmtree(staging, ignore_errors=True)
    finally:
        if staging.exists():
            shutil.rmtree(staging, ignore_errors=True)

    if not path.is_dir():
        raise WorkspaceError(
            f"workspace for {card.name} still does not exist after clone: {path}"
        )
    return str(path)


# ---------------------------------------------------------------------------
# Worktrees for SHARED PROJECT repos (aegis-h2rr).
#
# ensure_workspace above owns the agent's OWN clone (crew/<name>): one writer,
# one tree. This owns the other case: a SHARED project repo — ~/gt/shantytown,
# ~/gt/quipu, ~/gt/yupana, ~/gt/deployment — that many agents touch at once. A shared
# checkout shares its index and HEAD with every process in it, so one agent's
# `git add`/`commit`/`reset` reaches into another's staging area and BOTH SIDES
# report success (measured: aegis-repg/iaef — a commit left `git log` entirely and
# nothing errored). The fix is not a guard that refuses the commit; it is to give
# each agent its OWN worktree off the shared repo, so its index/HEAD are its own
# and the shared checkout is never the write surface for two agents.
#
# This used to be a MANUAL step: agents were told to run scripts/crew-worktree.sh
# / `git worktree add` by hand, and a reminder was put in crew CLAUDE.md. A manual
# discipline is the vigilance-not-mechanism failure this fleet keeps paying for
# (aegis-h2rr). st provisions the worktree now; the agent never has to remember.
#
# Layout mirrors crew-worktree.sh so the two agree: <repo>-wt/<agent> on branch
# wt/<agent>. Both the add and the remove are INJECTED, same as cloning above, so
# the contract is testable without a real repo.

WorktreeAdd = Callable[[Path, Path, str, str], None]     # (shared, dest, agent, base)
WorktreeRemove = Callable[[Path, Path], None]            # (shared, dest)
WorktreeHoldsWork = Callable[[Path, str], bool]          # (dest, base) -> keep it?


def git_worktree_add(shared: Path, dest: Path, agent: str, base: str) -> None:
    """Default provisioner: add <dest> as a worktree of <shared> on wt/<agent>.

    Starts the branch off <base> (origin/main) so the agent begins current, not
    off whatever the shared checkout happens to have checked out. A failed fetch
    is a WARNING, not a refusal — offline or behind is survivable and the local
    refs still work; launching off nothing is not. If wt/<agent> already exists (a
    prior worktree was removed but the branch kept its commits) we reuse it rather
    than fail trying to re-create it.
    """
    branch = f"wt/{agent}"
    # Bring the shared checkout's refs current; tolerate failure (see docstring).
    #
    # BOUNDED AND GROUP-KILLED (aegis-ujz5gf, surfaces the original fix missed).
    # `run_with_group_timeout` was introduced for `_git` because a plain
    # subprocess timeout reaps only the direct child while `git fetch` has
    # already spawned `ssh`, which orphans to the subreaper and hangs forever
    # against an unreachable remote. This call site is NETWORK and never went
    # through `_git`, so it carried no timeout AT ALL -- strictly worse than the
    # bug that was fixed: against a dead forge it does not hang for 60s, it
    # hangs until someone notices. Tolerating a FAILED fetch (the docstring's
    # deliberate choice) is not the same as tolerating one that never returns:
    # this is the provisioning path `st repo worktree` and `st go --worktree` run, so
    # a hang here blocks dispatch itself.
    # The timeout is TOLERATED exactly like a non-zero exit: `run_with_group_timeout`
    # RAISES TimeoutExpired (after killing the group), and letting that escape here
    # would convert the docstring's deliberate "a failed fetch is a WARNING" into a
    # hard refusal to provision a worktree -- turning a survivable offline state into
    # a dispatch outage, which is the opposite of the intent.
    try:
        run_with_group_timeout(
            ["git", "-C", str(shared), "fetch", "origin", "--quiet"], 60,
            stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
    except subprocess.TimeoutExpired:
        pass

    def _ref_exists(ref: str) -> bool:
        return subprocess.run(
            ["git", "-C", str(shared), "rev-parse", "--verify", "--quiet", ref],
            capture_output=True, text=True).returncode == 0

    dest.parent.mkdir(parents=True, exist_ok=True)
    if _ref_exists(f"refs/heads/{branch}"):
        cmd = ["git", "-C", str(shared), "worktree", "add", str(dest), branch]
    else:
        start = base if _ref_exists(base) else "HEAD"
        # The base selects a commit. Tracking it would make every parallel
        # launch contend for the same repository's config.lock.
        cmd = ["git", "-C", str(shared), "worktree", "add", "--no-track", "-b", branch,
               str(dest), start]
    # Git can scan another add's worktrees/<name>/commondir while it is
    # still empty. Linked checkouts share that registry and must lock the
    # same directory inode. Keep fetch outside this critical section.
    common = subprocess.run(
        ["git", "-C", str(shared), "rev-parse", "--path-format=absolute", "--git-common-dir"],
        capture_output=True, text=True)
    directory = common.stdout.removesuffix("\n")
    if common.returncode or not os.path.isabs(directory):
        raise WorkspaceError(f"cannot find Git common directory for {shared}: {common.stderr.strip()}")
    try:
        fd = os.open(directory, os.O_RDONLY | os.O_DIRECTORY)
        try:
            fcntl.flock(fd, fcntl.LOCK_EX)
            r = subprocess.run(cmd, capture_output=True, text=True)
        finally:
            os.close(fd)
    except OSError as exc:
        raise WorkspaceError(f"git worktree add for {agent} off {shared} failed: {exc}") from exc
    if r.returncode != 0:
        detail = (r.stderr or r.stdout).strip()
        error = WorktreeConfigBusy if any(
            "could not lock config file" in line and line.endswith(": File exists")
            for line in detail.splitlines()
        ) else WorkspaceError
        raise error(
            f"git worktree add for {agent} off {shared} failed "
            f"(exit {r.returncode}): {detail}"
        )


def git_worktree_remove(shared: Path, dest: Path) -> None:
    """Default remover: `git worktree remove <dest>`. Raises on failure."""
    r = subprocess.run(
        ["git", "-C", str(shared), "worktree", "remove", str(dest)],
        capture_output=True, text=True,
    )
    if r.returncode != 0:
        # git can fail AFTER deleting files (aegis-5ox: the contents went, the
        # symlinked path did not). If the worktree's .git pointer is gone, the
        # tree was damaged: say so, never "refused".
        if Path(dest).exists() and not (Path(dest) / ".git").exists():
            raise WorktreeDamage(
                f"git worktree remove {dest} FAILED PART-WAY (exit {r.returncode}) "
                f"and its files are already deleted; the tree is NOT intact. "
                f"git said: {(r.stderr or r.stdout).strip()}"
            )
        raise WorkspaceError(
            f"git worktree remove {dest} failed (exit {r.returncode}): "
            f"{(r.stderr or r.stdout).strip()}"
        )


def git_worktree_holds_work(dest: Path, base: str) -> bool:
    """Keep dirty or unlanded work, including unpublished squash-equivalent tips.

    Ancestry proves ordinary landings; a clean, remotely retained branch with a
    tree reachable on the current base also proves a squash landing. Uncertainty
    is HOLDS WORK: never discard on a maybe.
    """
    dirty = subprocess.run(
        ["git", "-C", str(dest), "status", "--porcelain"],
        capture_output=True, text=True)
    if dirty.returncode != 0 or dirty.stdout.strip():
        return True
    ahead = subprocess.run(
        ["git", "-C", str(dest), "rev-list", "--count", f"{base}..HEAD"],
        capture_output=True, text=True)
    if ahead.returncode != 0:
        return True                      # cannot tell -> keep, never discard
    if ahead.stdout.strip() in ("", "0"):
        return False
    from .landed import classify
    code, commits = _git(dest, "rev-list", "--max-count=512", f"{base}..HEAD")
    candidates = commits.splitlines()
    if (code == 0 and candidates and ahead.stdout.strip().isdigit()
            and len(candidates) == int(ahead.stdout.strip())):
        cleared, _ = classify(dest, candidates, publication_remotes(dest, _git), _git)
        if cleared == set(candidates):
            return False
    return not _squash_landed_tree(dest, base)


def _squash_landed_tree(dest: Path, base: str) -> bool:
    """Positive squash proof only; every unreadable or unpublished case keeps work.

    Commit ancestry changes under a squash. Equal root trees preserve paths,
    modes and binary contents. The branch must also still exist on origin at
    this exact HEAD, and our base must match origin's current ref. This reads
    the remote without fetching, changing refs, or deleting the branch.
    """
    if not base.startswith("origin/"):
        return False
    base_ref = "refs/heads/" + base.removeprefix("origin/")
    try:
        def read(*args):
            code, value = _git(dest, *args, timeout=30)
            if code or not value:
                raise ValueError("unreadable squash proof")
            return value

        branch = read("symbolic-ref", "--quiet", "--short", "HEAD")
        head = read("rev-parse", "--verify", "HEAD^{commit}")
        base_commit = read("rev-parse", "--verify", base + "^{commit}")
        tree = read("rev-parse", "--verify", "HEAD^{tree}")
        if tree not in read("log", "--format=%T", base_commit).splitlines():
            return False
        branch_ref = "refs/heads/" + branch
        remote = read("ls-remote", "--exit-code", "origin", branch_ref, base_ref)
        refs = {}
        for line in remote.splitlines():
            oid, ref = line.split()
            if ref in refs:
                return False
            refs[ref] = oid
        if refs.get(branch_ref) != head or refs.get(base_ref) != base_commit:
            return False
        # A concurrent commit must not inherit the earlier branch proof.
        return (read("rev-parse", "--verify", "HEAD^{commit}") == head
                and _git(dest, "status", "--porcelain", timeout=30) == (0, ""))
    except (OSError, ValueError, subprocess.TimeoutExpired):
        return False


def _git_identity(repo: Path) -> tuple[Path, Path] | None:
    """Read this checkout's Git directory and common directory, without guessing."""
    if not (repo / ".git").exists():
        return None
    try:
        result = subprocess.run(
            ["git", "-C", str(repo), "rev-parse", "--path-format=absolute",
             "--git-dir", "--git-common-dir"],
            capture_output=True, text=True, timeout=10,
        )
        paths = [Path(line) for line in result.stdout.splitlines()]
        if result.returncode or len(paths) != 2 or not all(path.is_absolute() for path in paths):
            return None
        return paths[0].resolve(strict=True), paths[1].resolve(strict=True)
    except (OSError, subprocess.TimeoutExpired):
        return None


def _registered_shared_repo(repo: Path, common: Path) -> Path | None:
    """Validate Git's primary entry; relocated metadata is not itself a checkout."""
    try:
        result = subprocess.run(
            ["git", "-C", str(repo), "worktree", "list", "--porcelain", "-z"],
            capture_output=True, text=True, timeout=10,
        )
    except (OSError, subprocess.TimeoutExpired) as exc:
        raise WorkspaceError("cannot read the primary checkout registration") from exc
    first = result.stdout.split("\0", 1)[0]
    if result.returncode or not first.startswith("worktree "):
        raise WorkspaceError("cannot read the primary checkout registration")
    primary = Path(first[len("worktree "):])
    if primary.is_absolute() and _git_identity(primary) == (common, common):
        return primary.resolve()
    return None


def _shared_repo(repo: Path | str) -> Path:
    """Normalize to the SHARED checkout, tolerating being handed the worktree dir
    or the `<name>-wt` container (crew-worktree.sh does the same on the name)."""
    p = Path(repo).expanduser()
    if (p / ".git").is_dir():
        identity = _git_identity(p)
        if identity is not None and identity[0] == identity[1]:
            # A primary checkout may itself live inside a legacy -wt container.
            # Git identity takes precedence over the directory-name heuristic.
            return p
    if (p / ".git").is_file():
        identity = _git_identity(p)
        if identity is None:
            raise WorkspaceError("cannot identify the shared checkout of this linked worktree")
        git_dir, common = identity
        if git_dir == common:
            # A primary checkout can have a .git file after --separate-git-dir.
            return p
        sources = set()
        primary = _registered_shared_repo(p, common)
        if primary is not None:
            sources.add(primary)
        if p.parent.name.endswith("-wt"):
            legacy = p.parent.parent / p.parent.name[:-len("-wt")]
            # Preserve the legacy layout only when Git proves the same primary
            # identity. A similarly named foreign checkout must never be chosen.
            if _git_identity(legacy) == (common, common):
                sources.add(legacy.resolve())
        if len(sources) != 1:
            raise WorkspaceError("cannot identify one shared checkout for this linked worktree")
        return sources.pop()
    if p.name.endswith("-wt") and p.is_dir():
        linked = [child for child in p.iterdir() if (child / ".git").is_file()]
        if linked:
            sources = {_shared_repo(child) for child in linked}
            if len(sources) != 1:
                raise WorkspaceError("worktree container has conflicting shared checkouts")
            return sources.pop()
    if p.parent.name.endswith("-wt"):            # <name>-wt/<agent>
        return p.parent.parent / p.parent.name[:-len("-wt")]
    if p.name.endswith("-wt"):                    # <name>-wt
        return p.parent / p.name[:-len("-wt")]
    return p


def worktree_for(repo: Path | str, agent: str) -> Path:
    """Where agent's isolated worktree of <repo> lives: <repo>-wt/<agent>."""
    shared = _shared_repo(repo)
    legacy = shared.parent / f"{shared.name}-wt" / agent
    # Existing work remains reachable even when an external disk is absent.
    if legacy.exists():
        return legacy
    # Git's registration survives configuration changes. Only accept the exact
    # legacy path or our source-derived namespace, never another named tree.
    if (shared / ".git").exists():
        registered = subprocess.run(["git", "-C", str(shared), "worktree", "list", "--porcelain", "-z"],
                                    capture_output=True, text=True)
        if registered.returncode == 0:
            container = worktree_storage.destination(Path("/"), shared, agent).parent.name
            matches = []
            for field in registered.stdout.split("\0"):
                if field.startswith("worktree "):
                    candidate = Path(field[len("worktree "):])
                    if candidate.name == agent and candidate.parent.name == container:
                        if not candidate.is_dir():
                            raise WorkspaceError("registered external worktree is unavailable; refusing a duplicate")
                        if _shared_repo(candidate).resolve() != shared.resolve():
                            raise WorkspaceError("registered worktree source identity differs")
                        matches.append(candidate)
            if len(matches) > 1:
                raise WorkspaceError("multiple registered worktrees match this agent and source")
            if matches:
                return matches[0]
    try:
        root = worktree_storage.configured_root()
    except worktree_storage.StorageError as exc:
        raise WorkspaceError(str(exc)) from exc
    if root is None:
        return legacy
    if (shared / ".git").is_file() or (shared / ".git").is_symlink():
        identity = _git_identity(shared)
        if identity is None or _registered_shared_repo(shared, identity[1]) != shared.resolve():
            raise WorkspaceError("external storage requires an identifiable registered primary checkout")
    destination = worktree_storage.destination(root, shared, agent)
    if destination.exists() and (not (destination / ".git").is_file()
                                 or _shared_repo(destination).resolve() != shared.resolve()):
        raise WorkspaceError("configured worktree destination is not registered to this source")
    return destination


def checkout_roots() -> list[Path]:
    """The directories that hold shared checkouts: the store's [checkouts]
    roots, else $GT_ROOT (~/gt). An unreadable config falls back to $GT_ROOT,
    the answer every host had before the key existed."""
    from .config import load_or_default
    from .deployment import command_root
    declared = load_or_default(command_root())[0].checkout_roots
    if declared:
        return [Path(r).expanduser() for r in declared]
    return [Path(os.environ.get("GT_ROOT", Path.home() / "gt"))]


def agent_worktrees(agent: str,
                    roots: tuple[Path | str, ...] | None = None) -> list[Path]:
    """Existing project worktrees owned by *agent*, read directly from disk.

    This deliberately does NOT round-trip through ``repo -> <repo>-wt``.  That
    mapping is a provisioning convention, not an inverse: live containers can
    hang off a differently named checkout, a checkout outside ``GT_ROOT``, or
    (historically) more than one repo.  The old sweep asked Git which repo was
    behind a container and then inferred the container back from the repo name;
    twelve real worktrees disappeared at the second step (aegis-ib65p/gmsza).

    Enumerating ``<root>/*-wt/<agent>`` answers the consumer's actual question
    without a Git subprocess.  An own ``.git`` marker is required so loose
    debris or a coincidentally named directory cannot render as a healthy tree.
    Both established roots are scanned; duplicate paths are returned once.
    """
    if roots is None:
        # Job trees are cut beside their checkout, so a declared checkout
        # root holds <repo>-wt containers the two fixed roots never see.
        roots = (
            Path(os.environ.get("GT_ROOT", Path.home() / "gt")),
            Path(os.environ.get("WORKSPACE_ROOT", Path.home() / "workspace")),
            *checkout_roots(),
        )
        try:
            storage = worktree_storage.configured_root()
        except worktree_storage.StorageError as exc:
            raise WorkspaceError(str(exc)) from exc
        if storage is not None:
            roots += (storage,)
    out: list[Path] = []
    seen: set[Path] = set()
    for raw_root in roots:
        root = Path(raw_root).expanduser()
        try:
            containers = sorted(
                p for p in root.iterdir()
                if p.is_dir() and p.name.endswith("-wt")
            )
        except OSError:
            continue
        for container in containers:
            tree = container / agent
            if not tree.is_dir() or not (tree / ".git").exists():
                continue
            try:
                key = tree.resolve()
            except OSError:
                key = tree
            if key not in seen:
                seen.add(key)
                out.append(tree)
    return out


# Running git is INJECTED here for the same reason cloning and origin-reading are
# above: the refusal has to be testable without a network. Returns (rc, stdout).
GitRunner = Callable[..., "tuple[int, str]"]

# PUSH GETS ITS OWN RUNNER, AND THE STREAMS STAY APART — (rc, stdout, stderr).
# Git splits push reporting across both, and the split is not cosmetic: the
# machine-readable `--porcelain` ref-status report is STDOUT, while pre-push
# hooks and Git's own prose hints are STDERR. Measured 2026-08-23 (aegis-mmq38):
# a non-fast-forward puts `!\t<src>:<dst>\t[rejected] (fetch first)` on stdout
# and leaves the diagnosis nowhere else; a pre-push hook decline leaves stdout
# EMPTY and speaks only on stderr.
#
# aegis-l3o0x merged the two so the operator would finally see the guard that
# refused publication — necessary, and it is why the merged string must never be
# the thing CLASSIFIED. Once hook prose shares a buffer with Git's ref status, a
# guard that writes an ordinary English "fetch first" votes on the diagnosis and
# `st repo push` prescribes a fetch-and-merge for a content refusal that no merge can
# clear. Both streams are still SHOWN verbatim; only stdout is READ.
PushRunner = Callable[..., "tuple[int, str, str]"]

# A push includes local validation hooks; a one-minute network budget cut off
# healthy hooks before they could publish. Keep the existing bounded override.
DEFAULT_PUSH_TIMEOUT = 600

MAIN_CANDIDATES = ("main", "master")


def _git(dest: Path | str, *args: str, timeout: float = 60) -> "tuple[int, str]":
    r = run_with_group_timeout(["git", "-C", str(dest), *args], timeout,
                               stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                               text=True)
    # Publication compares blob sizes and hashes, including the last newline.
    out = r.stdout or ""
    return r.returncode, out if args[:1] == ("show",) or "-z" in args else out.strip()


def _git_push(dest: Path | str, *args: str,
              timeout: float = DEFAULT_PUSH_TIMEOUT) -> "tuple[int, str, str]":
    if not 1 <= timeout <= 3600:
        raise ValueError("push timeout must be between 1 and 3600 seconds")
    try:
        r = run_with_group_timeout(["git", "-C", str(dest), "push", *args], timeout,
                                   stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                                   text=True)
    except subprocess.TimeoutExpired:
        # The remote may have committed before our deadline. Never classify this
        # as a rejection or recommend retrying without an exact remote read-back.
        return 124, "", (f"INDETERMINATE: push exceeded {timeout:g} seconds; "
                         "read back the remote destination SHA before any retry.")
    return r.returncode, (r.stdout or "").strip(), (r.stderr or "").strip()


# A porcelain ref-status line, and nothing that merely reads like one. Git emits
# `<flag>\t<src>:<dst>\t<summary>` on stdout; `!` is the rejected flag. Anchored
# at the start of the line and requiring the tab-separated shape so that hook
# text quoting Git's own wording cannot match.
_PORCELAIN_REJECT = re.compile(r"^!\t[^\t]*\t(?P<summary>.*)$", re.MULTILINE)


def _push_rejected_non_ff(porcelain_stdout: str) -> bool:
    """Did GIT reject this push as a non-fast-forward? Read from stdout ONLY.

    Returns False when stdout carries no ref-status line at all — which is
    exactly the pre-push-hook decline: Git never reached the ref update, so it
    has no opinion about fast-forwardness and neither do we.
    """
    for m in _PORCELAIN_REJECT.finditer(porcelain_stdout or ""):
        summary = m.group("summary").lower()
        if "non-fast-forward" in summary or "fetch first" in summary:
            return True
    return False


def upstream_ref(dest: Path | str, run: GitRunner = _git
                 ) -> "tuple[str | None, str | None]":
    """WHICH REF DOES "current" MEAN FOR THIS REPO? Returns (ref, note).

    `ref` is None when we cannot tell, and then `note` is the refusal. Otherwise
    `note` is None, or a WARNING that some OTHER remote is ahead of the ref we
    chose — which the caller must surface, never swallow.

    WHY THIS IS NOT JUST "origin/main" (aegis-ib65p). Every worktree entry point
    here defaulted to the literal string `origin/main`, and on the repo this was
    written for that is the WRONG TREE:

        forge   ssh://.../shantytown.git    <- what `main` actually tracks
        origin  git@github.com:...          <- a public mirror

    Measured twice, three hours apart, and the answer INVERTED between them: the
    mirror was 1 commit BEHIND, then 1 commit AHEAD. Both remotes take real
    pushes, so there is no static answer, and a guard that rebased every worktree
    onto `origin/main` would at one of those two moments have moved twelve
    worktrees BACKWARD relative to the authority while printing "current". That
    is the staleness this is meant to remove, reintroduced by the remedy and
    dressed as a success line.

    So the ref is RESOLVED FROM CONFIGURATION, never from a remote's name:

      1. `<main>@{upstream}` — what the repo itself says its main branch tracks.
         The only defensible automatic answer, and per-repo correct.
      2. Exactly one remote and no upstream config -> use it. Unambiguous.
      3. Two or more remotes and nothing configured -> REFUSE, naming them.

    Step 3 is the same doctrine `normalize_source` already states for clone
    sources — "a guessed remote is how an agent gets launched into the wrong
    repo" — and the cost asymmetry is identical. A false refusal is loud, names
    both remotes, and a human fixes it in one `git branch --set-upstream-to`. A
    wrong ref is undetectable: the tree looks current, the agent works, and it
    rebuilds something that already exists. Not a close call.

    THE `note` IS THE POINT OF THE WHOLE FUNCTION, not a decoration. The bug this
    serves is an agent not knowing what it does not have. Picking one remote and
    staying SILENT about a second one that is ahead is that same bug with a
    tidier surface, so a divergence is always reported even though it is never
    acted on automatically.
    """
    rc, remotes_out = run(dest, "remote")
    remotes = [r for r in remotes_out.splitlines() if r.strip()] if rc == 0 else []

    ref = None
    branch = None
    for b in MAIN_CANDIDATES:
        rc, out = run(dest, "rev-parse", "--abbrev-ref", f"{b}@{{upstream}}")
        if rc == 0 and out:
            ref, branch = out, b
            break

    if ref is None:
        if len(remotes) == 1:
            for b in MAIN_CANDIDATES:
                cand = f"{remotes[0]}/{b}"
                rc, _ = run(dest, "rev-parse", "--verify", "--quiet", cand)
                if rc == 0:
                    ref, branch = cand, b
                    break
        if ref is None:
            if len(remotes) > 1:
                return None, (
                    f"cannot tell which remote is authoritative for {dest}: "
                    f"{', '.join(sorted(remotes))} are all configured and no "
                    f"main branch tracks one of them. REFUSING to guess — the "
                    f"wrong remote silently rebases onto the wrong tree. Fix: "
                    f"`git -C {dest} branch --set-upstream-to=<remote>/main main`.")
            return None, (
                f"cannot resolve an upstream ref for {dest} "
                f"({'no remotes configured' if not remotes else 'no main/master branch found'}).")

    # A DIVERGENCE IS REPORTED, NEVER ACTED ON. We do not switch refs, merge, or
    # pick the "more advanced" remote — choosing between two authorities is a
    # human's call. We only refuse to be quiet about it.
    # EVERY main-candidate on EVERY remote, not just the same branch name on a
    # different remote (widened after the shanty TOMBSTONE, aegis-ib65p).
    #
    # The narrow version compared only `<other-remote>/<same-branch>`, which
    # cannot see the case that actually bit this fleet: shanty's worktrees track
    # `forge/master`, and `forge/master` is a TOMBSTONE — one commit reading
    # "shanty has moved to github" — while `forge/main` carries the live work.
    # Same remote, different branch, so the old check was blind to it and
    # `st repo worktree` would have reported "current with forge/master" while sitting
    # on a dead branch.
    #
    # Config-resolution alone does NOT save you here, and that is the honest
    # limit worth stating: the branch really does track the tombstone, so "ask
    # the repo" faithfully returns the wrong answer. Configuration can be stale
    # in exactly the way a hardcoded name can. What saves you is refusing to be
    # quiet — the ref is still used (we do not silently switch branches under
    # anyone), but a live branch that the chosen ref does not contain is always
    # named, and a human moves the upstream.
    chosen_remote = ref.split("/", 1)[0]
    ahead = []
    seen_refs = {ref}
    for r in remotes:
        for b in MAIN_CANDIDATES:
            other = f"{r}/{b}"
            if other in seen_refs:
                continue
            seen_refs.add(other)
            rc, _ = run(dest, "rev-parse", "--verify", "--quiet", other)
            if rc != 0:
                continue
            rc, out = run(dest, "rev-list", "--count", f"{ref}..{other}")
            if rc == 0 and out.isdigit() and int(out) > 0:
                rc2, sha = run(dest, "rev-parse", "--short", other)
                ahead.append(f"{other} is {out} ahead ({sha if rc2 == 0 else '?'})")
    if ahead:
        return ref, (f"NOTE: {'; '.join(ahead)} — {ref} is what this repo tracks, "
                     f"so that is what was used, but work exists that it does not "
                     f"contain.")
    return ref, None


@dataclass(frozen=True)
class Staleness:
    """How a tree stands against its upstream — IN BOTH DIRECTIONS.

    Both risks were live in this fleet on one evening (aegis-ib65p), and they are
    not the same risk, so collapsing them into one "stale" bit would hide one of
    them:

      behind    commits on the ref that this tree does NOT have.
                Risk: DUPLICATION. The coordinator rebuilt a status-bar fix from
                scratch that already existed, and the branches later auto-merged
                into a duplicate map key that only the compiler caught.
      unpushed  commits here that are on NO REMOTE REF AT ALL.
                Risk: LOSS. Work that exists in exactly one place, invisible
                to everyone, and destroyed by any of the resets this codebase
                already forbids (aegis-repg/iaef).

                QUALIFIED BY WHAT WE HAVE FETCHED, and the wording says so.
                `--remotes` means remote-tracking refs THIS TREE KNOWS, so a
                branch that was pushed but never fetched here reads as stranded.
                Measured: four commits reported at-risk in gastown-wt/harding
                were all on `origin/aegis-ri87-on-installed`, and a later fetch
                dropped the count to zero without a single byte moving. Two
                separate false-positive reports went out on this metric before
                it was stated plainly, which is why the string now claims only
                what the data supports.

                MEASURED AGAINST EVERY REMOTE REF, NOT AGAINST THE UPSTREAM
                (corrected by tim, aegis-ib65p). The first version counted
                `<ref>..HEAD` — commits not on origin/main — and that is a
                different and much larger set: it counts every in-flight FEATURE
                BRANCH as stranded. Measured false positive: a legacy checkout was
                reported "+1, exists only here" while the commit was sitting
                on its published daemon-stage branch, pushed and mid-review. Nothing
                was at risk.

                That error runs in the WORST direction for this particular
                warning. A loss alarm earns attention only by being rare; one
                that fires on every open feature branch on the fleet trains
                everyone to dismiss it, and then the one genuinely stranded
                commit is dismissed with the rest. `HEAD --not --remotes` asks
                the question we actually mean — "does this exist anywhere but
                here" — instead of a proxy for it.

    `dirty` is uncommitted work in TRACKED files — the reason a refresh must
    REPORT rather than act. `note` carries a remote divergence or a refusal from
    upstream_ref.

    UNTRACKED FILES ARE A SEPARATE FIELD AND NOT PART OF `dirty` (aegis-4hwpdb).
    They were folded in until 2026-09-03, and the collapse was not merely
    imprecise — it made the cycle guard refuse on strays and then hand the agent
    "commit and push this tree" as the way out. An agent following that with
    `git add .` commits whatever the stray was, and on the night this was filed
    the stray was a `.mcp.json.bak-mcpfix` holding a live bearer token. So the
    two are kept apart at the measurement, where the distinction is cheap, rather
    than at each consumer, where one of them will forget.

      dirty       TRACKED modifications (staged, unstaged or conflicted), or a
                  `git status` we could not read. Dies with the session.
      untracked   paths git does not track. A relaunch of the same clone leaves
                  them exactly where they are, so they are at risk from nothing
                  a cycle does — reportable, never blocking.
    """
    ref: str | None = None
    behind: int = 0
    unpushed: int = 0
    dirty: bool = False
    # Capped SAMPLE plus the true total: an untracked build directory can hold
    # thousands of paths and no report wants them all, but a count that lies
    # about how many there are is worse than a long list.
    untracked: tuple = ()
    untracked_count: int = 0
    # Tracked paths whose ONLY change is a provisioned block, and which are
    # therefore excluded from `dirty`. Reported rather than merely dropped: a
    # gate that silently ignores a modification is indistinguishable from one
    # that did not see it, and this fleet keeps paying for that difference.
    provisioned: tuple = ()
    note: str | None = None
    error: str | None = None
    #: Seconds since the remote-tracking ref was last SUCCESSFULLY updated, or
    #: None when we could not tell. This is what makes a FETCHLESS reading
    #: honest: without it, `behind == 0` against a ref nobody has refreshed for
    #: two days renders as "current", which is how a whole fleet read "ok" while
    #: agents sat 16 and 21 commits behind during a forge outage.
    measured_age: float | None = None
    #: Why the BEHIND count could not be measured, when the loss-risk fields
    #: (`unpushed`, `dirty`, `untracked`) still could. Distinct from `error`,
    #: which means the tree itself could not be read (aegis-5ewwhl).
    #:
    #: The asymmetry is the whole point. A frozen remote-tracking ref makes
    #: `behind` a CONFIDENT WRONG ANSWER pointing the reassuring way — it
    #: compares the tree against itself and returns 0. It does NOT do that to
    #: `unpushed`: `HEAD --not --remotes` asks whether these commits are
    #: reachable from any ref we already hold, and a frozen ref can only make
    #: that count too HIGH (work pushed since the last fetch reads as stranded),
    #: never too low. So one of the two survives a dead remote and the other
    #: does not, and collapsing them cost the fleet its entire cycle path.
    unverified: str | None = None
    # Empty means every cached remote; cycle may restrict to its refreshed remote.
    publication_remote: str = ""
    # Cycle-only exemptions; other staleness consumers still see these as dirty.
    per_install: tuple = ()
    landed: tuple = ()

    def measurement_is_stale(self) -> bool:
        """Is this reading too old to be worth calling "ok"?

        UNKNOWN AGE IS NOT FRESH. `measured_age is None` means we could not tell
        when the ref was last refreshed, and this returns True for it — the same
        direction as "CANNOT TELL IS NOT CLEAN" elsewhere in this file. Rounding
        an unknown down to "recent" is exactly the flattery this class of defect
        is made of.
        """
        if self.measured_age is None:
            return True
        return self.measured_age > MEASUREMENT_HORIZON_SECONDS

    def current(self) -> bool:
        """Nothing to fetch and nothing stranded. `dirty` is deliberately NOT
        part of this: uncommitted work is normal mid-task and is not staleness."""
        # `unverified` keeps this False deliberately: an unmeasured behind-count
        # must never render as "current with origin/main", which is the flattery
        # wu's fetch-failure fix was written to stop. This class now reports the
        # loss risk it CAN measure without also claiming the currency it cannot.
        return (self.error is None and self.unverified is None
                and self.behind == 0 and self.unpushed == 0)

    def render(self) -> str:
        """One line, and it must never flatter. Silence about a thing we could
        not measure is how the fleet learned to trust a stale tree."""
        if self.error:
            return f"staleness UNKNOWN ({self.error})"
        bits = []
        if self.landed:
            bits.append("landed: " + "; ".join(self.landed))
        if self.unverified:
            # FIRST, so the reader cannot take the measured half for the whole.
            # No behind-count is printed at all in this state — it was not
            # measured, and a 0 here is the lie this field exists to prevent.
            bits.append(f"currency UNVERIFIED ({self.unverified})")
        elif self.behind:
            bits.append(f"{self.behind} behind {self.ref} (work you do NOT have "
                        f"— check for duplication before you build)")
        if self.unpushed and (self.unverified or self.measurement_is_stale()):
            # THE AHEAD SIDE IS ALSO UNMEASURED WHEN THE FETCH FAILED
            # (aegis-8m3hig follow-on). `HEAD --not --remotes` reads the frozen
            # remote-tracking refs, so anything landed by ANOTHER transport since
            # the last successful fetch counts here as stranded. During the forge
            # outage every HTTPS landing rendered as unpushed: one agent read +3
            # against a tree that was identical to the remote, and this author's
            # own clone reported 40 when the true figure was 1.
            #
            # Stated as a BOUND rather than dropped. The number is still the most
            # anyone can say — there cannot be MORE unpushed work than this — and
            # a reader who sees "up to N" knows both that it is not a fact and
            # that it is not zero. The cycle gate keeps consuming the raw count,
            # so nothing here relaxes what protects the work.
            bits.append(f"up to {self.unpushed} local commit(s) may be unpushed "
                        f"— an UPPER BOUND, not a measurement: the remote-tracking "
                        f"refs have not been verified recently ({self._age_phrase()}), "
                        f"so work landed by another transport "
                        f"counts here as stranded")
        elif self.unpushed:
            bits.append(f"{self.unpushed} on no remote ref KNOWN LOCALLY "
                        f"(as of the last fetch — fetch before treating as lost)")
        if self.dirty:
            bits.append("uncommitted changes to tracked files")
        # `untracked` is deliberately ABSENT from this line. It is not staleness
        # and it is not loss — a relaunch leaves those files alone — so putting it
        # here would add a bit to a one-line staleness report that no reader can
        # act on. The place it IS actionable is the cycle guard's report, which
        # says both that it is not blocking and that it must not be committed.
        if not bits:
            if self.measurement_is_stale():
                # NEVER a bare "current" off a reading nobody refreshed. This is
                # the fetchless half of the same defect: with fetch=True a failed
                # fetch now reports UNKNOWN, but the DEFAULT `st crew` column is
                # fetchless, so there is no failed fetch to key off and a frozen
                # ref still rendered "current with origin/main". Found by wu
                # 2026-09-11 on a tree that was 16 commits behind.
                return (f"as of the LAST SUCCESSFUL FETCH ({self._age_phrase()}) "
                        f"nothing was pending against {self.ref} — NOT a current "
                        f"reading; nothing has refreshed it since")
            return f"current with {self.ref}"
        return "; ".join(bits)

    def _age_phrase(self) -> str:
        if self.measured_age is None:
            return "age unknown"
        h = self.measured_age / 3600.0
        if h < 1:
            return f"{int(self.measured_age // 60)}m ago"
        if h < 48:
            return f"{h:.0f}h ago"
        return f"{h / 24:.0f}d ago"


# A sample, not the truth: `Staleness.untracked_count` carries the real number.
# 200 is far past what any report prints and far short of what an untracked
# node_modules would cost to hold.
UNTRACKED_SAMPLE_CAP = 200


def unquote_status_path(path: str) -> str:
    """git C-quotes a porcelain path containing specials. Undo that, or return
    it unchanged — a path we cannot decode is still worth REPORTING, so this
    never raises."""
    p = path.strip()
    if len(p) >= 2 and p.startswith('"') and p.endswith('"'):
        try:
            return p[1:-1].encode("utf-8").decode("unicode_escape")
        except (UnicodeDecodeError, UnicodeEncodeError):
            return p[1:-1]
    return p


def split_porcelain(porcelain: str) -> tuple[bool, list[str]]:
    """(any TRACKED modification, untracked paths) from `git status --porcelain`.

    The split is here, at the measurement, and not at each consumer — see
    Staleness. A rename line is `R  old -> new` and a conflict is `UU path`;
    neither starts with `?? `, so both land on the tracked side, which is where
    they belong. `!! ` (ignored) is only emitted under --ignored, which nothing
    here passes, but it is excluded explicitly rather than counted as a
    modification if some future caller adds the flag.
    """
    tracked = False
    untracked: list[str] = []
    for line in porcelain.splitlines():
        if not line.strip():
            continue
        if line.startswith("?? "):
            untracked.append(unquote_status_path(line[3:]))
        elif line.startswith("!! "):
            continue
        else:
            tracked = True
    return tracked, untracked


# Tracked files that st ITSELF writes into an agent's tree. A modification
# confined to a provisioned block is not the agent's unsaved work, so it must not
# raise the loss gate — see `provisioned_only` for why that distinction is
# load-bearing rather than tidy.
PROVISIONED_TRACKED_PATHS = ("CLAUDE.md",)


def tracked_paths_from_porcelain(porcelain: str) -> list[str]:
    """The TRACKED paths in `git status --porcelain`, in order.

    `split_porcelain` deliberately returns only a bool for the tracked side,
    because every consumer until now asked "is anything modified". Deciding
    WHETHER THAT MODIFICATION IS OURS needs the names, so they are collected
    here rather than by widening that function's contract under its callers.

    A rename (`R  old -> new`) yields `old -> new` as one string on purpose: it
    will not match a provisioned path, so a rename can never be waved through as
    provisioned dirt. Silence in the direction of still gating.

    ⚠ SPLIT, NEVER SLICE AT A FIXED OFFSET. The porcelain status field is two
    columns and a space, so `line[3:]` looks right — but `_git` returns
    `r.stdout.strip()`, which eats the leading space of the FIRST line only. So
    ` M CLAUDE.md` arrives as `M CLAUDE.md` and a fixed slice returns
    `LAUDE.md`, while every LATER line keeps its space and parses correctly. One
    wrong path in a list of right ones, position-dependent — it cost a debugging
    pass here, and it silently defeats the exemption rather than breaking loudly.

    `split_porcelain` is unaffected and is not a latent instance of this: it only
    tests `startswith("?? ")`/`"!! "`, and those codes occupy both columns, so
    they carry no leading space for `strip()` to remove.
    """
    out: list[str] = []
    for line in porcelain.splitlines():
        if not line.strip() or line.lstrip().startswith(("?? ", "!! ")):
            continue
        parts = line.split(maxsplit=1)
        if len(parts) == 2:
            out.append(unquote_status_path(parts[1]))
    return out


def strip_tooling_block(text: str) -> str:
    """`text` with every provisioned tooling block removed, trailing space normalized.

    Comparing STRIPPED forms is used instead of parsing a diff because it answers
    the question directly: if the file with the block removed equals HEAD with the
    block removed, then the block is the ONLY difference. A diff-parsing version
    has to decide what counts as "inside" a hunk, and gets it wrong at the edges.
    """
    from .tooling import BEGIN, END
    lines = text.splitlines()
    out: list[str] = []
    skipping = False
    for line in lines:
        if not skipping and line.strip() == BEGIN:
            skipping = True
            continue
        if skipping:
            if line.strip() == END:
                skipping = False
            continue
        out.append(line)
    # An UNTERMINATED block (BEGIN with no END) means we never stopped skipping,
    # and the tail of the file has been swallowed. That is a malformed tree, not
    # a clean one: return the original so the caller sees a real difference and
    # keeps gating.
    if skipping:
        return text.rstrip()
    return "\n".join(out).rstrip()


def provisioned_only(dest: Path | str, path: str, run: GitRunner = _git) -> bool:
    """True when `path` differs from HEAD ONLY inside a provisioned tooling block.

    THIS IS A LOSS GATE, so every uncertainty resolves to False — an unreadable
    file, a missing HEAD blob, a decode error all mean "cannot tell", and cannot
    tell is not clean. The same rule `tree_staleness` keeps for a failed status.
    """
    if path not in PROVISIONED_TRACKED_PATHS:
        return False
    rc, head = run(dest, "show", f"HEAD:{path}")
    if rc != 0:
        return False
    try:
        work = (Path(dest) / path).read_text(encoding="utf-8")
    except (OSError, UnicodeDecodeError):
        return False
    try:
        return strip_tooling_block(head) == strip_tooling_block(work)
    except Exception:
        return False


def run_with_group_timeout(cmd, timeout, **kwargs):
    """subprocess.run(), but a timeout kills the whole PROCESS GROUP.

    ⚠ `subprocess.run(..., timeout=)` KILLS ONLY THE DIRECT CHILD (aegis-ujz5gf).
    `git pull` has by then spawned `git fetch`, which has spawned `ssh`. Those
    grandchildren survive the parent's death, are orphaned, get adopted by
    `systemd --user`, and hang forever against an unreachable remote. Measured
    2026-09-08: **45 hung `git fetch` processes, 39 of them reparented to the
    subreaper, each with a live ssh child, ages spread 127s..869s — one per
    dispatch, accumulating with no upper bound.**

    `start_new_session=True` is what makes the kill both possible and safe: the
    child becomes a session and process-group LEADER, so `killpg` reaches every
    descendant AND cannot reach back into our own group. Without it, killpg on
    our own pgid would take down the caller — the same self-matching hazard as a
    `pkill -f` pattern that matches the watcher.

    ⚠ THE SYMPTOM DRAINS ON ITS OWN WHEN THE REMOTE STOPS HANGING, AND THAT IS
    NOT A FIX. When the forge went from banner-exchange TIMEOUT to connection
    REFUSED the orphans died and the count fell 45 -> 0 within the hour, because
    a refused connect fails fast and never reaches the state that leaks. The
    defect is unchanged; only the remote's failure mode moved. Do not read a
    clean `ps` as this being fixed.

    TERM first, then KILL: git and ssh clean up their own temporary state on
    TERM, and a pack-write interrupted by KILL is how a repo acquires a stale
    lock file. Escalate only if TERM is ignored.
    """
    import signal
    kwargs.pop("start_new_session", None)
    proc = subprocess.Popen(cmd, start_new_session=True, **kwargs)
    try:
        out, err = proc.communicate(timeout=timeout)
        return subprocess.CompletedProcess(cmd, proc.returncode, out, err)
    except subprocess.TimeoutExpired:
        _kill_group(proc)
        raise


def _kill_group(proc) -> None:
    """TERM then KILL the process group led by `proc`. Never raises.

    Every failure here is benign and must stay silent-but-harmless: the group is
    already gone (ProcessLookupError), we cannot signal it (PermissionError), or
    the platform has no killpg. Falling back to killing the direct child leaves
    us no worse off than the behaviour this function replaces.
    """
    import signal
    try:
        pgid = os.getpgid(proc.pid)
    except Exception:
        try:
            proc.kill()
        except Exception:
            pass
        return
    for sig in (signal.SIGTERM, signal.SIGKILL):
        try:
            os.killpg(pgid, sig)
        except ProcessLookupError:
            return
        except Exception:
            break
        try:
            proc.communicate(timeout=5)
            return
        except Exception:
            continue
    try:
        proc.kill()
        proc.communicate(timeout=5)
    except Exception:
        pass


#: How long to wait on a remote-reachability probe. Short on purpose: during a
#: real outage ssh answers "connection refused" instantly, so the timeout exists
#: for the HANG, which is the case that would make a cycle gate slower than the
#: wall it is trying to save the agent from.
REACHABILITY_TIMEOUT = 10


def remote_reachable(dest: Path | str, run: GitRunner | None = None,
                     cache: dict | None = None) -> bool | None:
    """Can this tree's push remote be reached RIGHT NOW? True / False / None.

    THREE-STATE, and None is the important one: `None` means COULD NOT TELL and
    callers must treat it as they would True — i.e. keep gating. Only a
    positively measured failure may relax anything, because the whole point of
    a loss gate is that uncertainty resolves toward keeping work safe.

    Cached by remote URL, since a fleet's worktrees mostly share one forge and
    the honest answer for the second tree is the answer from the first.
    """
    run = run or _git
    cache = cache if cache is not None else {}
    rc, out = run(dest, "config", "--get-regexp", r"^remote\..*\.url$")
    if rc != 0 or not out.strip():
        # No remote at all is not "unreachable" — it is a different situation
        # (work that was never going anywhere from here) and this function must
        # not launder it into a reason to stop gating.
        return None
    urls = []
    for line in out.splitlines():
        parts = line.split(maxsplit=1)
        if len(parts) == 2 and parts[1] not in urls:
            urls.append(parts[1])
    verdicts = []
    for url in urls:
        if url not in cache:
            try:
                r = run_with_group_timeout(
                    ["git", "ls-remote", "--exit-code", "-h", url],
                    REACHABILITY_TIMEOUT,
                    stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
                cache[url] = r.returncode == 0
            except subprocess.TimeoutExpired:
                cache[url] = False
            except Exception:
                cache[url] = None
        verdicts.append(cache[url])
    if any(v is True for v in verdicts):
        return True          # somewhere to push exists
    if verdicts and all(v is False for v in verdicts):
        return False         # every push target measured unreachable
    return None


#: How long a fetchless staleness reading stays worth calling "ok".
#:
#: NOT arbitrary, and not a guess about networks: this fleet ff-pulls a crew
#: clone on every dispatch and at every tend cycle (5 min), so a tree that has
#: had NO successful contact with its remote in six hours is not being kept
#: current by anything. Past this, the honest cell is "cannot tell", not "ok".
MEASUREMENT_HORIZON_SECONDS = 6 * 3600


def ref_last_updated(dest: Path | str, ref: str) -> "float | None":
    """When we last SUCCESSFULLY learned this remote-tracking ref, as an mtime.

    MEASURED 2026-09-11, two arms, and the arms are the whole reason this reads
    the REF and not `FETCH_HEAD`:

        successful fetch -> loose ref mtime ADVANCES, FETCH_HEAD advances
        FAILED fetch     -> loose ref mtime UNCHANGED, FETCH_HEAD ADVANCES ANYWAY

    So FETCH_HEAD answers "when did we last TRY", which during an outage is
    "seconds ago, continuously" — it would report a frozen ref as fresh and
    reproduce the exact defect this is here to close, one level down. The ref
    itself only moves when the remote actually answered. (A successful PUSH also
    updates it, which is correct: that is real contact with the remote.)

    Falls back to packed-refs, because a freshly cloned repo has NO loose ref
    file at all — its refs are packed, and reading only the loose path would
    report every fresh clone as never-contacted. None when neither exists, and
    the caller must treat None as UNKNOWN rather than as old or as fresh.
    """
    d = Path(dest)
    # `ref` arrives as "origin/main"; the loose path mirrors it verbatim.
    candidates = [d / ".git" / "refs" / "remotes" / ref,
                  d / ".git" / "packed-refs"]
    best = None
    for c in candidates:
        try:
            m = c.stat().st_mtime
        except OSError:
            continue
        best = m if best is None else max(best, m)
    return best


def publication_remotes(dest: Path | str, run: GitRunner = _git) -> list[str]:
    """Current branch's tracked remote plus explicitly trusted publication peers.

    Main's upstream is only a fallback. A fork worktree may deliberately publish
    somewhere different from the repository's integration branch.
    """
    rc, out = run(dest, "remote")
    names = out.splitlines() if rc == 0 else []
    # A declared mirror holds rewritten (scrubbed, squashed) history, so a ref
    # there can never prove this tree's commits were published (aegis-x74). An
    # invalid role leaves nothing provable: the caller reports that and gates.
    mirrors, refusal = mirror_remotes(Path(dest), names, run)
    if refusal:
        return []
    names = [n for n in names if n not in mirrors]
    rc, branch = run(dest, "symbolic-ref", "--quiet", "--short", "HEAD")
    tracked = None
    if rc == 0:
        rc, value = run(dest, "config", "--get", f"branch.{branch}.remote")
        if rc == 0 and value in names:
            tracked = value
    selected = [tracked] if tracked else []
    selected += [name for name in names if name not in selected
                 and _explicit_push_peer(Path(dest), name, run)]
    if not selected:
        ref, _ = upstream_ref(dest, run=run)
        selected = [name for name in sorted(names, key=len, reverse=True)
                    if ref and ref.startswith(name + "/")][:1]
    return selected


def per_install_changes(dest: Path | str, paths: list[str],
                        run: GitRunner = _git) -> tuple[str, ...]:
    """Exact committed declarations exempt unstaged modifications from cycling only.

    Read policy from HEAD: adding a local declaration must not turn arbitrary
    unfinished work into install state. Staged edits, conflicts, renames and
    deletions remain work to checkpoint. Never change the index or file bytes.
    """
    rc, body = run(dest, "show", "HEAD:.st-per-install")
    if rc:
        return ()
    declared = set()
    for line in body.splitlines():
        path = line.strip()
        if not path or path.startswith("#"):
            continue
        parts = path.split("/")
        if (path == ".st-per-install" or any(p in ("", ".", "..") for p in parts)
                or any(c in path for c in "*?[]\\") or Path(path).is_absolute()):
            return ()
        declared.add(path)
    accepted = []
    for path in paths:
        if path not in declared:
            continue
        file = Path(dest) / path
        if file.is_symlink() or not file.is_file():
            continue
        # A staged change is deliberately queued for publication, not install
        # wiring. This also rejects unresolved index entries.
        rc, _ = run(dest, "diff", "--cached", "--quiet", "--", path)
        if rc:
            continue
        rc, names = run(dest, "diff", "--name-only", "--diff-filter=M", "--", path)
        if rc == 0 and unquote_status_path(names) == path:
            accepted.append(path)
    return tuple(accepted)


def tree_staleness(dest: Path | str, run: GitRunner = _git,
                   fetch: bool = False,
                   untracked_all: bool = False,
                   fetch_timeout: float = 60,
                   tracked_only: bool = False,
                   cycle_per_install: bool = False) -> Staleness:
    """Measure a tree against its resolved upstream. NEVER writes, never pulls.

    `fetch` is OFF by default and that is a design constraint, not laziness: this
    is called from an EDIT-TIME hook (aegis-ib65p decision 5), and a hook that
    hit the network on every edit would be switched off within a day — at which
    point it protects nothing. Reading already-fetched refs is nearly free and is
    honest about what it is: "as of the last fetch". The dispatch path, which
    runs once and can afford it, passes fetch=True.
    `tracked_only` checks the current branch and explicitly trusted publication
    remotes. Only refs from successfully refreshed peers certify publication.
    """
    # NOT A GIT WORKING TREE IS NOT AN UNREADABLE GIT WORKING TREE, and the two
    # were the same answer here until 2026-09-21. `upstream_ref` cannot tell them
    # apart — `git remote` in a plain directory fails exactly as it does in a repo
    # with no remote — so both came back as an `error`, and `cycle.assess` acts on
    # `error` as "a tree we could not read, which might hold the only copy of
    # something".
    #
    # For a directory that is not a repository that premise is simply false.
    # There are no commits, so nothing can be dirty, nothing can be unpushed, and
    # a cycle relaunches the same clone and leaves the files exactly where they
    # are — the same reasoning that already makes untracked files a notice rather
    # than a gate. The consequence of getting it wrong was not theoretical: this
    # host's administrator workspace is a plain directory, so `st agent cycle
    # hammond` refused on it PERMANENTLY, and the remedy the refusal named
    # ("commit and `st repo push` first") is not available in a directory with no
    # repository to commit to. A refusal whose only exit does not exist is a
    # permanent one, which is the failure mode aegis-5ewwhl and aegis-tig80i were
    # each filed to remove.
    #
    # NARROW ON PURPOSE. Only "there is no repository here" is downgraded. A real
    # repository that merely has no upstream configured still reports an error and
    # still gates, because that one HAS commits and this is not the change that
    # should decide what happens to them.
    rc_tree, _out = run(dest, "rev-parse", "--is-inside-work-tree")
    if rc_tree != 0:
        why = (f"{dest} is not a git working tree — nothing here can be "
               f"committed, pushed or stranded")
        return Staleness(ref=None, note=why, error=None)
    selected = publication_remotes(dest, run) if fetch and tracked_only else []
    if fetch and tracked_only:
        if not selected:
            return Staleness(ref=None, error="cannot resolve publication remote")
        # Publication is about HEAD, not main's freshness. In particular a
        # deleted tracked feature branch must still yield an orphan count.
        ref, note = "HEAD", None
    else:
        ref, note = upstream_ref(dest, run=run)
        if ref is None:
            return Staleness(ref=None, note=note, error=note)
    unverified = None
    remote = ", ".join(selected) or None
    refreshed = []
    if fetch:
        # --prune IS LOAD-BEARING, not tidiness (tim, aegis-ib65p). A plain fetch
        # does NOT delete remote-tracking refs for branches deleted upstream, and
        # fetch.prune is unset here at local, global AND system scope. Those dead
        # refs are still `--remotes`, so a commit whose only remote ref has been
        # deleted counts as SAFE - reported as on-a-remote when it is on no
        # remote at all.
        #
        # THE ASYMMETRY IS WHY THIS MATTERS MORE THAN THE LAST TWO CORRECTIONS.
        # Stale BEHIND data over-reports: noise, and noise is survivable. Stale
        # AHEAD data UNDER-reports: a commit declared safe that is already gone,
        # which is the single failure mode a data-loss metric may not have.
        # Measured in a live worktree: 3 refs would prune, each able to launder
        # an orphan into "safe".
        #
        # "As of the last fetch" does NOT cover it, which is the subtle part -
        # the lying ref SURVIVES the fetch. Only the prune removes it.
        rcf = 0
        for target in selected or ["--all"]:
            fetch_args = ("fetch", "--prune", "--quiet", target)
            if run is _git:
                result, _ = run(dest, *fetch_args, timeout=fetch_timeout)
            else:
                result, _ = run(dest, *fetch_args)
            if result == 0:
                refreshed.append(target)
            else:
                rcf = result
        if rcf != 0:
            # A FETCH WE ASKED FOR AND DID NOT GET MAKES EVERY COUNT BELOW A LIE
            # (aegis-bqcjws sibling, wu 2026-09-11). The caller passed fetch=True
            # precisely because "as of the last fetch" was not good enough. When
            # that fetch fails, the remote-tracking ref is FROZEN at whatever it
            # held, and `rev-list HEAD..<ref>` then compares the tree against
            # ITSELF: it returns 0, and 0 renders as "current with origin/main".
            #
            # So the failure mode is not a missing answer, it is a CONFIDENT
            # WRONG ONE, and it points the reassuring way. Measured on this fleet
            # during the forge sshd outage: every crew clone's keep-current pull
            # was refused over ssh, so every comparison trivially passed and
            # `st crew` rendered agents "current" while they were 21 and 16
            # commits behind. The author of this fix hit it in the same hour --
            # a failed fetch, then `0 behind` reported against a true 19.
            #
            # This is the same rule the `status` read below already follows
            # ("CANNOT TELL IS NOT CLEAN") and the one Staleness.render() was
            # built for: it already prints `staleness UNKNOWN (<error>)`, and
            # current() already returns False when error is set. The machinery
            # was all here; only the return code was being thrown away.
            # ...BUT IT DOES NOT MAKE THE LOSS-RISK FIELDS A LIE, AND
            # RETURNING HERE COST THE FLEET ITS CYCLE PATH (aegis-5ewwhl).
            # This used to `return` with `error` set. `cycle.assess` treats a
            # tree it could not READ as a risk — correctly — so during the forge
            # sshd outage EVERY tree became a risk and `st agent cycle` refused
            # fleet-wide, on clean trees with nothing unpushed. Sessions then
            # grew past the context wall with the cycle wall itself refusing the
            # remedy, and the refusal was permanent: no amount of committing or
            # pushing clears a dead remote.
            #
            # So mark the BEHIND count unmeasured and carry on measuring
            # `unpushed`, `dirty` and `untracked`, which a frozen ref cannot
            # under-report (see Staleness.unverified). The gate keeps the only
            # signal it exists for.
            unverified = (f"fetch failed against {remote or ref} — the remote-tracking "
                          f"ref is frozen, so a behind-count here would compare "
                          f"the tree against itself. Loss risk below IS measured")
        if tracked_only:
            rc_up, candidate = run(dest, "rev-parse", "--abbrev-ref", "@{upstream}")
            if rc_up != 0:
                candidate, _ = upstream_ref(dest, run=run)
            if candidate and any(candidate.startswith(name + "/") for name in refreshed):
                ref = candidate
            else:
                unverified = unverified or "no refreshed upstream for a currency comparison"
        else:
            ref, note = upstream_ref(dest, run=run)
            if ref is None:
                return Staleness(ref=None, note=note, error=note)
    rc, behind = run(dest, "rev-list", "--count", f"HEAD..{ref}")
    # NOT `{ref}..HEAD` — see Staleness.unpushed. That measures ahead-of-main and
    # flags every open feature branch as stranded; this asks whether the commits
    # exist on ANY remote ref, which is the question "is this work anywhere but
    # here" actually means.
    # A skipped remote may retain a deleted branch. It cannot certify that a
    # commit is safely published when only the tracked remote was refreshed.
    if selected:
        saved_refs = [f"--remotes={name}" for name in refreshed]
    else:
        # A declared mirror holds rewritten history and never proves a commit
        # was published (aegis-x74); a remote whose role cannot be read is not
        # trusted as proof either. No such remote: the original `--remotes`.
        rc_r, names = run(dest, "remote")
        names = names.split() if rc_r == 0 else []
        mirrors, bad = mirror_remotes(Path(dest), names, run)
        if bad:
            mirrors = [n for n in names if _push_role(Path(dest), n, run)
                       not in (None, "peer")]
        saved_refs = ([f"--remotes={n}" for n in names if n not in mirrors]
                      if mirrors else ["--remotes"])
    rc2, unpushed = run(dest, "rev-list", "--count", "HEAD", "--not", *saved_refs)
    if rc != 0 or rc2 != 0:
        return Staleness(ref=ref, note=note,
                         error=f"could not count commits against {ref}")
    landed = ()
    if unpushed.isdigit() and int(unpushed):
        from . import landed as landing
        code, orphan_text = run(dest, "rev-list", f"--max-count={landing.LIMIT}",
                                "HEAD", "--not", *saved_refs)
        candidates = [oid for oid in orphan_text.splitlines() if landing.SHA.fullmatch(oid)]
        trusted = refreshed if selected else [n for n in names if n not in mirrors]
        if code == 0 and candidates:
            cleared, why = landing.classify(dest, candidates, trusted, run,
                                            network=bool(fetch and refreshed))
            unpushed = str(max(0, int(unpushed) - len(cleared)))
            landed = tuple(why)
    status_args = ["status", "--porcelain"]
    if untracked_all:
        # Directory-collapsed output (`?? .playwright-mcp/`) is enough to COUNT
        # untracked work but not to name a credential inside it, and naming it is
        # the whole job on the cycle path. Off by default because the edit-time
        # hook calls this on every edit and must not walk an untracked tree.
        status_args.append("--untracked-files=all")
    rc3, porcelain = run(dest, *status_args)
    if rc3 != 0:
        # CANNOT TELL IS NOT CLEAN. A failed status must not read as a tidy tree,
        # because the whole point of the flag is to stop a refresh from acting.
        return Staleness(
            ref=ref,
            behind=int(behind) if behind.isdigit() else 0,
            unpushed=int(unpushed) if unpushed.isdigit() else 0,
            publication_remote=remote or "",
            landed=landed,
            dirty=True,
            note=note,
            unverified=unverified,
        )
    tracked_dirty, untracked = split_porcelain(porcelain)
    # ST'S OWN WRITING IS NOT THE AGENT'S UNSAVED WORK (aegis-c14kn6). st
    # provisions a delimited tooling block into TRACKED CLAUDE.md, which left 13
    # of 13 crew clones permanently dirty and every cycle refused — while the
    # rulebook forbids committing that file, so the refusal's own advice ("commit
    # and push first") was the one action the agent must never take. Measured: 10
    # of those 13 held ZERO unpushed commits, so this stranded them with every
    # remote healthy; it was read as forge-outage fallout for a day.
    #
    # Same argument as aegis-4hwpdb, which took untracked strays out of this gate:
    # a guard whose exit path is "commit it" is harmful when the dirt is not the
    # agent's to commit. Narrow on purpose — only the exact provisioned paths, and
    # only when the change is CONFINED to the block. An agent's own edit to
    # CLAUDE.md outside the block is real work and still gates.
    provisioned: tuple[str, ...] = ()
    per_install: tuple[str, ...] = ()
    if tracked_dirty:
        paths = tracked_paths_from_porcelain(porcelain)
        if cycle_per_install:
            per_install = per_install_changes(dest, paths, run)
            paths = [p for p in paths if p not in per_install]
            if per_install and not paths:
                tracked_dirty = False
        if paths and all(p in PROVISIONED_TRACKED_PATHS for p in paths):
            # At most one extra git call, and only in the case that would
            # otherwise refuse — this runs on the edit-time hook path too.
            if all(provisioned_only(dest, p, run) for p in paths):
                provisioned = tuple(paths)
                tracked_dirty = False
    import time as _time
    _upd = ref_last_updated(dest, ref)
    return Staleness(
        ref=ref,
        measured_age=(None if _upd is None else max(0.0, _time.time() - _upd)),
        behind=int(behind) if behind.isdigit() else 0,
        unpushed=int(unpushed) if unpushed.isdigit() else 0,
        publication_remote=remote or "",
        landed=landed,
        dirty=tracked_dirty,
        provisioned=provisioned,
        per_install=per_install,
        untracked=tuple(untracked[:UNTRACKED_SAMPLE_CAP]),
        untracked_count=len(untracked),
        note=note,
        unverified=unverified,
    )


def ensure_worktree(repo: Path | str, agent: str, base: str = "origin/main",
                    add: WorktreeAdd = git_worktree_add) -> str:
    """Guarantee an isolated per-agent worktree off a SHARED project repo; return
    it as a cwd. Idempotent: an existing worktree is returned untouched (present
    means present — never re-fetch/reset a tree that may hold uncommitted work,
    the same rule ensure_workspace keeps).

    RAISE rather than hand back a path we did not verify, exactly like
    ensure_workspace — an agent launched into a half-made worktree is the silent
    failure this refuses.
    """
    shared = _shared_repo(repo)
    if not (shared / ".git").exists():
        raise WorkspaceError(
            f"no shared git checkout at {shared} to provision a worktree from — "
            f"refusing to invent one. Fix: pass the path to the real checkout."
        )
    dest = worktree_for(shared, agent)
    if dest.is_dir():
        return str(dest)                 # already provisioned — idempotent
    if dest.exists():
        raise WorkspaceError(
            f"worktree path for {agent} off {shared} is not a directory: {dest}. "
            f"Refusing to launch into it."
        )
    add(shared, dest, agent, base)
    if not dest.is_dir():
        raise WorkspaceError(
            f"worktree for {agent} off {shared} still does not exist after add: "
            f"{dest}"
        )
    return str(dest)


def cleanup_worktree(repo: Path | str, agent: str, base: str = "origin/main",
                     remove: WorktreeRemove = git_worktree_remove,
                     holds_work: WorktreeHoldsWork = git_worktree_holds_work,
                     root=None
                     ) -> bool:
    """Remove agent's worktree IFF it is unchanged; return whether it was removed.

    The isolation:worktree auto-clean — a worktree with no work in it is orphan
    clutter, but a worktree with uncommitted or unpushed work is an agent's
    output, and discarding that is the exact data-loss (aegis-repg) this whole
    line of work removes. So: keep on ANY sign of work, and on any uncertainty.
    Absent worktree -> nothing to do, returns False (not an error: gc is
    idempotent).
    """
    dest = worktree_for(repo, agent)
    if not dest.is_dir():
        return False                     # nothing to clean — idempotent
    from . import job_caller
    if why := job_caller.refusal(root, "remove a worktree"):
        raise WorkspaceError(why)
    # A RELOCATED worktree (root relief moved it and left a symlink) cannot be
    # removed by `git worktree remove`: git deletes the contents THROUGH the link,
    # then fails on the link, leaving an empty target and a dangling registry
    # (aegis-5ox, 2026-11-04). Refuse before ANY git call; the state is unchanged.
    if dest.is_symlink():
        raise WorkspaceError(
            f"{dest} is a relocated worktree (symlink to {dest.resolve()}); "
            f"--gc refuses BEFORE removing anything, because `git worktree remove` "
            f"would delete its contents through the link. Nothing was "
            f"changed. Retire it deliberately: remove the target with its owner, "
            f"then `git worktree prune` and the link."
        )
    from .ephemeral import is_ephemeral_name
    if is_ephemeral_name(agent):
        if root is None:
            return False
        from .event_cleanup import git
        from .workspace_preservation import guard, retire
        if guard(root, agent, dest, run=git):
            return False
    if holds_work(dest, base):
        return False                     # holds work — keep it, never discard
    remove(_shared_repo(repo), dest)
    if is_ephemeral_name(agent) and not dest.exists():
        retire(root, agent, dest)
    return True


# ── PUSH TO EVERY REMOTE (aegis-96few, ruled by arnold 2026-08-04) ────────────

@dataclass(frozen=True)
class PushOutcome:
    """What one remote did with the push. `remote` is ALWAYS populated.

    NAMING THE REMOTE IS THE POINT, not a nicety (arnold's requirement 2). A bare
    "push rejected" cannot be acted on when a repo has two live peers: the author
    cannot tell "my branch is behind" from "the other remote moved", and those
    have different next steps. Every field below exists so the failure line can
    say WHICH remote refused and WHY.
    """
    remote: str
    ok: bool
    up_to_date: bool = False
    non_ff: bool = False
    reason: str | None = None
    #: A declared mirror that was deliberately NOT contacted (aegis-x74). Not a
    #: failure, and never a publication: callers must not report it as pushed.
    skipped: bool = False


def _remote_authority(url: str) -> tuple[str, str]:
    """Return the conservative (host, owner) identity a push URL exposes.

    This is a SAFETY comparison, not URL canonicalisation.  Network remotes are
    considered peers only when both host and first path component agree.  Local
    paths are each their own authority: two bare repos may be intentional peers,
    but that fact is not derivable from their filenames and must be declared.
    """
    raw = (url or "").strip()
    scp = re.match(r"^(?:[^@/]+@)?([^:/]+):(.+)$", raw)
    if scp and "://" not in raw:
        host, path = scp.group(1), scp.group(2)
    else:
        parsed = urlsplit(raw)
        if parsed.hostname:
            host, path = parsed.hostname, parsed.path
        else:
            return "local", normalize_source(raw)
    owner = path.strip("/").split("/", 1)[0] if path.strip("/") else ""
    return host.lower(), owner.lower()


#: Declared push roles (aegis-x74). A `mirror` is advanced ONLY by its own
#: mirror protocol (e.g. a scrubbed, squashed public copy), so `st repo push`
#: never writes to it and it never proves publication.
PUSH_ROLES = ("peer", "mirror")


def _push_role(dest: Path | str, remote: str, run: GitRunner) -> str | None:
    """The remote's declared `st-push-role`, or None when it is not set.

    Only Git's exit 1 means "no such key". An unreadable config (exit 3, 128,
    ...) or a configured empty value is returned as an unrecognised marker so
    callers refuse it: a declaration meant to say "mirror" must never quietly
    read as an undeclared peer.
    """
    rc, value = run(dest, "config", "--get", f"remote.{remote}.st-push-role")
    if rc == 1:
        return None
    if rc != 0:
        return f"<unreadable: git config exit {rc}>"
    return value.strip().lower() or "<empty>"


def _explicit_push_peer(dest: Path | str, remote: str,
                        run: GitRunner) -> bool:
    """Was this remote explicitly approved for an every-remote push?

    A declared mirror never is, whatever `st-push-allowed` says: that flag only
    answered "is this ours?", and skein's public mirror carried it (aegis-x74).
    """
    role = _push_role(dest, remote, run)
    if role == "peer":
        return True
    if role is not None:
        return False
    rc, value = run(dest, "config", "--bool", "--get",
                    f"remote.{remote}.st-push-allowed")
    return rc == 0 and value.strip().lower() == "true"


def mirror_remotes(dest: Path | str, remotes: list[str],
                   run: GitRunner = _git) -> tuple[list[str], str]:
    """Split out declared mirrors. Returns (mirrors, refusal).

    A refusal names every remote whose role is not one of PUSH_ROLES; it is
    returned before anything is contacted, because guessing the role of a
    remote that may be a public mirror is exactly the x74 leak.
    """
    roles = {r: _push_role(dest, r, run) for r in remotes}
    invalid = [f"{r}={v}" for r, v in roles.items()
               if v is not None and v not in PUSH_ROLES]
    if invalid:
        return [], ("REFUSED BEFORE PUSH: unrecognised remote.<name>.st-push-role "
                    f"({', '.join(invalid)}); expected one of "
                    f"{'/'.join(PUSH_ROLES)}. No remote was contacted.")
    return [r for r in remotes if roles[r] == "mirror"], ""


def push_authority_refusal(dest: Path | str, run: GitRunner = _git,
                           remotes: list[str] | None = None) -> str:
    """Local-only authority decision shared by push and the cycle loss gate.

    An empty result means no authority conflict was established, not proof that
    a push can succeed. Unknown Git state must not waive the cycle loss gate.
    """
    if remotes is None:
        rc, out = run(dest, "remote")
        remotes = sorted(out.splitlines()) if rc == 0 else []
    if not remotes:
        return ""
    # Mirrors are never pushed, so they take no part in the authority decision.
    # A set that is ALL mirrors has nowhere to publish: that is a refusal, never
    # an empty "no conflict" that the cycle loss gate could read as clean.
    mirrors, refusal = mirror_remotes(dest, remotes, run)
    if refusal:
        return refusal
    if mirrors:
        remotes = [r for r in remotes if r not in mirrors]
        if not remotes:
            return ("REFUSED BEFORE PUSH: every configured remote is a declared "
                    f"mirror ({', '.join(mirrors)}); a mirror is advanced only by "
                    "its mirror protocol. No remote was contacted.")
    # PRE-FLIGHT EVERY REMOTE BEFORE CONTACTING ANY OF THEM (aegis-ke5ri).
    # `upstream` is a normal name for somebody else's repository.  Thinker's
    # origin is a personal fork of thinker while upstream is induktio/thinker; blindly
    # preserving the every-remote invariant would attempt to publish to a third
    # party.  A credential refusal is luck, not a guard.
    #
    # Same host+owner is the only relationship the URLs themselves establish.
    # Heterogeneous peers remain supported (shantytown needs them), but EACH must
    # be explicitly marked in the repo's common config.  Refusing the whole set
    # before the loop prevents the safety check itself from creating a partial
    # push.
    urls: dict[str, str] = {}
    for remote in remotes:
        url_rc, url = run(dest, "remote", "get-url", "--push", remote)
        urls[remote] = url.strip() if url_rc == 0 else ""
    authorities = {_remote_authority(urls[r]) for r in remotes}
    if len(authorities) > 1:
        unapproved = [r for r in remotes
                      if not _explicit_push_peer(dest, r, run)]
        if unapproved:
            listed = ", ".join(f"{r}={urls[r] or '<unreadable>'}" for r in remotes)
            reason = (
                "REFUSED BEFORE PUSH: configured remotes have different host/owner "
                f"authorities ({listed}). Unapproved: {', '.join(unapproved)}. "
                "One may be a third-party upstream; no remote was contacted. Only "
                "after verifying ownership and authorization, mark every intended "
                "peer with `git config remote.<name>.st-push-allowed true`."
            )
            # One PRE-FLIGHT outcome, not one copy per remote: the refusal is
            # about the set and no member was contacted.
            return reason

    return ""


def push_freeze_refusal(dest: Path | str, remotes: list[str],
                        run: GitRunner = _git) -> str:
    """Check every effective push URL against operator-recorded host freezes.

    Git resolves pushInsteadOf/pushurl here. All configured values are read so a
    repo-local empty value cannot erase a global hold. This is a local preflight,
    not a server lock or a claim that a prose-only freeze can be discovered.
    """
    for remote in remotes:
        rc, urls = run(dest, "remote", "get-url", "--push", "--all", remote)
        if rc or not urls.strip():
            return f"REFUSED BEFORE PUSH: {remote} push URLs unreadable; no push authorized."
        for url in urls.splitlines():
            # Git helper transports can execute arbitrary commands whose real
            # destination is not represented by the apparent URL authority.
            # Only ordinary Git transports expose a host we can freeze here.
            try:
                parsed = urlsplit(url)
                supported = (
                    parsed.scheme in ("ssh", "https", "http", "git")
                    and bool(parsed.hostname)
                ) if "://" in url else "::" not in url
                if parsed.scheme == "file" and "://" in url:
                    supported = parsed.hostname in (None, "", "localhost")
            except ValueError:
                supported = False
            if not supported:
                return (f"REFUSED BEFORE PUSH: {remote} uses an unsupported push "
                        "transport; no helper or push authorized.")
            host, _ = _remote_authority(url)
            if not re.fullmatch(r"[a-z0-9][a-z0-9.-]*", host):
                return (f"REFUSED BEFORE PUSH: {remote} host cannot be checked "
                        "against freeze configuration; no push authorized.")
            rc, reason = run(dest, "config", "--get-all", f"st.push-freeze.{host}")
            if rc == 1:
                continue
            if rc != 0:
                return (f"REFUSED BEFORE PUSH: freeze state for {remote} is unreadable "
                        f"(git config exit {rc}); no push authorized.")
            # Presence, including an empty reason, means HOLD. No time-based
            # expiry or command-line bypass silently releases an operator hold.
            return (f"REFUSED BEFORE PUSH: {remote} host {host} is write-frozen "
                    f"(st.push-freeze.{host}); no push authorized.")
    return ""


def push_every_remote(dest: Path | str, src: str, dst: str = "main",
                      run: GitRunner = _git,
                      push_run: PushRunner = _git_push, *,
                      selected_remotes: tuple[str, ...] | None = None) -> "list[PushOutcome]":
    """Push `src` to `dst` on EVERY configured remote. NEVER forces.

    WHY EVERY REMOTE. shantytown has two live peers, neither a mirror, and each
    agent's `wt/<name>` branch is configured to push to one of them — measured
    2026-08-04: 11 agents to forge, 5 to origin. So the one documented recipe
    lands in different places depending on WHOSE tree runs it, and any two agents
    on opposite sides re-fork the repo the moment both push. Every agent is
    correct from inside their own tree, which is why no amount of telling people
    to be careful fixes it: there is no wrong actor. Pushing every remote makes
    the split HARMLESS instead of requiring anyone to resolve it.

    WHY IT REFUSES INSTEAD OF FORCING. A non-fast-forward here means the other
    remote moved — someone else's work is on it. Converging two forked remotes
    never needs a force (a merge commit has both parents, so both pushes are
    fast-forwards; verified twice on 2026-08-04), so a force in this path could
    only ever be destroying work that git and its author both believe landed.
    That is aegis-repg/iaef at remote scale.

    PARTIAL SUCCESS IS REPORTED, NOT UNWOUND. If origin accepts and forge
    refuses, the origin push has happened and is not rolled back — un-pushing is
    a rewrite, which is the very thing this refuses to do. The caller is told
    exactly which remotes took it and which did not, and the fix is the same
    either way: fetch the refusing remote, merge, push again.
    """
    rc, out = run(dest, "remote")
    remotes = sorted(r.strip() for r in out.splitlines() if r.strip()) if rc == 0 else []
    if not remotes:
        return []

    refusal = push_authority_refusal(dest, run=run, remotes=remotes)
    if refusal:
        return [PushOutcome(remote="preflight", ok=False, reason=refusal)]

    if selected_remotes is not None:
        wanted = list(dict.fromkeys(selected_remotes))
        if not wanted or any(not r or r not in remotes for r in wanted):
            return [PushOutcome(remote="preflight", ok=False,
                reason="REFUSED BEFORE PUSH: selected remote is empty or unconfigured; "
                       "no remote was contacted.")]
        remotes = [r for r in remotes if r in wanted]

    # NEVER PUSH A DECLARED MIRROR (aegis-x74). A raw feature branch reached
    # skein's public, scrubbed GitHub mirror through this loop because the loop
    # had no word for "mirror". The role was validated by the preflight above.
    mirrors, _ = mirror_remotes(dest, remotes, run)
    outcomes: list[PushOutcome] = [
        PushOutcome(remote=m, ok=True, skipped=True,
                    reason=(f"{m} is a declared mirror (remote.{m}.st-push-role="
                            "mirror): not pushed; it is advanced only by its "
                            "mirror protocol."))
        for m in mirrors]
    peers = [r for r in remotes if r not in mirrors]
    refusal = push_freeze_refusal(dest, peers, run)
    if refusal:
        return [PushOutcome(remote="preflight", ok=False, reason=refusal)]
    from . import publication_text
    try:
        urls = []
        for remote in peers:
            rc, out = run(dest, "remote", "get-url", "--push", "--all", remote)
            if rc or not out.strip():
                raise publication_text.Refused("publication refused: push URLs unreadable")
            urls.extend(out.splitlines())
        publication_text.check_push(dest, urls, src, dst, run=run)
    except (ValueError, RuntimeError, OSError, subprocess.SubprocessError) as error:
        return [PushOutcome(remote="preflight", ok=False, reason=str(error))]
    for remote in peers:
        # Recheck immediately before each push as well as the whole-set check.
        # A new hold after an earlier publication is reported, never unwound.
        refusal = push_freeze_refusal(dest, [remote], run)
        if refusal:
            outcomes.append(PushOutcome(remote=remote, ok=False, reason=refusal))
            break
        rc, out, err = push_run(dest, "--porcelain", remote,
                                f"{src}:refs/heads/{dst}")
        if rc == 0:
            outcomes.append(PushOutcome(
                remote=remote, ok=True,
                up_to_date=any(ln.startswith("=") for ln in out.splitlines())))
            continue
        if rc == 124:
            outcomes.append(PushOutcome(remote=remote, ok=False,
                reason=f"{remote} INDETERMINATE: {err}; remaining peers were not attempted."))
            break
        # CLASSIFY FROM STDOUT, SHOW BOTH STREAMS (aegis-mmq38). Git's porcelain
        # ref status is the only place that says whether GIT rejected the ref,
        # and a pre-push hook decline leaves it empty precisely because Git never
        # got that far. Reading the merged text instead lets a guard's prose
        # ("...or fetch first from the internal forge") be mistaken for Git's own
        # verdict — measured to report BOTH remotes as non-fast-forward while one
        # was a clean fast-forward and the other a content refusal, and then to
        # prescribe a fetch-and-merge that cannot clear a content refusal at all.
        non_ff = _push_rejected_non_ff(out)
        joined = "\n".join(part for part in (out, err) if part)
        detail = f"\n{joined}" if joined else ""
        attempt = f"(pushing {src} -> {dst} from {dest})"
        if non_ff:
            reason = (f"{remote} REFUSED: non-fast-forward {attempt}. {remote} has "
                      f"commits this branch does not. Fetch it and merge — never "
                      f"force: `git fetch {remote} && git merge {remote}/{dst}` "
                      f"then push again. A merge commit fast-forwards on BOTH "
                      f"remotes.{detail}")
        else:
            # NO GUESS, AND NO REMEDY WE CANNOT JUSTIFY. Git or a hook refused
            # and said why on the streams below; a wrapper that summarises a
            # refusal destroys the only thing the refusal was worth.
            fallback = (f" git produced no output — reproduce it directly with:"
                        f" git -C {dest} push {remote} {src}:refs/heads/{dst}")
            reason = (f"{remote} FAILED {attempt} — the push was rejected and the "
                      f"reason is below verbatim. This is NOT a non-fast-forward:"
                      f" fetching and merging will not clear it."
                      f"{detail or fallback}")
        outcomes.append(PushOutcome(remote=remote, ok=False, non_ff=non_ff,
                                    reason=reason))
    return outcomes
