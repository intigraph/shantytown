"""Observe an unobserved Codex job start; never send anything (aegis-js1 cause 7).

About six job launches on 2026-11-29 failed with "Codex submission in <pane>
not observed; body was not resent". None carried "stranded input remains":
Codex had taken the body and st stopped watching before the turn became
visible. Retyping in that state could run a job twice (eph-review-e66f27), so
nothing here retypes a body that left the composer.

- "stranded input remains" is NOT handled: between any ownership check and a
  submit, Codex can consume the body, and a general send() would then type it
  again (eph-review-d96f17). That variant keeps today's UNVERIFIED.
- Empty composer: OBSERVE only, for up to `observe` seconds, for our own
  startup END MARKER rendered in the transcript (the composer is empty, so it
  is no longer typed input). That is evidence about THIS body. A busy Codex is
  NOT evidence: the startup turn can resume between the launcher's idle check
  and send(), so activity is not bound to our submission (eph-review-21c238).
  Without the marker, the original UNVERIFIED stands.
"""
from __future__ import annotations

import hashlib
import time

UNOBSERVED = "not observed; "
STRANDED = "stranded input remains; "


def recover_unobserved_start(panes, session: str, body: str, marker: str, error,
                             *, observe: float = 30.0, poll: float = 1.0,
                             sleep=time.sleep, clock=time.monotonic):
    """Return proof that this body started a turn, or re-raise `error`."""
    from .protocols import SubmissionObserved
    from .triage import INPUT_EMPTY, INPUT_PLACEHOLDER, input_state
    text = str(error)
    if UNOBSERVED not in text or "body was not resent" not in text or STRANDED in text:
        raise error
    # Observation only: this function never sends a key or a body.
    screen = panes.capture(session, history=200, attrs=True, timeout=2)
    deadline = clock() + observe
    while True:
        if input_state(screen) not in (INPUT_EMPTY, INPUT_PLACEHOLDER):
            raise error            # someone else's text: never act on it
        if marker in screen:
            return SubmissionObserved(session, hashlib.sha256(body.encode()).hexdigest())
        if clock() >= deadline:
            raise error
        sleep(poll)
        screen = panes.capture(session, history=200, attrs=True, timeout=2)
