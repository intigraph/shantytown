"""hostcpu: a CPU brake on admitting new work, beside hostmem's memory brake.

# arming: [hostcpu] pressure_pct -- read by host_admission on every start path.

WHY PRESSURE AND NOT LOAD. Load average counts tasks waiting on disk, and it means
nothing without the core count. `/proc/pressure/cpu` answers the question directly:
in what share of the last 60 and 300 seconds was some runnable task waiting for a
CPU? The motivating reading, on a 20-CPU host: 0% idle, load 97, `some avg300` 59%,
and seven more ephemeral jobs admitted in six minutes.

THE RULE, over the two kernel-maintained windows:

    hold  when either window is at or above pressure_pct AND both are at or above
          clear_pct
    admit otherwise

One short burst lifts avg60 while avg300 stays low, so it does not hold. After a
long hold avg300 decays slowly, but avg60 falling below clear_pct releases it. No
state is kept: every reader computes the same answer from the same file.

FAIL-SAFE DIRECTION: OPEN, LOUDLY, like hostmem. An unreadable signal admits and
alarms, because a probe bug must never stop the whole crew.

It never kills and never drains. It refuses to add load.
"""
from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path

PRESSURE = Path("/proc/pressure/cpu")
#: clear_pct when only pressure_pct is configured.
CLEAR_RATIO = 0.75
MAX_SETTLE_S = 120


class HostCpuError(ValueError):
    """A [hostcpu] table that cannot be honoured. Raised only where one is PARSED."""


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

    @property
    def state(self) -> str:
        return "lost" if self.alarm else "high" if self.refusal else "ok"

    def line(self) -> str:
        """The status line: state word first, like every governor lane."""
        lim = self.limits
        if self.alarm:
            return f"cpu lost ({self.reading.error}): admitting UNGOVERNED by CPU"
        return (f"cpu {self.state} pressure {self.reading.avg60:.0f}% 60s/"
                f"{self.reading.avg300:.0f}% 300s, holds at {lim.pressure_pct:.0f}%, "
                f"clears below {lim.clear_at:.0f}%"
                + (": new starts held, ephemeral spawns queue" if self.refusal else ""))

    def wire(self) -> dict:
        return dict(state=self.state, avg60=self.reading.avg60, avg300=self.reading.avg300,
                    pressure_pct=self.limits.pressure_pct, clear_pct=self.limits.clear_at)


def check(limits: Limits, reading: Reading | None = None) -> Verdict:
    """May new work start on this host now?"""
    got = read() if reading is None else reading
    if not limits.active:
        return Verdict(got, limits)
    if not got.readable:
        return Verdict(got, limits, alarm=(
            f"hostcpu SIGNAL LOST: {got.error or 'no reading'}; admitting UNGOVERNED "
            "by CPU until this reads again"))
    high, clear = limits.pressure_pct, limits.clear_at
    if max(got.avg60, got.avg300) >= high and min(got.avg60, got.avg300) >= clear:
        return Verdict(got, limits, refusal=(
            f"host CPU high: tasks waited for a CPU {got.avg60:.0f}% of the last 60s and "
            f"{got.avg300:.0f}% of the last 300s, limit {high:.0f}%; clears when either "
            f"falls below {clear:.0f}% or both fall below {high:.0f}%"))
    return Verdict(got, limits)


def _percent(tbl: dict, key: str) -> float | None:
    if key not in tbl:
        return None
    value = tbl[key]
    if isinstance(value, bool) or not isinstance(value, (int, float)) or not 0 < value <= 100:
        raise HostCpuError(f"[hostcpu] {key} must be a percentage in (0, 100], got {value!r}")
    return float(value)


def parse(tbl: dict) -> Limits:
    """Validate `[hostcpu]`. config.py puts the file name on the complaint."""
    known = {"pressure_pct", "clear_pct", "settle_seconds"}
    if unknown := sorted(set(tbl) - known):
        raise HostCpuError(f"[hostcpu] unknown key(s): {', '.join(unknown)}. Known: "
                           f"{', '.join(sorted(known))}")
    settle = tbl.get("settle_seconds", 0)
    if type(settle) is not int or not 0 <= settle <= MAX_SETTLE_S:
        raise HostCpuError(f"[hostcpu] settle_seconds must be an integer in 0..{MAX_SETTLE_S}, "
                           f"got {settle!r}")
    limits = Limits(_percent(tbl, "pressure_pct"), _percent(tbl, "clear_pct"), settle)
    if limits.pressure_pct is None and tbl:
        raise HostCpuError("[hostcpu] needs pressure_pct: declaring it is what enables the brake")
    if limits.clear_pct is not None and limits.clear_pct > limits.pressure_pct:
        raise HostCpuError(f"[hostcpu] clear_pct ({limits.clear_pct}) is above pressure_pct "
                           f"({limits.pressure_pct}); it must be the smaller number")
    return limits
