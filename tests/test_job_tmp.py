"""Alternate Codex temporary space is opt-in and bounded by live reservations."""
import json
import os
from pathlib import Path

import pytest

from shantytown import config, ephemeral as eph, job_tmp


def reserve(root, parent="", jobs=0, minimum=0, name="eph-task-aaaaaa"):
    policy = config._ephemeral(root / "config.toml", dict(
        scratch_parent=str(parent), scratch_jobs=jobs, scratch_min_free_gb=minimum))
    rec = dict(name=name, job="task", harness="codex", workspace=str(root / name), state=eph.LAUNCHING)
    with eph.lock(root):
        job_tmp.reserve(root, rec, policy)
    return rec


@pytest.mark.parametrize("parent,jobs", [(False, "all"), (True, 0), (True, "")])
def test_disabled(tmp_path, parent, jobs):
    rec = reserve(tmp_path, tmp_path if parent else "", jobs)
    assert eph.codex_job_tool_env(rec)["TMPDIR"] == str(eph.job_tmpdir(rec))
    assert "scratch_fallback" not in rec


@pytest.mark.parametrize("bad", ["link", "mode", "missing", "space", "owner", "collision"])
def test_fallback(tmp_path, bad, capsys, monkeypatch):
    parent = tmp_path / "disk"
    if bad == "link":
        parent.symlink_to(tmp_path)
    elif bad != "missing":
        parent.mkdir(mode=0o700)
    if bad == "mode":
        parent.chmod(0o755)
    if bad == "owner":
        real = job_tmp._private
        def foreign(info):
            values = list(info)
            values[4] = os.getuid() + 1
            real(os.stat_result(values))
        monkeypatch.setattr(job_tmp, "_private", foreign)
    if bad == "collision":
        name = "eph-task-aaaaaa"
        (parent / eph.job_tmpdir(dict(name=name, workspace=str(tmp_path / name))).name).symlink_to(tmp_path)
    rec = reserve(tmp_path, parent, "all", 10**12 if bad == "space" else 0)
    assert rec["scratch_fallback"] in capsys.readouterr().err
    assert eph.codex_job_tool_env(rec)["TMPDIR"] == str(eph.job_tmpdir(rec))
    assert "scratch_identity" not in rec


def test_two_slots_and_teardown(tmp_path, monkeypatch):
    parent = tmp_path / "disk"
    parent.mkdir(mode=0o700)
    def launch(letter):
        return reserve(tmp_path, parent, 2, name="eph-task-" + letter * 6)
    a, b = map(launch, "ab")
    with eph.lock(tmp_path):
        eph.write(tmp_path, dict(b, state=eph.ENDING))
    c = launch("c")
    for rec in (a, b):
        assert Path(rec["scratch_tmpdir"]).parent == parent
    assert c["scratch_tmpdir"] == str(eph.job_tmpdir(c))
    assert "limit" in c["scratch_fallback"]
    eph.make_job_tmpdir(a)
    Path(a["scratch_tmpdir"], "file").touch()
    monkeypatch.setattr(eph, "_try_remove_workspace", lambda *a, **kw: "kept")
    eph.teardown(tmp_path, a["name"], kill_session=lambda _: None)
    assert eph.read(tmp_path, a["name"])["scratch_teardown"] == "removed"
    assert not Path(a["scratch_tmpdir"]).exists() and not eph.job_tmpdir(a).exists()
    assert Path(b["scratch_tmpdir"]).exists()
    assert Path(launch("d")["scratch_tmpdir"]).parent == parent


def test_sandbox_roundtrip(tmp_path, monkeypatch):
    monkeypatch.setenv("XDG_CACHE_HOME", str(tmp_path))
    parent = tmp_path / "disk"
    parent.mkdir(mode=0o700)
    rec = reserve(tmp_path, parent, "all")
    Path(rec["workspace"]).mkdir()
    home = tmp_path / "home"
    sandbox = eph.write_codex_job_sandbox(rec, home, unattended=False, cache_home=tmp_path)
    with eph.lock(tmp_path):
        eph.write(tmp_path, rec)
    monkeypatch.setenv("XDG_CACHE_HOME", str(tmp_path / "changed"))
    args = eph.codex_daemon_sandbox_args(rec["name"], home, eph.read(tmp_path, rec["name"]))
    roots = json.loads(next(a.split("=", 1)[1] for a in args if a.startswith("sandbox_workspace_write.writable_roots=")))
    path = Path(rec["scratch_tmpdir"])
    assert str(path) in roots and str(parent) not in roots
    assert f'shell_environment_policy.set.TMPDIR="{path}"' in args
    assert eph.codex_job_tool_env(rec)["XDG_RUNTIME_DIR"] == str(eph.job_tmpdir(rec) / "run")
    with pytest.raises(eph.Refused):
        eph.codex_daemon_sandbox_args(rec["name"], home)
    with pytest.raises(eph.Refused):
        eph.codex_daemon_sandbox_args(rec["name"], home, dict(rec, scratch_tmpdir=str(parent)))
    original = path.rename(tmp_path / "original")
    path.mkdir(mode=0o700)
    with pytest.raises(eph.Refused):
        eph.codex_daemon_sandbox_args(rec["name"], home, eph.read(tmp_path, rec["name"]))
    path.rmdir()
    original.rename(path)
    sandbox.write_text(sandbox.read_text().replace(f"TMPDIR=\\\"{path}", f"TMPDIR=\\\"/other/{path.name}"))
    with pytest.raises(eph.Refused):
        eph.codex_daemon_sandbox_args(rec["name"], home, eph.read(tmp_path, rec["name"]))


@pytest.mark.parametrize("swap", ["link", "replacement", "mode"])
def test_uncertain_cleanup_keeps_files(tmp_path, swap):
    rec = reserve(tmp_path, tmp_path, "all")
    path = Path(rec["scratch_tmpdir"])
    if swap == "mode":
        path.chmod(0o755)
    else:
        original = path.rename(tmp_path / "original")
        if swap == "link":
            path.symlink_to(original)
        else:
            path.mkdir(mode=0o700)
    (path / "keep").touch()
    assert job_tmp.remove(rec).startswith("kept")
    assert (path / "keep").exists()


def test_failed_identity_rolls_back(tmp_path, monkeypatch):
    parent = tmp_path / "disk"
    parent.mkdir(mode=0o700)
    with monkeypatch.context() as patch:
        def fail(*args):
            raise OSError("stat failed")
        patch.setattr(job_tmp, "_identity", fail)
        rec = reserve(tmp_path, parent, 1)
    assert "stat failed" in rec["scratch_fallback"]
    assert not list(parent.iterdir())
    assert reserve(tmp_path, parent, 1, name="eph-task-bbbbbb")["scratch_identity"]


def test_readonly_cache(tmp_path):
    rec = reserve(tmp_path, tmp_path, "all")
    path = Path(rec["scratch_tmpdir"])
    cache = path / "cache"
    cache.mkdir()
    (cache / "module").touch()
    outside = tmp_path / "outside"
    outside.mkdir()
    (outside / "keep").touch()
    (cache / "link").symlink_to(outside)
    outside.chmod(0o555)
    cache.chmod(0o555)
    try:
        assert job_tmp.remove(rec) == "removed"
        assert not path.exists()
        assert outside.stat().st_mode & 0o777 == 0o555
        assert (outside / "keep").exists()
    finally:
        outside.chmod(0o700)
        if cache.exists():
            cache.chmod(0o700)


@pytest.mark.parametrize("event", ["disappears", "denied", "silent"])
def test_verify_removal(tmp_path, monkeypatch, event):
    rec = reserve(tmp_path, tmp_path, "all")
    path = Path(rec["scratch_tmpdir"])
    (path / "child").touch()
    unlink = os.unlink

    def remove_child(name, **kwargs):
        if event == "denied":
            raise PermissionError("busy cache")
        unlink(name, **kwargs)
        raise FileNotFoundError(name)

    with monkeypatch.context() as patch:
        if event == "silent":
            patch.setattr(os, "rmdir", lambda *args, **kwargs: None)
        else:
            patch.setattr(os, "unlink", remove_child)
        result = job_tmp.remove(rec)
    if event != "disappears":
        assert result.startswith("kept") and path.exists()
        assert ("busy cache" if event == "denied" else "still exists") in result
        result = job_tmp.remove(rec)
    assert result == "removed" and not path.exists()
    assert job_tmp.remove(rec) == "none"


@pytest.mark.parametrize("event", ["sync", "replace", "populate"])
def test_failed_persistence_only_reverses_own_empty_reservation(tmp_path, monkeypatch, event):
    parent = tmp_path / "disk"
    parent.mkdir(mode=0o700)
    write = eph.write
    observed = []

    def fail(root, rec):
        if not rec.get("scratch_identity"):
            return write(root, rec)
        path = Path(rec["scratch_tmpdir"])
        observed.append(path)
        if event == "sync":
            write(root, rec)
        elif event == "replace":
            path.rename(tmp_path / "moved")
            path.mkdir(mode=0o700)
        else:
            (path / "keep").touch()
        raise OSError("write failed")

    with monkeypatch.context() as patch:
        patch.setattr(eph, "write", fail)
        with pytest.raises(OSError, match="write failed"):
            reserve(tmp_path, parent, 1)
    path, = observed
    assert path.exists() == (event != "sync")
    if event == "populate":
        assert (path / "keep").exists()
    assert not any(rec.get("scratch_identity") for rec in eph.live(tmp_path))
    assert reserve(tmp_path, parent, 1, name="eph-task-bbbbbb")["scratch_identity"]
