"""A launch that outlives the command that asked for it.

# arming: library and process -- `st agent spawn --ephemeral` and `--retry` use it.

A launch takes a minute or more, and callers put short time limits on commands.
When `st agent spawn` was the launcher, that limit killed it between the ledger
write and the first prompt: the job sat in "launching" with no instructions.

So the command only waits. It starts a keeper in its own session, detached from
the caller's process tree, and the keeper runs the launch and stores its output
and exit code under `ephemeral/launches/`. The command copies both to its caller.
Killing it stops the copying and nothing else.
"""
from __future__ import annotations

import fcntl
import os
import shutil
import signal
import subprocess
import sys
import tempfile
import time
from pathlib import Path

ENTRY = "import sys; from shantytown.cli import main; sys.exit(main(sys.argv[1:]))"
POLL_S = 0.1
#: A launch nobody waited for keeps its output this long, for whoever asks why.
KEEP_S = 24 * 3600
CANNOT_TELL = 2


class _Stopped(Exception):
    pass


def _running(directory: Path) -> bool:
    """The keeper holds this lock until it has stored the exit code."""
    with open(directory / "keeper", "rb") as fh:
        try:
            fcntl.flock(fh, fcntl.LOCK_SH | fcntl.LOCK_NB)
        except OSError:
            return True
    return False


def _prune(base: Path, now: float) -> None:
    for old in base.glob("launch-*"):
        try:
            if now - old.stat().st_mtime > KEEP_S and not _running(old):
                shutil.rmtree(old, ignore_errors=True)
        except OSError:
            continue


def run(root, argv: list[str]) -> int | None:
    """Launch apart from this process and wait. None: could not detach, so the
    caller launches here, as it did before."""
    from .ephemeral import ledger_dir
    base = ledger_dir(root) / "launches"
    try:
        base.mkdir(mode=0o700, parents=True, exist_ok=True)
        _prune(base, time.time())
        directory = Path(tempfile.mkdtemp(prefix="launch-", dir=base))
        for name in ("keeper", "out", "err"):
            (directory / name).touch(mode=0o600)
    except OSError as error:
        print(f"  note: launching inside this command ({error}); do not stop it early",
              file=sys.stderr)
        return None
    # Returns once the keeper has detached and holds its lock.
    started = subprocess.run([sys.executable, "-P", "-m", "shantytown.spawn_client",
                              str(directory), str(root), *argv], start_new_session=True,
                             stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    if started.returncode:
        shutil.rmtree(directory, ignore_errors=True)
        print("  note: the launch keeper did not start; launching inside this command",
              file=sys.stderr)
        return None
    return _follow(directory)


def _follow(directory: Path) -> int:
    def stopped(signum, _frame):
        raise _Stopped(signum)

    signals = (signal.SIGTERM, signal.SIGINT, signal.SIGHUP)
    before = {s: signal.signal(s, stopped) for s in signals}
    try:
        with open(directory / "out", "rb") as out, open(directory / "err", "rb") as err:
            def relay():
                for source, sink in ((err, sys.stderr), (out, sys.stdout)):
                    if data := source.read():
                        sink.buffer.write(data)
                        sink.buffer.flush()
            while _running(directory):
                relay()
                time.sleep(POLL_S)
            relay()
        try:
            code = int((directory / "code").read_text())
        except (OSError, ValueError):
            code = None
        if code is None or code < 0:
            print("  could not tell: the launch process was killed. If the job had not "
                  "started, st queues it again; `st agent spawn --list` shows it",
                  file=sys.stderr)
            return CANNOT_TELL
        shutil.rmtree(directory, ignore_errors=True)
        return code
    except _Stopped as stop:
        print("  this command stopped waiting; the launch goes on without it. Do not repeat "
              "it: `st agent spawn --list` shows the job or its ticket, and the output is in "
              f"{directory}", file=sys.stderr)
        return 128 + stop.args[0]
    finally:
        for s, handler in before.items():
            signal.signal(s, handler)


def keep(directory: Path, root: str, argv: list[str]) -> None:
    """Detach, run the launch, store its exit code, and report a dead launcher."""
    with open(directory / "keeper", "wb") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        # A new session leaves the process group, and the fork leaves the process
        # tree. Callers end a command by either one.
        if os.fork():
            os._exit(0)
        with open(directory / "out", "ab") as out, open(directory / "err", "ab") as err:
            code = subprocess.run([sys.executable, "-u", "-P", "-c", ENTRY, *argv],
                                  stdout=out, stderr=err).returncode
        (directory / "code").write_text(str(code))
    from . import ephemeral as eph
    if eph.abandoned_launches(root):
        # Nothing else notices a killed launcher before the next job end.
        eph.kick_drain(root)


if __name__ == "__main__":
    keep(Path(sys.argv[1]), sys.argv[2], sys.argv[3:])
