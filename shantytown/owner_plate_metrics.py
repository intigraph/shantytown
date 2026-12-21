"""Host-local outcomes for logical owner reads across short-lived processes."""
from contextvars import ContextVar
from dataclasses import dataclass
import fcntl
from functools import wraps
import json
import math
import os
import time

from . import plate_outcomes

RESULTS = ("ok", "consistency", "other_error")
COUNTERS = (*RESULTS, "affected")
TIMES = ("started", "last_completed", "last_consistency", "last_other_error")


@dataclass
class _Observation:
    affected: bool = False
    terminal: bool = False


_current = ContextVar("owner_plate_observation", default=None)


def movement(*, terminal=False):
    observation = _current.get()
    if observation is not None:
        observation.affected = True
        observation.terminal = terminal


def observe(function):
    @wraps(function)
    def read(*args, **kwargs):
        observation = _Observation()
        token = _current.set(observation)
        result = "other_error"
        try:
            answer = function(*args, **kwargs)
            if answer.complete:
                result = "ok"
            elif observation.terminal:
                result = "consistency"
            return answer
        finally:
            _current.reset(token)
            try:
                _record(result, observation.affected)
            except Exception:
                # A local telemetry fault must never replace the caller's answer.
                pass
    return read


def _path():
    return plate_outcomes.path().with_suffix(".reads.json")


def _load(path):
    data = json.loads(path.read_text())
    if (any(type(data[k]) is not int or data[k] < 0 for k in COUNTERS)
            or any(type(data[k]) not in (int, float) or not math.isfinite(data[k])
                   or data[k] < 0 for k in TIMES)
            or not data["consistency"] <= data["affected"] <= sum(data[k] for k in RESULTS)
            or not 0 < data["started"] <= data["last_completed"]
            or any(bool(data[k]) != bool(data[t]) or data[t] > data["last_completed"]
                   for k, t in (("affected", "last_consistency"), ("other_error", "last_other_error")))):
        raise ValueError("invalid owner read counters")
    return data


def _record(result, affected):
    path = _path()
    path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    # Lock a stable inode across replacement. Readers only see complete snapshots.
    tmp = path.with_suffix(".tmp")
    with path.with_suffix(".lock").open("a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        now = time.time()
        try:
            data = _load(path)
        except FileNotFoundError:
            data = dict.fromkeys((*COUNTERS, *TIMES), 0)
            data["started"] = now
        # An interrupted replacement loses a completion. Keep the old totals
        # but restart the coverage window even if no scrape saw the gap.
        if tmp.exists():
            data["started"] = now
        data[result] += 1
        data["last_completed"] = now
        if affected:
            data["affected"] += 1
            data["last_consistency"] = now
        if result == "other_error":
            data["last_other_error"] = now
        fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC | os.O_NOFOLLOW, 0o600)
        with os.fdopen(fd, "w") as stream:
            json.dump(data, stream)
        os.replace(tmp, path)


def metrics(now):
    from .governor_metrics import _Out
    out = _Out()
    try:
        path = _path()
        with path.with_suffix(".lock").open("r") as lock:
            fcntl.flock(lock, fcntl.LOCK_SH)
            if path.with_suffix(".tmp").exists():
                raise ValueError("incomplete owner read write")
            data = _load(path)
            if now is None:
                now = time.time()
        if data["last_completed"] > now:
            raise ValueError("future owner read")
        for result in RESULTS:
            out.add("st_owner_plate_reads_total", data[result], kind="counter", result=result)
        out.add("st_owner_plate_consistency_affected_total", data["affected"], kind="counter")
        for key in TIMES:
            out.add(f"st_owner_plate_{key}_timestamp_seconds", data[key])
    except Exception:
        out = _Out()
        out.add("st_owner_plate_export_ok", 0)
    else:
        out.add("st_owner_plate_export_ok", 1)
    out.add("st_owner_plate_export_timestamp_seconds", time.time() if now is None else now)
    return out.render()
