"""Which Codex release each half of a Remote Control card actually runs.

A Codex crew pane is a thin TUI client (``codex --remote unix://...``). The
process that talks to OpenAI, and owns the model catalog, is the card's
``codex app-server`` daemon. The two run DIFFERENT packages:

  * the TUI runs the role's ``<CODEX_HOME>/packages/standalone/current``;
  * the daemon runs the shared ``app-server-daemon/current`` package.

An upgrade that moved only the role's standalone ``current`` therefore changed
the client and left every daemon on the old release. A newer model was then
refused by the old server ("not supported"), and that refusal was read as an
account limit rather than a stale daemon. Upgrading the TUI alone looked like
an upgrade for hours. This module makes the two releases comparable, lets a
launch carry the shared daemon package forward to the role's release, and lets
``st crew`` report a live daemon whose release differs from its role's.
"""
from __future__ import annotations

import json
import os
import re
import shutil
import stat
import sys
import tempfile
from dataclasses import dataclass
from pathlib import Path

_VERSION = re.compile(r"(\d+)\.(\d+)\.(\d+)")
LOCK_WAIT_S = 60.0


def daemon_root() -> Path:
    """The shared, disk-backed daemon package every Codex card launches from."""
    base = Path(os.environ.get("XDG_DATA_HOME", Path.home() / ".local" / "share"))
    return base / "shantytown" / "codex" / "packages" / "app-server-daemon"


def key(version: str | None) -> tuple[int, ...] | None:
    match = _VERSION.fullmatch(version or "")
    return tuple(map(int, match.groups())) if match else None


def release_version(release: Path) -> str | None:
    """The release's declared version, or its directory-name prefix.

    ``codex-package.json`` is what the native installer writes; the directory
    name (``0.177.3-x86_64-unknown-linux-musl``) is the fallback for a payload
    that predates or omits it. A value that is not x.y.z is UNKNOWN (None).
    """
    try:
        declared = json.loads((release / "codex-package.json").read_text()).get("version")
        if key(declared) is not None:
            return declared
    except (OSError, ValueError, AttributeError):
        pass
    prefix = release.name.split("-", 1)[0]
    return prefix if key(prefix) is not None else None


def selected(package: Path) -> Path | None:
    """The release directory ``package/current`` selects, inside its releases."""
    try:
        release = (package / "current").resolve(strict=True)
        releases = (package / "releases").resolve(strict=True)
    except (OSError, RuntimeError):
        return None
    if release.parent != releases or not release.is_dir():
        return None
    return release


def selected_version(package: Path) -> str | None:
    release = selected(package)
    return release_version(release) if release is not None else None


def running_version(pid: int, proc: Path = Path("/proc")) -> str | None:
    """The release a live daemon was exec'd from, read off ``/proc/PID/exe``.

    Repointing ``current`` does not touch a running daemon; only its exe path
    says which release it really runs. That path keeps naming the release even
    after the payload is replaced (`` (deleted)`` suffix).
    """
    try:
        target = os.readlink(proc / str(pid) / "exe")
    except OSError:
        return None
    parts = Path(target.removesuffix(" (deleted)")).parts
    for index, part in enumerate(parts[:-1]):
        if part == "releases":
            name = parts[index + 1]
            prefix = name.split("-", 1)[0]
            return prefix if key(prefix) is not None else None
    return None


@dataclass(frozen=True)
class Drift:
    agent: str
    standalone: str | None  # role TUI release; None = UNKNOWN
    daemon: str | None      # live daemon release; None = UNKNOWN

    issue: str | None = None

    def advice(self) -> str:
        daemon, standalone = key(self.daemon), key(self.standalone)
        if daemon is None or standalone is None:
            return "verify the release information before restarting"
        if daemon > standalone:
            return "upgrade the role's standalone TUI"
        return f"restart the daemon with `st agent cycle {self.agent}`"

    def line(self) -> str:
        if self.issue:
            return f"{self.agent}: {self.issue} UNKNOWN"
        return (f"{self.agent}: daemon {self.daemon or 'UNKNOWN'}, "
                f"standalone TUI {self.standalone or 'UNKNOWN'}")


def drift(agent: str, role_home: Path, pids, proc: Path = Path("/proc")) -> Drift | None:
    """None when every live daemon runs the role's standalone release.

    No live daemon is not drift: there is nothing running to be stale, and the
    next launch reads the package again. An unreadable version on either side
    is reported as UNKNOWN, never rounded to a match.
    """
    if not pids:
        return None
    standalone = selected_version(role_home / "packages" / "standalone")
    daemons = {running_version(pid, proc) for pid in pids}
    if standalone is not None and daemons == {standalone}:
        return None
    daemon = next(iter(daemons)) if len(daemons) == 1 else None
    return Drift(agent, standalone, daemon)


def _manifest(path: Path) -> dict:
    from .codex_packages import manifest
    return manifest(path)


def upgrade_daemon(standalone: Path, durable: Path, *, wait: float = LOCK_WAIT_S) -> str:
    """Carry the shared daemon package forward to the role's standalone release.

    Only ever forward. The daemon package is shared by every Codex role, so a
    role whose standalone is older must not drag the daemon back for the roles
    that are ahead of it. Running daemons are untouched: the change reaches a
    card at its next daemon start, and ``st crew`` names the ones still behind.

    The copy and its integrity check run OUTSIDE the native ``install.lock``,
    in a private staging directory on the package filesystem; the lock is held
    only to recheck, rename the verified release into place and repoint
    ``current``. Copying and hashing a ~330 MiB release under the lock made a
    concurrent card launch, whose provisioning takes the same lock, refuse.
    The Codex updater and a concurrent launch still never see a half-installed
    release. An existing release directory with different bytes is refused,
    never overwritten; nothing is deleted. Returns a one-line account of what
    it did.
    """
    source = selected(standalone)
    wanted = release_version(source) if source is not None else None
    if source is None or key(wanted) is None:
        return "role standalone release is UNKNOWN; daemon package unchanged"
    have = selected_version(durable)
    if key(have) is not None and key(have) >= key(wanted):
        return f"daemon package {have} is current for standalone {wanted}"
    _source_custody(source)
    from .codex_packages import acquire_install_lock, native_install_lock
    releases = durable / "releases"
    if releases.is_symlink():
        raise RuntimeError("daemon releases must be a real directory")
    target = releases / source.name
    expected = _manifest(source)
    verified = False
    if target.exists() or target.is_symlink():
        _same_release(target, expected, source.name)
        verified = True
    stage = Path(tempfile.mkdtemp(prefix=".release-", dir=durable))
    try:
        copied = stage / source.name
        if not verified:
            shutil.copytree(source, copied, symlinks=True)
            if _manifest(copied) != expected:
                raise RuntimeError("daemon release copy integrity is UNKNOWN; "
                                   "daemon package unchanged")
        with native_install_lock(durable) as lock:
            try:
                acquire_install_lock(lock, wait)
            except BlockingIOError:
                raise RuntimeError("daemon install.lock stayed busy; "
                                   "daemon package unchanged") from None
            # Another launch may have upgraded it while this one copied or waited.
            have = selected_version(durable)
            if key(have) is not None and key(have) >= key(wanted):
                return f"daemon package {have} is current for standalone {wanted}"
            if releases.is_symlink():
                raise RuntimeError("daemon releases must be a real directory")
            releases.mkdir(mode=0o700, exist_ok=True)
            if target.exists() or target.is_symlink():
                if not verified:
                    # Another upgrader placed it while this one copied: rare,
                    # so its bytes are compared here rather than trusted.
                    _same_release(target, expected, source.name)
            else:
                if verified:
                    raise RuntimeError(f"daemon release {source.name} vanished during "
                                       "the upgrade; daemon package unchanged")
                copied.rename(target)
            with tempfile.TemporaryDirectory(prefix=".current-", dir=durable) as temp:
                staged = Path(temp) / "current"
                staged.symlink_to(Path("releases") / source.name, target_is_directory=True)
                staged.replace(durable / "current")
    finally:
        shutil.rmtree(stage, ignore_errors=True)
    return (f"daemon package {have or 'UNKNOWN'} -> {wanted} (role standalone); "
            "running daemons keep their release until their next start")


def _same_release(target: Path, expected: dict, name: str) -> None:
    if target.is_symlink() or _manifest(target) != expected:
        raise RuntimeError(f"daemon release {name} exists with different "
                           "contents; preserved, daemon package unchanged")


def _source_custody(source: Path) -> None:
    """The copied standalone release must be this user's, on persistent disk.

    Its bytes become the daemon every Codex card runs, so a release owned by
    someone else, or one on tmpfs that vanishes at reboot, is refused the same
    way the stopped-daemon migration refuses them.
    """
    from .codex_packages import filesystem
    info = source.lstat()
    if not stat.S_ISDIR(info.st_mode) or info.st_uid != os.getuid():
        raise RuntimeError("role standalone release must be a user-owned directory; "
                           "daemon package unchanged")
    if sys.platform.startswith("linux") and filesystem(source) in {"tmpfs", "ramfs"}:
        raise RuntimeError("role standalone release is RAM-backed; daemon package unchanged")


def live_daemons(proc: Path = Path("/proc")) -> dict[str, list[int]]:
    """Owned Codex control-server PIDs by card, from one /proc scan.

    Ownership is SHANTY_AGENT in the process environment and the kind is the
    remote-control argv, as in codex_daemon. This does not go through Codex's
    pid record: the record file name has changed under us before, and a reader
    keyed on a missing record reports every daemon as absent, which here would
    read as "no drift".
    """
    from .codex_daemon import _cmdline, _environ, _is_control_server
    found: dict[str, list[int]] = {}
    pids = [int(p.name) for p in proc.iterdir() if p.name.isdigit()]
    for pid in pids:
        if not _is_control_server(_cmdline(pid, proc)):
            continue
        agent = _environ(pid, proc).get("SHANTY_AGENT")
        if agent:
            found.setdefault(agent, []).append(pid)
    return found


def crew_drift(root, cards, proc: Path = Path("/proc")) -> list[Drift]:
    """Live Codex cards whose daemon release differs from their role's TUI.

    Reads only: /proc for each card's owned daemon and the role's standalone
    pointer. A card that is not Codex, or a deployment without Remote Control
    (no daemon at all), contributes nothing.
    """
    from .harness import CodexHarness, name_for
    from .provision import _codex_config
    try:
        if not CodexHarness._remote_control(root):
            return []
    except Exception:
        return [Drift("crew", None, None, "Remote Control configuration")]
    try:
        daemons = live_daemons(proc)
    except OSError:
        return [Drift("crew", None, None, "daemon process scan")]
    found = []
    for card in cards:
        pids = daemons.get(card.name)
        if not pids:
            continue
        try:
            if name_for(card, root=root) != "codex":
                continue
            config = _codex_config(card, root)
            if config is None:
                row = Drift(card.name, None, None, "role configuration")
            else:
                row = drift(card.name, config.resolve().parent, pids, proc)
        except Exception:
            row = Drift(card.name, None, None, "release comparison")
        if row is not None:
            found.append(row)
    return found
