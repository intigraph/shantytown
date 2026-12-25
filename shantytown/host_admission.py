"""One host CPU and memory verdict for every path that starts work.

# arming: library -- called by spawn, drain, recruit, retry, crew start and tend.

hostmem and hostcpu each own their limit. This module owns only the combination,
so a start path cannot consult one brake and forget the other. Nothing is cached:
each admission reads the host again.
"""
from __future__ import annotations

from dataclasses import dataclass

from . import hostcpu, hostmem

#: The spawn override's key in a job's recorded preflight overrides.
OVERRIDE = "host"


@dataclass(frozen=True)
class Verdict:
    """`mem` / `cpu` are None when that brake is off."""
    mem: hostmem.Verdict | None = None
    cpu: hostcpu.Verdict | None = None

    @property
    def active(self) -> bool:
        return self.mem is not None or self.cpu is not None

    @property
    def refusal(self) -> str:
        return "; ".join(v.refusal for v in (self.cpu, self.mem) if v and v.refusal)

    @property
    def alarms(self) -> list[str]:
        return [v.alarm for v in (self.cpu, self.mem) if v and v.alarm]

    def lines(self) -> list[str]:
        out = [self.cpu.line()] if self.cpu else []
        if self.mem:
            r, lim = self.mem.reading, self.mem.limits
            if self.mem.alarm:
                out.append(f"memory lost ({r.error}): admitting UNGOVERNED by memory")
            else:
                out.append(f"memory {_mem_state(self.mem)} {r.available_gib:.1f}G available/floor "
                           f"{lim.floor_gib:.0f}G/{r.total_gib:.0f}G"
                           + (": new starts held, ephemeral spawns queue"
                              if self.mem.refusal else ""))
        return out

    def wire(self) -> dict:
        out = {"cpu": self.cpu.wire()} if self.cpu else {}
        if self.mem:
            r = self.mem.reading
            out["memory"] = dict(
                state=_mem_state(self.mem), floor_gib=self.mem.limits.floor_gib,
                available_gib=None if r.available_gib is None else round(r.available_gib, 1),
                total_gib=None if r.total_gib is None else round(r.total_gib, 1))
        return out


def _mem_state(v: hostmem.Verdict) -> str:
    return "lost" if v.alarm else "low" if v.refusal else "ok"


def read(cfg) -> Verdict:
    """A fresh reading against the configured limits."""
    mem = hostmem.env_override()
    if mem is None:
        mem = getattr(cfg, "hostmem", None)
    cpu = getattr(cfg, "hostcpu", None)
    return Verdict(hostmem.check(mem) if mem is not None and mem.active else None,
                   hostcpu.check(cpu) if cpu is not None and cpu.active else None)


def overridden(ticket) -> bool:
    """May this ticket launch through host pressure? With a recorded reason, or as
    an apply: it may be the fix for the pressure, so a direct one is exempt too."""
    if (ticket or {}).get("job") == "apply":
        return True
    return bool(((ticket or {}).get("preflight_overrides") or {}).get(OVERRIDE))


def settle_wait(cfg, jobs, now: float) -> float:
    """Seconds until the newest job launch is old enough to show in a reading."""
    limits = getattr(cfg, "hostcpu", None)
    if limits is None or not limits.active or not limits.settle_seconds:
        return 0.0
    newest = max((j.get("spawned_at") or 0 for j in jobs), default=0)
    return min(limits.settle_seconds, max(0.0, newest + limits.settle_seconds - now))
