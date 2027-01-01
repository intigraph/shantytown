"""Gather real readers behind one shared read flight, for tests only."""
from contextlib import contextmanager
import threading
import time

COHORT = 8


def join_flight(monkeypatch, *, stalled=False):
    """Return (admit, joined): readers call `admit()` first, the fetch waits on `joined`.

    The initial cache lookup gives up after one second behind its lock, and
    that reader then fetches without ever entering the flight. Eight readers
    released together contend for that lock, so one descheduled holder used to
    leave the cohort short. Admit the next lookup only once the previous
    reader reached the flight. A reader that bypasses it admits nobody, so the
    cohort still fails instead of passing with fewer participants.

    `stalled` holds the first cache lock past that limit, as a busy host can.
    """
    from shantytown import seeds_read_cache, seeds_read_flight

    flight = seeds_read_flight.flight
    admission = threading.Semaphore(1)
    joined = threading.Event()
    readers = set()
    lock = threading.Lock()

    def admit():
        assert admission.acquire(timeout=5), 'reader did not reach the flight'

    def register(*args, **kwargs):
        # coalesce records the start before requesting the lock. Count each
        # reader once even when an owner lookup makes a nested query.
        with lock:
            if threading.get_ident() not in readers:
                readers.add(threading.get_ident())
                admission.release()
            if len(readers) == COHORT:
                joined.set()
        return flight(*args, **kwargs)

    monkeypatch.setattr(seeds_read_flight, 'flight', register)
    if stalled:
        locked = seeds_read_cache._locked
        first = threading.Semaphore(1)

        @contextmanager
        def slow_first_holder(*args):
            with locked(*args):
                if first.acquire(blocking=False):
                    time.sleep(1.2)
                yield

        monkeypatch.setattr(seeds_read_cache, '_locked', slow_first_holder)
    return admit, joined
