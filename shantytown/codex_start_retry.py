"""Recover an unobserved Codex job start without ever retyping it (aegis-js1 cause 7).

About six job launches on 2026-11-29 failed with "Codex submission in <pane>
not observed; body was not resent". None carried "stranded input remains":
Codex had taken the body and st stopped watching before the turn became
visible. Retyping in that state could run a job twice (eph-review-e66f27), so
nothing here retypes a body that left the composer.

- "stranded input remains": our exact body is still in the composer, which
  proves it never ran. One more send() submits it; its owned-input path never
  retypes.
- Empty composer: OBSERVE only, for up to `observe` seconds. The launch waited
  for an idle Codex before typing, so a busy Codex or our end marker in the
  transcript means the turn started. Without that evidence, the original
  UNVERIFIED stands.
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
    from .tmux import _codex_owned_input, _codex_submission_busy
    from .triage import INPUT_EMPTY, INPUT_PLACEHOLDER, input_state
    text = str(error)
    if UNOBSERVED not in text or "body was not resent" not in text:
        raise error
    screen = panes.capture(session, history=200, attrs=True, timeout=2)
    if STRANDED in text and _codex_owned_input(screen, body):
        return panes.send(session, body)
    deadline = clock() + observe
    while True:
        if input_state(screen) not in (INPUT_EMPTY, INPUT_PLACEHOLDER):
            raise error            # someone else's text: never act on it
        if _codex_submission_busy(screen) or marker in screen:
            return SubmissionObserved(session, hashlib.sha256(body.encode()).hexdigest())
        if clock() >= deadline:
            raise error
        sleep(poll)
        screen = panes.capture(session, history=200, attrs=True, timeout=2)
