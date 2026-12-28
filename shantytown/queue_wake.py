"""Start the queue again when the host pressure that held it clears.

# arming: library and process -- the queue drain, a queued spawn and tend start it.

A job end kicks a drain, but nothing announces that CPU, memory or disk pressure
has cleared. A drain that found the host busy left, and the queue then waited for
the next job end or tend tick with slots free: eight jobs waited beside twelve
free slots on a host well under its limit.

One process per store waits, only while the host itself holds a ticket that would
otherwise launch. It decides nothing and launches nothing: once the reading clears
it kicks the ordinary drain, which reads the host again before every launch.
"""
from __future__ import annotations

import fcntl
import subprocess
import sys
import time

#: The CPU reading averages over 60 s, so reading it more often tells nothing new.
POLL_S = 10
#: A waiter hands over to a fresh drain after this long. An upgrade must not
#: leave old code waiting for days.
MAX_WAIT_S = 3600
NOTHING, HELD, CLEAR = "nothing", "held", "clear"


def state(root) -> str:
    """HELD: only the host keeps a ticket waiting. CLEAR: a ticket can launch now.
    NOTHING: no ticket could launch whatever the host does, so do not wait."""
    from . import config, disk, host_admission
    from . import ephemeral as eph
    cfg, err = config.load_or_default(root)
    pool = eph.pool_state(root)
    if err or pool["paused"] or pool["draining"]:
        return NOTHING
    policy = eph.pooled(cfg.ephemeral, pool)
    now = time.time()
    ready = [t for t in eph.drain_candidates(root) if (t.get("not_before") or 0) <= now]
    if not eph.route(ready, eph.live(root), **eph.queue_routing(root, policy)):
        return NOTHING
    held = disk.read(policy, root).refusal() or host_admission.read(cfg).refusal
    return HELD if held else CLEAR


def start(root) -> None:
    from . import ephemeral as eph, job_caller
    if why := job_caller.drain_refusal(root):
        print(f"  queue: {why}", file=sys.stderr)
        return
    env = eph._drain_environment(root)
    if env is None:
        return      # as for a drain: never guess the controller's environment
    subprocess.Popen([sys.executable, "-P", "-m", "shantytown.queue_wake", str(root)],
                     start_new_session=True, stdin=subprocess.DEVNULL, cwd=str(root),
                     stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, env=env)


def start_if_held(root) -> bool:
    """Leave a waiter behind if only the host holds the queue. Never raises: the
    caller has already queued or launched its work, and tend asks again."""
    try:
        if state(root) != HELD:
            return False
        start(root)
        return True
    except Exception as error:  # noqa: BLE001
        print(f"  queue: no waiter for host pressure ({type(error).__name__}); "
              "the next job end or tend pass drains", file=sys.stderr)
        return False


def wait(root, *, sleep=time.sleep, clock=time.monotonic) -> bool:
    """Wait out the pressure, then kick a drain. False when another waiter has it
    or there is nothing left to wait for."""
    from . import ephemeral as eph
    with eph._lock_file(root, ".queue-wake.lock") as fh:
        try:
            fcntl.flock(fh, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError:
            return False
        end = clock() + MAX_WAIT_S
        while (now := state(root)) == HELD and clock() < end:
            sleep(POLL_S)
    # Released first: the drain may meet new pressure and need a new waiter.
    return now != NOTHING and eph.kick_drain(root)


if __name__ == "__main__":
    wait(sys.argv[1])
