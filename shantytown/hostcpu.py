"""hostcpu: CPU and disk IO brakes on admitting new work, beside hostmem's memory brake.

# arming: [hostcpu] / [hostio] pressure_pct -- read by host_admission on every start path.

WHY PRESSURE AND NOT LOAD. Load average counts tasks waiting on disk, and it means
nothing without the core count. `/proc/pressure/cpu` answers the question directly:
in what share of the last 60 and 300 seconds was some runnable task waiting for a
CPU? The motivating reading, on a 20-CPU host: 0% idle, load 97, `some avg300` 59%,
and seven more ephemeral jobs admitted in six minutes.

WHY DISK IO IS A SECOND LIMIT. A task waiting for the disk is not runnable, so CPU
pressure does not count it. The motivating reading, on a 20-CPU host: load 70, CPU
pressure 44% and under its limit, so jobs were admitted while tasks waited for the
disk 41 to 55% of the time. `[hostio]` reads `/proc/pressure/io` by the same rule,
with its own numbers. Either limit alone holds.

WHEN TO START HOLDING, over the two kernel-maintained windows:

    hold  when either window is at or above pressure_pct AND both are at or above
          clear_pct
    otherwise do not start a hold

CPU evaluates this rule afresh. Disk IO remembers a hold across drains until both
windows fall below clear_pct. Unknown disk state counts as held.

FAIL-SAFE DIRECTION: OPEN, LOUDLY, like hostmem. An unreadable signal admits and
alarms, because a probe bug must never stop the whole crew.

It never kills and never drains. It refuses to add load.
"""
from __future__ import annotations

import fcntl
import os
import stat
from dataclasses import dataclass
from pathlib import Path

PRESSURE = Path("/proc/pressure/cpu")
IO_PRESSURE = Path("/proc/pressure/io")
#: clear_pct when only pressure_pct is configured.
CLEAR_RATIO = 0.75
MAX_SETTLE_S = 120
_CLEAR = b"clear\n"


class HostCpuError(ValueError):
    """A [hostcpu] or [hostio] table that cannot be honoured. Raised only where one is
    PARSED."""


@dataclass(frozen=True)
class Resource:
    """What a pressure file measures, in the words an operator reads."""
    table: str
    label: str      # the status line's first word
    name: str       # inside a sentence
    awaited: str    # "tasks waited for ..."


CPU = Resource("hostcpu", "cpu", "CPU", "a CPU")
IO = Resource("hostio", "disk-io", "disk IO", "the disk")


@dataclass(frozen=True)
class Reading:
    avg60: float | None = None
    avg300: float | None = None
    error: str = ""

    @property
    def readable(self) -> bool:
        return not self.error and self.avg60 is not None and self.avg300 is not None


def read(path: Path | None = None) -> Reading:
    """Read the `some` line. Never raises: an unreadable host is a Reading too."""
    src = path or PRESSURE
    try:
        text = src.read_text()
    except OSError as e:
        return Reading(error=f"cannot read {src}: {e.strerror or type(e).__name__}")
    for line in text.splitlines():
        kind, *fields = line.split() or [""]
        if kind != "some":
            continue
        values = dict(f.split("=", 1) for f in fields if "=" in f)
        try:
            got = Reading(avg60=float(values["avg60"]), avg300=float(values["avg300"]))
        except (KeyError, ValueError):
            break
        if all(0 <= v <= 100 for v in (got.avg60, got.avg300)):
            return got
        break
    return Reading(error=f"{src} has no usable `some avg60/avg300` line")


@dataclass(frozen=True)
class Limits:
    #: Hold new work at this share of time (percent). None = OFF.
    pressure_pct: float | None = None
    #: Both windows must be at least this high to hold. None = CLEAR_RATIO of it.
    clear_pct: float | None = None
    #: Seconds a queue drain waits after a job launch before it reads again, so
    #: one low reading cannot admit a whole queue. 0 = no wait.
    settle_seconds: int = 0

    @property
    def active(self) -> bool:
        return self.pressure_pct is not None

    @property
    def clear_at(self) -> float | None:
        if self.pressure_pct is None:
            return None
        return self.clear_pct if self.clear_pct is not None else self.pressure_pct * CLEAR_RATIO


@dataclass(frozen=True)
class Verdict:
    reading: Reading
    limits: Limits
    refusal: str = ""
    alarm: str = ""
    resource: Resource = CPU

    @property
    def state(self) -> str:
        return "lost" if self.alarm else "high" if self.refusal else "ok"

    def line(self) -> str:
        """The status line: state word first, like every governor lane."""
        lim, res = self.limits, self.resource
        if self.alarm:
            return f"{res.label} lost ({self.reading.error}): admitting UNGOVERNED by {res.name}"
        return (f"{res.label} {self.state} pressure {self.reading.avg60:.0f}% 60s/"
                f"{self.reading.avg300:.0f}% 300s, holds at {lim.pressure_pct:.0f}%, "
                f"clears below {lim.clear_at:.0f}%"
                + (": new starts held, ephemeral spawns queue" if self.refusal else ""))

    def wire(self) -> dict:
        return dict(state=self.state, avg60=self.reading.avg60, avg300=self.reading.avg300,
                    pressure_pct=self.limits.pressure_pct, clear_pct=self.limits.clear_at)


def check(limits: Limits, reading: Reading | None = None, resource: Resource = CPU,
          *, io_state: Path | None = None) -> Verdict:
    """May new work start on this host now, as far as this one resource goes?"""
    if resource is IO and limits.active and io_state is not None:
        # Serialize the sample too, so a slow reader cannot overwrite a newer hold.
        try:
            fd = os.open(io_state, os.O_RDWR | os.O_CREAT | os.O_NOFOLLOW, 0o600)
            with os.fdopen(fd, "r+b", buffering=0) as state:
                # A pipe in place of the state file must not stall a drain.
                if not stat.S_ISREG(os.fstat(fd).st_mode):
                    raise OSError("expected a regular disk pressure state file")
                fcntl.flock(state, fcntl.LOCK_EX)
                try:
                    held = state.read(len(_CLEAR) + 1) != _CLEAR
                except OSError:
                    # A later drain could otherwise read stale clearance after a refusal.
                    state.truncate(0)
                    held = True
                if reading is None:
                    reading = read(IO_PRESSURE)
                verdict = _verdict(limits, reading, resource, held)
                if reading.readable and held != bool(verdict.refusal):
                    # An interrupted update leaves an empty or partial file, both held.
                    state.truncate(0)
                    state.seek(0)
                    state.write(b"held\n" if verdict.refusal else _CLEAR)
                return verdict
        except OSError:
            # An unavailable state file cannot vouch for a previous calm reading.
            pass
    got = read(IO_PRESSURE if resource is IO else PRESSURE) if reading is None else reading
    return _verdict(limits, got, resource, held=resource is IO)


def _verdict(limits: Limits, got: Reading, resource: Resource, held: bool) -> Verdict:
    if not limits.active:
        return Verdict(got, limits, resource=resource)
    if not got.readable:
        return Verdict(got, limits, resource=resource, alarm=(
            f"{resource.table} SIGNAL LOST: {got.error or 'no reading'}; admitting UNGOVERNED "
            f"by {resource.name} until this reads again"))
    high, clear = limits.pressure_pct, limits.clear_at
    peak = max(got.avg60, got.avg300)
    trigger = peak >= high and min(got.avg60, got.avg300) >= clear
    if trigger or (held and peak >= clear):
        release = (f"both fall below {clear:.0f}%" if resource is IO else
                   f"either falls below {clear:.0f}% or both fall below {high:.0f}%")
        return Verdict(got, limits, resource=resource, refusal=(
            f"host {resource.name} high: tasks waited for {resource.awaited} "
            f"{got.avg60:.0f}% of the last 60s and {got.avg300:.0f}% of the last 300s, limit {high:.0f}%; "
            f"clears when {release}"))
    return Verdict(got, limits, resource=resource)


def _percent(tbl: dict, key: str, table: str) -> float | None:
    if key not in tbl:
        return None
    value = tbl[key]
    if isinstance(value, bool) or not isinstance(value, (int, float)) or not 0 < value <= 100:
        raise HostCpuError(f"[{table}] {key} must be a percentage in (0, 100], got {value!r}")
    return float(value)


def parse(tbl: dict, table: str = CPU.table) -> Limits:
    """Validate `[hostcpu]` or `[hostio]`. config.py puts the file name on the complaint."""
    known = {"pressure_pct", "clear_pct", "settle_seconds"}
    if unknown := sorted(set(tbl) - known):
        raise HostCpuError(f"[{table}] unknown key(s): {', '.join(unknown)}. Known: "
                           f"{', '.join(sorted(known))}")
    settle = tbl.get("settle_seconds", 0)
    if type(settle) is not int or not 0 <= settle <= MAX_SETTLE_S:
        raise HostCpuError(f"[{table}] settle_seconds must be an integer in 0..{MAX_SETTLE_S}, "
                           f"got {settle!r}")
    limits = Limits(_percent(tbl, "pressure_pct", table), _percent(tbl, "clear_pct", table),
                    settle)
    if limits.pressure_pct is None and tbl:
        raise HostCpuError(f"[{table}] needs pressure_pct: declaring it is what enables the brake")
    if limits.clear_pct is not None and limits.clear_pct > limits.pressure_pct:
        raise HostCpuError(f"[{table}] clear_pct ({limits.clear_pct}) is above pressure_pct "
                           f"({limits.pressure_pct}); it must be the smaller number")
    return limits
