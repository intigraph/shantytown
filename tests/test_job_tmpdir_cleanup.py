"""Leftover /tmp/stj-* directories: tests leave none, and the cleanup spares live jobs."""
import importlib.util
import os
import shutil
import subprocess
import sys
import textwrap
import time
from pathlib import Path

import pytest

from shantytown import ephemeral as eph

REPO = Path(__file__).resolve().parent.parent
spec = importlib.util.spec_from_file_location("clean_job_tmpdirs", REPO / "scripts" / "clean-job-tmpdirs.py")
cleaner = importlib.util.module_from_spec(spec)
spec.loader.exec_module(cleaner)

OLD = 48 * 3600


def run_suite(tmp_path, body):
    """Run test source under this suite's conftest, in its own pytest process."""
    (tmp_path / "conftest.py").write_text((REPO / "tests" / "conftest.py").read_text())
    (tmp_path / "test_inner.py").write_text(
        "import os, shutil\nimport pytest\nfrom shantytown import ephemeral as eph\n" + textwrap.dedent(body))
    out = subprocess.run([sys.executable, "-m", "pytest", "-q", "-p", "no:cacheprovider", str(tmp_path / "test_inner.py")],
                         cwd=tmp_path, env=dict(os.environ, PYTHONPATH=str(REPO)), capture_output=True, text=True)
    assert out.returncode == 0, out.stdout + out.stderr


@pytest.fixture
def job(tmp_path):
    rec = dict(name="eph-task-mine", workspace=str(tmp_path / "ws"))
    yield rec, eph.job_tmpdir(rec)
    path = eph.job_tmpdir(rec)  # named after this test's own unique tmp_path
    for left in (path, aside(path)):
        if left.is_symlink():
            left.unlink()
        elif left.exists():
            shutil.rmtree(left)


def aside(path):
    """Same filesystem, so a rename works wherever tmp_path is."""
    return path.with_name(path.name + "-aside")


def test_a_test_that_never_tears_down_leaves_no_job_tmpdir(tmp_path, job):
    rec, path = job
    run_suite(tmp_path, f"""
        def test_leak():
            eph.make_job_runtime_dir({rec!r})
            (eph.job_tmpdir({rec!r}) / "main.db").write_text("scratch")
    """)
    assert not path.exists()


def test_a_relaunch_after_teardown_is_removed_too(tmp_path, job):
    rec, path = job
    run_suite(tmp_path, f"""
        def test_twice():
            eph.make_job_tmpdir({rec!r})
            assert eph.remove_job_tmpdir({rec!r}) == "removed"
            eph.make_job_tmpdir({rec!r})
    """)
    assert not path.exists()


def test_a_directory_that_was_already_there_is_kept(tmp_path, job):
    rec, path = job
    path.mkdir(mode=0o700)
    (path / "live.db").write_text("live")
    run_suite(tmp_path, f"def test_reuse():\n    eph.make_job_tmpdir({rec!r})\n")
    assert (path / "live.db").read_text() == "live"


def test_a_failed_call_claims_nothing(tmp_path, job):
    """Another process wins the race, and the call then refuses its directory."""
    rec, path = job
    run_suite(tmp_path, f"""
        def test_lost_race(monkeypatch):
            path, mkdir = eph.job_tmpdir({rec!r}), os.mkdir
            def lose(target, *args, **kw):
                if str(target) in (str(path), path.name) and not path.exists():
                    mkdir(path, 0o755)
                    path.chmod(0o755)
                    (path / "theirs.db").write_text("theirs")
                return mkdir(target, *args, **kw)
            monkeypatch.setattr(os, "mkdir", lose)
            with pytest.raises(eph.Refused):
                eph.make_job_tmpdir({rec!r})
    """)
    assert (path / "theirs.db").read_text() == "theirs"


@pytest.mark.parametrize("swap", [
    "shutil.rmtree(path); path.mkdir(mode=0o700); (path / 'new.db').write_text('new')",
    "path.rename(aside); path.mkdir(mode=0o700); (path / 'new.db').write_text('new')",
    "path.rename(aside); path.symlink_to(aside)",
])
def test_a_replacement_is_kept(tmp_path, job, swap):
    rec, path = job
    run_suite(tmp_path, f"""
        from pathlib import Path
        def test_swap():
            eph.make_job_tmpdir({rec!r})
            path, aside = eph.job_tmpdir({rec!r}), Path({str(aside(path))!r})
            (path / "old.db").write_text("old")
            {swap}
    """)
    if path.is_symlink():
        assert (aside(path) / "old.db").read_text() == "old"
    else:
        assert (path / "new.db").read_text() == "new"


def test_a_replacement_during_the_removal_keeps_its_files(tmp_path, job):
    rec, path = job
    run_suite(tmp_path, f"""
        import conftest
        def test_swap_after_the_check(monkeypatch):
            path, listdir = eph.job_tmpdir({rec!r}), os.listdir
            path.mkdir(mode=0o700)
            (path / "old.db").write_text("old")
            fd = os.open(path, os.O_RDONLY | os.O_DIRECTORY)
            def swapped(target):
                if target == fd:
                    path.rename(path.with_name(path.name + "-aside"))
                    path.mkdir(mode=0o700)
                    (path / "old.db").write_text("new")
                return listdir(target)
            monkeypatch.setattr(os, "listdir", swapped)
            conftest._remove_job_tmpdir(path, fd)
            os.close(fd)
    """)
    assert (path / "old.db").read_text() == "new"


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
