"""Durable per-agent intent: finish this turn, then stop without another feed."""
from __future__ import annotations

from datetime import datetime, timezone
import hashlib
import json
from pathlib import Path
import subprocess
import sys
import time

from .stopped import FilesStops


def store(root):
    return FilesStops(Path(root) / "agent-holds")


def reason(root, agent):
    if root is None:
        return ""
    record = store(root).get(agent)
    if record is None:
        if (Path(root) / "agent-holds" / f"{agent}.json").exists():
            return "held (hold record unreadable; inspect before release)"
        return ""
    since = datetime.fromtimestamp(record.at, timezone.utc).isoformat(timespec="seconds")
    return f"held (by {record.by or 'operator'}, since {since})"


def hold(root, agent, actor, note="", *, drain_harness=None, drain_since=None):
    holds = store(root)
    from .roster_events import mutation
    with mutation(root):
        if holds.get(agent) is None:
            holds.record(agent, time.time(), by=actor, reason=note,
                         drain_harness=drain_harness, drain_since=drain_since)
        if holds.get(agent) is None:
            raise OSError("could not persist after-turn hold")


def clear(root, agent, *, expected=None):
    holds = store(root)
    from .roster_events import mutation
    with mutation(root):
        if expected is not None and holds.get(agent) != expected:
            return
        holds.forget(agent)
        if (holds.root / f"{agent}.json").exists():
            raise OSError("could not clear after-turn hold")


def finish_turn(root, agent):
    """Run the existing guarded stop outside the pane it is about to kill.

    The Stop hook must survive long enough to persist its event first. A
    detached child also survives the PTY hangup and completes stop bookkeeping.
    Keep the hold until explicit new; a failed stop must never resume feeding.
    """
    record = store(root).get(agent)
    if record is None:
        from . import dream_drain
        try:
            dream_drain.at_stop(root, agent)
        except Exception as error:
            print(f"dream drain: stop deferred ({type(error).__name__})", file=sys.stderr)
            return False
        record = store(root).get(agent)
    if record is None:
        return False
    reason = f"after-turn hold by {record.by or 'operator'}: {record.reason}"
    extra = []
    if record.by == "dream" and record.reason == "dream drain":
        from . import dream_drain
        if not dream_drain.authorized(root, agent, record):
            return False
        reason = record.reason
        extra = ["--repool-work"]
    log = Path(root) / "agent-holds" / f"{agent}.stop.log"
    try:
        with log.open("ab") as output:
            subprocess.Popen(
                [sys.executable, "-m", "shantytown.cli", "--root", str(root),
                 "agent", "stop", agent, *extra, "--reason", reason],
                stdin=subprocess.DEVNULL, stdout=output, stderr=subprocess.STDOUT,
                start_new_session=True,
            )
    except OSError:
        if extra:
            notify_failure(root, agent, record)
        raise
    return True


def notify_failure(root, agent, record, *, items=(), stopped=False):
    from types import SimpleNamespace
    from . import cli
    args = SimpleNamespace(root=Path(root))
    try:
        admin = next(c.name for c in cli._registry(args).all().exact()
                     if c.role == "administrator")
        status = "post-stop release failed" if stopped else "stop failed"
        items = sorted(items)
        identity = json.dumps([agent, record.at, stopped, items], separators=(",", ":"))
        key = hashlib.sha256(identity.encode()).hexdigest()
        detail = f" Check item releases: {', '.join(items)}." if items else ""
        cli._inbox(args).deliver_once(
            admin, f"Dream drain {status} for {agent}.{detail} "
            f"Inspect agent-holds/{agent}.stop.log before retrying.",
            f"dream-stop-failure:{key}")
    except Exception as error:
        print(f"dream drain: administrator notice failed ({error!r})", file=sys.stderr)
