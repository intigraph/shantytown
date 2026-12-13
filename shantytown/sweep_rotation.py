"""Resume best-effort tend work where the previous pass ran out of time.

Respawn precedes this schedule. A skipped sweep is unobserved, never a
successful sweep or a failed condition read. No in-flight work is interrupted.
"""
from __future__ import annotations

import json
import sys
import time
from contextlib import contextmanager
from pathlib import Path

from .files import write_json_atomic


# Best-effort sweeps the rotation never skips. They still obey the time budget.
# overdue-sweep is the shared notifier (crs7). new-seeds is the recruitment notice
# (aegis-852g): placed 25th it missed 31 of 58 rotations in 24h (and 12 of 22 in
# six hours) while costing a median 7s, max 13s, so the triage recipient waited
# 74 min between announcements.
RESERVED = frozenset({"overdue-sweep", "new-seeds"})


class SweepRotation:
    def __init__(self, root: Path, *, dry_run=False, log=lambda message: None):
        self.path = Path(root) / "notify" / "tend-sweep-rotation.json"
        self.dry_run = dry_run
        self.log = log
        self.cursor = None
        self.next_cursor = None
        self.waiting = False
        self.rotated = []
        self.started = []
        try:
            value = json.loads(self.path.read_text())
            cursor = value["next"]
            if value.get("version") != 1 or not (
                    cursor is None or isinstance(cursor, str)
                    and 0 < len(cursor) <= 128):
                raise ValueError("invalid rotation cursor")
            self.cursor = cursor
            self.waiting = cursor is not None
        except FileNotFoundError:
            pass
        except (OSError, ValueError, KeyError, TypeError):
            self.log("sweep rotation state UNKNOWN; starting at the first sweep")

    @staticmethod
    def _cursor(label):
        # Child cycle work cannot be reached unless its parent reads requests.
        return "cycle-requests" if label.startswith("cycle:") else label

    def admission(self, label: str, *, within_budget: bool, must_run=False):
        """None admits work; rotation/budget means UNKNOWN with no invocation."""
        if must_run:
            # Consume a cursor saved before this sweep became mandatory, while
            # preserving every other best-effort cursor across the census.
            if label == self.cursor:
                self.waiting = False
            self.started.append(label)
            return None
        if self.waiting:
            if label == self.cursor:
                self.waiting = False
            elif label not in RESERVED:
                self.rotated.append(label)
                return "rotation"
            # RESERVED sweeps run first after supervision (crs7, aegis-852g). Keep
            # a different saved cursor intact for all other best-effort work.
        if not within_budget:
            if self.next_cursor is None:
                self.next_cursor = self._cursor(label)
            return "budget"
        self.started.append(label)
        return None

    def finish(self):
        # A completed suffix wraps to the beginning NEXT pass. If an optional
        # cursor vanished, discard it rather than keeping the whole pass blind.
        if self.waiting:
            self.log("sweep rotation cursor absent this pass; resetting next pass")
        self.log("sweep rotation executed=" + ",".join(self.started)
                 + "; rotation-skipped=UNKNOWN:" + ",".join(self.rotated))
        if self.dry_run:
            return
        try:
            self.path.parent.mkdir(parents=True, exist_ok=True)
            write_json_atomic(self.path, {"version": 1, "next": self.next_cursor})
        except OSError as error:
            # A scheduling ledger failure cannot stop supervision or pretend
            # the next pass will use a cursor that was not durably stored.
            self.log(f"sweep rotation persistence UNKNOWN ({type(error).__name__})")


def _memory():
    """Cgroup v2 accounts for child processes and filesystem cache too."""
    try:
        group = next(line[3:] for line in Path('/proc/self/cgroup').read_text().splitlines()
                     if line.startswith('0::/'))
        if '..' in Path(group).parts:
            return 'UNKNOWN'
        base = Path('/sys/fs/cgroup') / group.lstrip('/')
        return str(int((base / 'memory.current').read_text()))
    except (StopIteration, OSError, ValueError):
        return 'UNKNOWN'


@contextmanager
def measure(label, *, enabled=True):
    """Log boundary samples, not a per-sweep peak or a process RSS estimate."""
    if not enabled:
        yield
        return
    before = _memory()
    start = time.monotonic()
    try:
        yield
    finally:
        elapsed = time.monotonic() - start
        print(f'  tend sweep={label} wall_s={elapsed:.3f} '
              f'cgroup_bytes_before={before} cgroup_bytes_after={_memory()}', file=sys.stderr)
