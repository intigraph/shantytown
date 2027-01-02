"""The suite keeps out of /tmp/stj-*, and the cleanup of old ones spares live jobs."""
import getpass
import importlib.util
import os
import subprocess
import sys
import tempfile
import textwrap
import time
from pathlib import Path

import pytest

from shantytown import ephemeral as eph

REPO = Path(__file__).resolve().parent.parent


def load(name, path):
    spec = importlib.util.spec_from_file_location(name, path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


cleaner = load("clean_job_tmpdirs", REPO / "scripts" / "clean-job-tmpdirs.py")
conftest = load("conftest_under_test", REPO / "tests" / "conftest.py")

OLD = 48 * 3600


def nested_env(**over):
    """For a pytest started here. A plugin of the outer run is not on its path."""
    return dict(os.environ, PYTHONPATH=str(REPO), PYTEST_PLUGINS="", **over)


def test_the_suite_never_uses_the_real_names_and_leaves_no_root(tmp_path):
    """A real leaking test under this suite's conftest, in its own pytest process."""
    rec = dict(name="eph-task-mine", workspace=str(tmp_path / "ws"))
    (tmp_path / "conftest.py").write_text((REPO / "tests" / "conftest.py").read_text())
    (tmp_path / "test_inner.py").write_text(textwrap.dedent(f"""
        from pathlib import Path
        from shantytown import ephemeral as eph
        def test_leak():
            eph.make_job_runtime_dir({rec!r})
            path = eph.job_tmpdir({rec!r})
            (path / "main.db").write_text("scratch")
            assert not Path("/tmp", path.name).exists()
            Path({str(tmp_path / "used")!r}).write_text(str(path))
    """))
    out = subprocess.run([sys.executable, "-m", "pytest", "-q", "-p", "no:cacheprovider", str(tmp_path / "test_inner.py")],
                         cwd=tmp_path, env=nested_env(), capture_output=True, text=True)
    assert out.returncode == 0, out.stdout + out.stderr
    used = Path((tmp_path / "used").read_text())
    assert used.parent != Path("/tmp") and used.parent.parent == Path("/tmp")
    assert not used.parent.exists()


@pytest.mark.parametrize("guarded", [True, False])
def test_a_nested_pytest_deletes_earlier_runs_only_without_the_guard(tmp_path, guarded):
    """A suite run whose test starts a pytest, on a host with four earlier runs.

    Without the guard the nested one deletes the oldest, however long that takes."""
    runs = tmp_path / "host" / f"pytest-of-{getpass.getuser()}"
    for i in range(4):
        (runs / f"pytest-{i}").mkdir(parents=True)
        (runs / f"pytest-{i}" / "kept").write_text("an earlier run")
    runs.chmod(0o700)
    suite = tmp_path / "suite"
    (suite / "nested").mkdir(parents=True)
    if guarded:
        (suite / "conftest.py").write_text((REPO / "tests" / "conftest.py").read_text())
    (suite / "nested" / "pytest.ini").write_text("[pytest]\n")
    (suite / "nested" / "test_nested.py").write_text("def test_uses_a_temp_dir(tmp_path): pass\n")
    (suite / "test_outer.py").write_text(textwrap.dedent("""
        import subprocess, sys
        from pathlib import Path
        def test_starts_a_pytest():
            nested = Path(__file__).parent / "nested"
            subprocess.run([sys.executable, "-m", "pytest", "-q", "-p", "no:cacheprovider", "--noconftest",
                            "-c", str(nested / "pytest.ini"), str(nested)], cwd=nested, check=True)
    """))
    # A folder of its own, so that what disappears was deleted by the nested one.
    out = subprocess.run([sys.executable, "-m", "pytest", "-q", "-p", "no:cacheprovider",
                          f"--basetemp={tmp_path / 'own'}", str(suite / "test_outer.py")],
                         cwd=suite, env=nested_env(PYTEST_DEBUG_TEMPROOT=str(tmp_path / "host")),
                         capture_output=True, text=True)
    assert out.returncode == 0, out.stdout + out.stderr
    left = {i for i in range(4) if (runs / f"pytest-{i}" / "kept").exists()}
    assert left == ({0, 1, 2, 3} if guarded else {2, 3})


@pytest.fixture
def in_tmp_path(tmp_path, monkeypatch):
    """Send the root helpers' mkdtemp here, so these swaps touch nothing shared."""
    make = tempfile.mkdtemp
    monkeypatch.setattr(tempfile, "mkdtemp", lambda **kw: make(prefix=kw["prefix"], dir=tmp_path))


@pytest.mark.parametrize("filled", [True, False])
def test_a_root_replaced_before_it_is_opened_keeps_its_contents(tmp_path, in_tmp_path, monkeypatch, filled):
    """mkdir succeeds, then the name is swapped before open."""
    mkdir, swapped = os.mkdir, []

    def swap(path, mode=0o777, **kw):
        mkdir(path, mode, **kw)
        if not swapped:
            swapped.append(Path(path))
            Path(path).rename(tmp_path / "original")
            mkdir(path, 0o700)
            if filled:
                (Path(path) / "sentinel").write_text("theirs")
            else:
                Path(path).chmod(0o755)
    monkeypatch.setattr(os, "mkdir", swap)
    with pytest.raises(RuntimeError, match="left alone"):
        conftest._private_job_root()
    assert swapped[0].is_dir() and (tmp_path / "original").is_dir()
    if filled:
        assert (swapped[0] / "sentinel").read_text() == "theirs"


@pytest.mark.parametrize("when", ["before", "during"])
@pytest.mark.parametrize("kind", ["filled", "empty", "link"])
def test_a_root_replaced_later_keeps_the_replacement(tmp_path, in_tmp_path, monkeypatch, when, kind):
    root, fd = conftest._private_job_root()
    (root / "main.db").write_text("ours")
    aside, listdir = tmp_path / "aside", os.listdir

    def replace():
        root.rename(aside)
        if kind == "link":
            other = tmp_path / "other"
            other.mkdir()
            root.symlink_to(other)
        else:
            root.mkdir(mode=0o700)
        if kind != "empty":
            (root / "main.db").write_text("theirs")

    def during(target):
        if target == fd and not aside.exists():
            replace()
        return listdir(target)
    if when == "before":
        replace()
    else:
        monkeypatch.setattr(os, "listdir", during)
    conftest._remove_private_job_root(root, fd)
    assert root.is_dir()
    if kind != "empty":
        assert (root / "main.db").read_text() == "theirs"
    if when == "before":  # moved away before we looked: no longer ours to empty
        assert (aside / "main.db").read_text() == "ours"


def test_an_untouched_root_is_removed_with_its_contents(in_tmp_path):
    root, fd = conftest._private_job_root()
    (root / "stj-x" / "run").mkdir(parents=True)
    (root / "stj-x" / "run" / "bus").symlink_to("/run/user/0/bus")
    conftest._remove_private_job_root(root, fd)
    assert not root.exists()


@pytest.fixture
def host(tmp_path):
    """A stand-in /tmp, an st root with an empty ledger, and a /proc with no users."""
    tmp, root, proc = tmp_path / "t", tmp_path / "root", tmp_path / "proc"
    tmp.mkdir()
    eph.ledger_dir(root).mkdir(parents=True)
    (proc / "net").mkdir(parents=True)
    (proc / "net" / "unix").write_text("")
    process = proc / "1234"
    (process / "fd").mkdir(parents=True)
    (process / "cmdline").write_text("")
    (process / "environ").write_text("")

    def leftover(name, run=True, extra=None, age=OLD):
        path = tmp / name
        path.mkdir(mode=0o700)
        if run:
            (path / "run").mkdir(mode=0o700)
            for link in eph.JOB_RUNTIME_LINKS:
                (path / "run" / link).symlink_to("/run/user/0/" + link)
        if extra:
            (path / extra).write_text("work")
        for p in (path / "run", path):
            if p.exists():
                os.utime(p, (time.time() - age,) * 2)
        return path

    def sweep(**kw):
        return cleaner.sweep(tmp, [root], min_age=24 * 3600, proc=proc, **kw)

    leftover.sweep, leftover.root, leftover.process, leftover.tmp, leftover.proc = sweep, root, process, tmp, proc
    return leftover


def name(i):
    return f"stj-{i:016x}"


def test_only_idle_empty_leftovers_are_removed_and_only_with_apply(host):
    gone = [host(name(1)), host(name(2), run=False)]
    kept = [host(name(3), extra="main.db"), host(name(4), extra="run/x"), host(name(5), age=60),
            host("stj-not-a-job")]
    (host.tmp / name(6)).symlink_to(kept[0])
    kept.append(host.tmp / name(6))
    wide = host(name(7))
    wide.chmod(0o755)
    kept.append(wide)

    assert host.sweep()["would remove"] == 2
    assert all(p.exists() for p in gone)

    counts = host.sweep(apply=True)
    assert counts["removed"] == 2 and counts.total() == 7
    assert not any(p.exists() for p in gone)
    assert all(p.exists() for p in kept)


@pytest.mark.parametrize("state,kept", [(eph.LAUNCHING, True), (eph.LIVE, True), (eph.ENDING, True), (eph.DONE, False)])
def test_an_unfinished_job_keeps_its_directory(host, state, kept):
    rec = dict(name="eph-task-abc123", workspace="/w/ws", state=state)
    eph.write(host.root, rec)
    path = host(eph.job_tmpdir(rec).name)
    host.sweep(apply=True)
    assert path.exists() is kept


@pytest.mark.parametrize("where", ["cmdline", "environ", "cwd", "fd", "socket"])
def test_a_directory_a_process_uses_is_kept(host, where):
    path, idle = host(name(1)), host(name(2))
    if where in ("cmdline", "environ"):
        (host.process / where).write_text(f"x\0TMPDIR={path}\0")
    elif where == "socket":
        (host.proc / "net" / "unix").write_text(f"0: 2 0 0 1 1 9 {path}/x.sock\n")
    else:
        (host.process / ("fd/3" if where == "fd" else where)).symlink_to(path)
    host.sweep(apply=True)
    assert path.exists() and not idle.exists()


def test_a_replacement_during_the_sweep_is_kept(host, monkeypatch):
    path, listdir = host(name(1)), os.listdir

    def swapped(target):
        found = listdir(target)
        if found == ["run"] and not (host.tmp / "aside").exists():
            path.rename(host.tmp / "aside")
            path.mkdir(mode=0o700)
        return found
    monkeypatch.setattr(os, "listdir", swapped)
    assert "removed" not in host.sweep(apply=True)
    assert path.is_dir() and (host.tmp / "aside" / "run" / "bus").is_symlink()


def test_an_unreadable_ledger_removes_nothing(host):
    path = host(name(1))
    (eph.ledger_dir(host.root) / "eph-task-bad.json").write_text("{")
    with pytest.raises(cleaner_errors()):
        host.sweep(apply=True)
    with pytest.raises(OSError):
        cleaner.sweep(host.tmp, [host.root / "typo"], min_age=OLD, proc=host.proc, apply=True)
    assert path.exists()


def cleaner_errors():
    return (OSError, ValueError, eph.Refused)
