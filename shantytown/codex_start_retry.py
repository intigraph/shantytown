"""One bounded retry of an unobserved Codex job start (aegis-js1 cause 7).

About six job launches on 2026-11-29 failed with "Codex submission in <pane>
not observed; body was not resent". The rule here stays the one this delivery
path exists for: never resend a delivery that might have landed, and never
submit text st did not type. The only resend happens when the pane PROVES the
body did not arrive.

- Our exact body is still in the composer: call send() once more. Its
  owned-input path submits only that body, without retyping it.
- The composer is empty, Codex is idle, and the startup end marker appears
  nowhere in 200 lines of history: the body never arrived, so type it once more.
- Anything else (marker visible, Codex busy, other text in the composer):
  the original UNVERIFIED stands.
"""
from __future__ import annotations

import time

RETRYABLE = "not observed; body was not resent"


def retry_unobserved_start(panes, session: str, body: str, marker: str, error,
                           *, settle: float = 2.0, sleep=time.sleep):
    """Return send()'s result for one proven-safe retry, or re-raise `error`."""
    from .tmux import _codex_owned_input, _codex_submission_busy
    from .triage import INPUT_EMPTY, INPUT_PLACEHOLDER, input_state
    if RETRYABLE not in str(error):
        raise error
    sleep(settle)
    screen = panes.capture(session, history=200, attrs=True, timeout=2)
    if _codex_owned_input(screen, body):
        return panes.send(session, body)
    if (input_state(screen) in (INPUT_EMPTY, INPUT_PLACEHOLDER)
            and not _codex_submission_busy(screen) and marker not in screen):
        return panes.send(session, body)
    raise error
