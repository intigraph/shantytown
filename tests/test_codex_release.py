"""The Codex TUI and its app-server daemon run different packages.

An upgrade that moved only the role's standalone ``current`` left every daemon
on the old release, and nothing said so. These tests pin the comparison, the
forward-only launch upgrade, and the crew report, each including the case that
must say no.
"""
from __future__ import annotations

import fcntl
import json
import os
import subprocess
import sys
from pathlib import Path

import pytest

from shantytown import codex_release as release


def _release(package: Path, name: str, payload: bytes = b"bin", *, declared=None) -> Path:
    path = package / "releases" / name
    (path / "bin").mkdir(parents=True)
    (path / "bin" / "codex").write_bytes(payload)
    (path / "codex").symlink_to("bin/codex")
    version = declared if declared is not None else name.split("-", 1)[0]
    (path / "codex-package.json").write_text(json.dumps({"version": version}))
    return path


def _select(package: Path, name: str) -> None:
    current = package / "current"
    if current.is_symlink():
        current.unlink()
    current.symlink_to(Path("releases") / name)


def test_release_version_reads_the_declared_version_then_the_name(tmp_path):
    declared = _release(tmp_path, "0.177.3-x86_64-unknown-linux-musl")
    assert release.release_version(declared) == "0.177.3"
    (declared / "codex-package.json").write_text("not json")
    assert release.release_version(declared) == "0.177.3"
    odd = tmp_path / "releases" / "nightly"
    odd.mkdir()
    assert release.release_version(odd) is None


def test_selected_refuses_a_current_outside_its_releases(tmp_path):
    package = tmp_path / "pkg"
    _release(package, "0.161.0-x")
    _select(package, "0.161.0-x")
    assert release.selected_version(package) == "0.161.0"
    elsewhere = _release(tmp_path / "other", "0.177.3-x")
    (package / "current").unlink()
    (package / "current").symlink_to(elsewhere)
    assert release.selected_version(package) is None


def test_running_version_reads_the_exe_release_even_after_deletion(tmp_path):
    proc = tmp_path / "proc"
    (proc / "41").mkdir(parents=True)
    (proc / "41" / "exe").symlink_to(
        "/d/app-server-daemon/releases/0.161.0-x86_64-unknown-linux-musl/bin/codex (deleted)")
    (proc / "42").mkdir()
    (proc / "42" / "exe").symlink_to("/usr/bin/codex")
    assert release.running_version(41, proc) == "0.161.0"
    assert release.running_version(42, proc) is None
    assert release.running_version(43, proc) is None


def _daemon(proc: Path, pid: int, name: str) -> None:
    (proc / str(pid)).mkdir(parents=True)
    (proc / str(pid) / "exe").symlink_to(f"/d/releases/{name}/bin/codex")


def test_drift_names_a_daemon_left_behind_by_a_tui_only_upgrade(tmp_path):
    role = tmp_path / "role"
    standalone = role / "packages" / "standalone"
    _release(standalone, "0.177.3-x")
    _select(standalone, "0.177.3-x")
    proc = tmp_path / "proc"
    _daemon(proc, 7, "0.161.0-x")
    found = release.drift("grant", role, (7,), proc)
    assert found == release.Drift("grant", "0.177.3", "0.161.0")
    assert found.line() == "grant: daemon 0.161.0, standalone TUI 0.177.3"


def test_drift_is_silent_only_when_the_daemon_matches(tmp_path):
    role = tmp_path / "role"
    standalone = role / "packages" / "standalone"
    _release(standalone, "0.177.3-x")
    _select(standalone, "0.177.3-x")
    proc = tmp_path / "proc"
    _daemon(proc, 7, "0.177.3-x")
    assert release.drift("grant", role, (7,), proc) is None
    # No live daemon is nothing to be stale.
    assert release.drift("grant", role, (), proc) is None
    # An unreadable side is UNKNOWN, never rounded to a match.
    assert release.drift("grant", role, (99,), proc) == release.Drift("grant", "0.177.3", None)
    (standalone / "current").unlink()
    assert release.drift("grant", role, (7,), proc) == release.Drift("grant", None, "0.177.3")


def _packages(tmp_path):
    standalone = tmp_path / "role" / "packages" / "standalone"
    durable = tmp_path / "disk" / "app-server-daemon"
    durable.mkdir(parents=True)
    durable.parent.chmod(0o700)
    durable.chmod(0o700)
    _release(durable, "0.161.0-x", b"old")
    _select(durable, "0.161.0-x")
    return standalone, durable


def test_upgrade_copies_and_selects_the_newer_role_release(tmp_path):
    standalone, durable = _packages(tmp_path)
    _release(standalone, "0.177.3-x", b"new")
    _select(standalone, "0.177.3-x")
    note = release.upgrade_daemon(standalone, durable)
    assert "0.161.0 -> 0.177.3" in note
    assert os.readlink(durable / "current") == "releases/0.177.3-x"
    assert (durable / "current" / "codex").read_bytes() == b"new"
    # The old release is retained for rollback; nothing is deleted.
    assert (durable / "releases" / "0.161.0-x" / "bin" / "codex").read_bytes() == b"old"
    assert not [p for p in durable.iterdir() if p.name.startswith(".")]
    assert "is current" in release.upgrade_daemon(standalone, durable)


def test_upgrade_never_drags_a_shared_daemon_backwards(tmp_path):
    standalone, durable = _packages(tmp_path)
    _release(standalone, "0.150.0-x", b"older")
    _select(standalone, "0.150.0-x")
    assert "is current" in release.upgrade_daemon(standalone, durable)
    assert os.readlink(durable / "current") == "releases/0.161.0-x"
    assert not (durable / "releases" / "0.150.0-x").exists()


def test_upgrade_refuses_to_overwrite_a_different_release_of_the_same_name(tmp_path):
    standalone, durable = _packages(tmp_path)
    _release(standalone, "0.177.3-x", b"new")
    _select(standalone, "0.177.3-x")
    _release(durable, "0.177.3-x", b"tampered")
    with pytest.raises(RuntimeError, match="different contents"):
        release.upgrade_daemon(standalone, durable)
    assert os.readlink(durable / "current") == "releases/0.161.0-x"
    assert (durable / "releases" / "0.177.3-x" / "bin" / "codex").read_bytes() == b"tampered"


def test_upgrade_waits_for_then_gives_up_on_a_held_install_lock(tmp_path):
    standalone, durable = _packages(tmp_path)
    _release(standalone, "0.177.3-x", b"new")
    _select(standalone, "0.177.3-x")
    with open(durable / "install.lock", "a+b") as held:
        fcntl.flock(held, fcntl.LOCK_EX)
        # flock is per open file description, so a second open contends.
        with pytest.raises(RuntimeError, match="busy"):
            release.upgrade_daemon(standalone, durable, wait=0.2)
    assert os.readlink(durable / "current") == "releases/0.161.0-x"


def test_unknown_role_release_leaves_the_daemon_alone(tmp_path):
    standalone, durable = _packages(tmp_path)
    assert "UNKNOWN" in release.upgrade_daemon(standalone, durable)
    assert os.readlink(durable / "current") == "releases/0.161.0-x"


@pytest.mark.skipif(not sys.platform.startswith("linux"), reason="launch wrapper is Linux-only")
def test_launch_wrapper_upgrades_before_the_daemon_starts(tmp_path, monkeypatch):
    from shantytown import codex_packages
    standalone, durable = _packages(tmp_path)
    _release(standalone, "0.177.3-x", b"new")
    _select(standalone, "0.177.3-x")
    home = tmp_path / "runtime" / "card"
    seen = tmp_path / "seen"
    code = ("import os,sys; open(sys.argv[2],'w').write("
            "os.readlink(os.path.join(sys.argv[1],'current')))")
    monkeypatch.setattr(codex_packages, "filesystem", lambda path: "ext4")
    monkeypatch.setattr(sys, "argv", [
        "codex_packages", "--home", str(home), "--durable", str(durable),
        "--standalone", str(standalone), "--run", "--",
        sys.executable, "-c", code, str(durable), str(seen)])
    assert codex_packages.main() == 0
    assert seen.read_text() == "releases/0.177.3-x"


@pytest.mark.skipif(not sys.platform.startswith("linux"), reason="launch wrapper is Linux-only")
def test_launch_wrapper_still_starts_when_the_upgrade_is_refused(tmp_path, monkeypatch, capsys):
    from shantytown import codex_packages
    standalone, durable = _packages(tmp_path)
    _release(standalone, "0.177.3-x", b"new")
    _select(standalone, "0.177.3-x")
    _release(durable, "0.177.3-x", b"tampered")
    monkeypatch.setattr(codex_packages, "filesystem", lambda path: "ext4")
    monkeypatch.setattr(sys, "argv", [
        "codex_packages", "--home", str(tmp_path / "runtime" / "card"),
        "--durable", str(durable), "--standalone", str(standalone), "--run", "--",
        sys.executable, "-c", "raise SystemExit(0)"])
    assert codex_packages.main() == 0
    assert "daemon package upgrade refused" in capsys.readouterr().err
    assert os.readlink(durable / "current") == "releases/0.161.0-x"


def _owned_daemon(proc: Path, pid: int, agent: str, name: str) -> None:
    _daemon(proc, pid, name)
    (proc / str(pid) / "cmdline").write_bytes(
        b"\0".join([f"/d/releases/{name}/bin/codex".encode(), b"app-server",
                     b"--remote-control", b"--listen", b"unix://", b"--managed-daemon"]))
    (proc / str(pid) / "environ").write_bytes(f"HOME=/h\0SHANTY_AGENT={agent}\0".encode())


def test_crew_drift_reads_live_codex_daemons_without_a_pid_record(tmp_path, monkeypatch):
    """Measured on the fleet: Codex records daemon.pid, not app-server.pid, so a
    reader keyed on the record saw no daemon at all and reported no drift
    while four daemons were two releases behind."""
    from shantytown import harness
    from shantytown.protocols import Agent
    role = tmp_path / "settings" / "codex" / "worker"
    role.mkdir(parents=True)
    (role / "config.toml").write_text("")
    standalone = role / "packages" / "standalone"
    _release(standalone, "0.177.3-x")
    _select(standalone, "0.177.3-x")
    proc = tmp_path / "proc"
    _owned_daemon(proc, 7, "grant", "0.161.0-x")
    _owned_daemon(proc, 8, "owen", "0.177.3-x")
    _owned_daemon(proc, 9, "ellie", "0.161.0-x")
    # An updater loop is not the control server, whatever release it runs.
    _daemon(proc, 10, "0.150.0-x")
    (proc / "10" / "cmdline").write_bytes(b"codex\0app-server\0daemon\0pid-update-loop")
    (proc / "10" / "environ").write_bytes(b"SHANTY_AGENT=owen\0")
    monkeypatch.setattr(harness.CodexHarness, "_remote_control", staticmethod(lambda root=None: True))
    monkeypatch.setattr(harness, "name_for", lambda card, root=None: card.harness or "claude")
    cards = [Agent(name="grant", role="worker", harness="codex"),
             Agent(name="owen", role="worker", harness="codex"),
             Agent(name="ellie", role="worker"),
             Agent(name="muldoon", role="worker", harness="codex")]
    assert release.live_daemons(proc) == {"grant": [7], "owen": [8], "ellie": [9]}
    assert release.crew_drift(tmp_path, cards, proc) == [release.Drift("grant", "0.177.3", "0.161.0")]
    monkeypatch.setattr(harness.CodexHarness, "_remote_control", staticmethod(lambda root=None: False))
    assert release.crew_drift(tmp_path, cards, proc) == []


def test_drift_advice_depends_on_which_release_is_older():
    behind = release.Drift("card", "0.10.0", "0.9.0")
    ahead = release.Drift("card", "0.9.0", "0.10.0")
    assert "st agent cycle card" in behind.advice()
    assert "upgrade the role's standalone" in ahead.advice()
    assert "cycle" not in ahead.advice()
    assert "cycle" not in release.Drift("card", None, "0.9.0").advice()


def test_crew_reports_unknown_when_process_scan_fails(tmp_path, monkeypatch):
    from shantytown import harness
    monkeypatch.setattr(harness.CodexHarness, "_remote_control", staticmethod(lambda root: True))
    row, = release.crew_drift(tmp_path, [], tmp_path / "missing")
    assert "UNKNOWN" in row.line()
    assert "process scan" in row.line()


def test_upgrade_refuses_a_hardlinked_install_lock(tmp_path):
    standalone, durable = _packages(tmp_path)
    _release(standalone, "0.177.3-x")
    _select(standalone, "0.177.3-x")
    lock = durable / "install.lock"
    lock.touch()
    (tmp_path / "alias").hardlink_to(lock)
    with pytest.raises(RuntimeError, match="custody"):
        release.upgrade_daemon(standalone, durable)
    assert release.selected_version(durable) == "0.161.0"


def test_crew_reports_unknown_when_role_lookup_fails(tmp_path, monkeypatch):
    from shantytown import harness
    from shantytown.protocols import Agent

    def unavailable(*args, **kwargs):
        raise OSError("unreadable configuration")

    proc = tmp_path / "proc"
    _owned_daemon(proc, 7, "card", "0.161.0-x")
    monkeypatch.setattr(harness.CodexHarness, "_remote_control", staticmethod(lambda root: True))
    monkeypatch.setattr(harness, "name_for", unavailable)
    cards = [Agent(name="card", role="worker", harness="codex")]
    row, = release.crew_drift(tmp_path, cards, proc)
    assert row.agent == "card"
    assert "UNKNOWN" in row.line()
    monkeypatch.setattr(harness.CodexHarness, "_remote_control", staticmethod(unavailable))
    row, = release.crew_drift(tmp_path, cards, proc)
    assert "Remote Control configuration UNKNOWN" in row.line()


def test_upgrade_copies_and_verifies_outside_the_install_lock(tmp_path, monkeypatch):
    # Copying and hashing a full release under install.lock made a concurrent
    # card launch, which takes the same lock to provision, refuse to start.
    standalone, durable = _packages(tmp_path)
    _release(standalone, "0.177.3-x", b"new")
    _select(standalone, "0.177.3-x")
    lock = durable / "install.lock"
    lock.touch()
    held = []
    real_copytree = release.shutil.copytree
    real_manifest = release._manifest

    def free():
        with open(lock, "a+b") as contender:
            try:
                fcntl.flock(contender, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError:
                return False
            fcntl.flock(contender, fcntl.LOCK_UN)
            return True

    def copytree(*args, **kwargs):
        held.append(not free())
        return real_copytree(*args, **kwargs)

    def manifest(path):
        held.append(not free())
        return real_manifest(path)

    monkeypatch.setattr(release.shutil, "copytree", copytree)
    monkeypatch.setattr(release, "_manifest", manifest)
    assert "0.161.0 -> 0.177.3" in release.upgrade_daemon(standalone, durable)
    # copytree recurses into subdirectories, so count is not fixed.
    assert len(held) >= 3 and not any(held)
    assert os.readlink(durable / "current") == "releases/0.177.3-x"
    assert not [p for p in durable.iterdir() if p.name.startswith(".")]


def test_upgrade_reuses_a_verified_existing_release_without_copying(tmp_path, monkeypatch):
    standalone, durable = _packages(tmp_path)
    _release(standalone, "0.177.3-x", b"new")
    _select(standalone, "0.177.3-x")
    _release(durable, "0.177.3-x", b"new")

    def no_copy(*args, **kwargs):
        raise AssertionError("an identical release must not be copied again")

    monkeypatch.setattr(release.shutil, "copytree", no_copy)
    assert "0.161.0 -> 0.177.3" in release.upgrade_daemon(standalone, durable)
    assert os.readlink(durable / "current") == "releases/0.177.3-x"


def test_upgrade_refuses_a_ram_backed_standalone_source(tmp_path, monkeypatch):
    from shantytown import codex_packages
    standalone, durable = _packages(tmp_path)
    _release(standalone, "0.177.3-x", b"new")
    _select(standalone, "0.177.3-x")
    monkeypatch.setattr(release.sys, "platform", "linux")
    monkeypatch.setattr(codex_packages, "filesystem", lambda path: "tmpfs")
    with pytest.raises(RuntimeError, match="RAM-backed"):
        release.upgrade_daemon(standalone, durable)
    assert os.readlink(durable / "current") == "releases/0.161.0-x"
    assert not (durable / "releases" / "0.177.3-x").exists()


def test_upgrade_refuses_a_standalone_release_owned_by_another_user(tmp_path, monkeypatch):
    standalone, durable = _packages(tmp_path)
    source = _release(standalone, "0.177.3-x", b"new")
    _select(standalone, source.name)
    other_uid = source.stat().st_uid + 1
    monkeypatch.setattr(release.os, "getuid", lambda: other_uid)

    with pytest.raises(RuntimeError, match="user-owned directory"):
        release.upgrade_daemon(standalone, durable)
    assert os.readlink(durable / "current") == "releases/0.161.0-x"
    assert not (durable / "releases" / source.name).exists()
