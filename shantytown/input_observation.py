"""Read-only, text-free evidence for a single composer observation.

The state remains triage's conservative verdict. A diagnostic reason is not
permission to submit, clear, retry a send, or treat an unknown box as empty.
"""
from __future__ import annotations

from functools import lru_cache
import hashlib
from pathlib import Path
import re
import subprocess
import time

from . import __version__, triage


@lru_cache(maxsize=1)
def classifier_digest():
    """Identify the classifier bytes without publishing local source paths."""
    try:
        return hashlib.sha256(Path(triage.__file__).read_bytes()).hexdigest()
    except OSError:
        return "unknown"


def unknown_reason(screen: str) -> str:
    """Explain INPUT_UNKNOWN using the same capture and prompt veto as triage."""
    if "\x1b" not in screen or triage._input_lines(screen) is not None:
        return "stripped-attributes"

    # Both model and footerless frames can veto a single plain chevron.
    # Styling on unrelated output cannot supply the missing prompt evidence.
    lines = screen.splitlines()
    while lines and not triage.strip_attrs(lines[-1]).strip():
        lines.pop()
    if len(lines) > triage._CODEX_COMPOSER_ROWS + triage._TAIL_LINES:
        return "ambiguous-codex-prompts"
    plain = [triage.strip_attrs(line).lstrip() for line in lines]
    prompts = []
    for i, row in enumerate(plain):
        if not row.startswith(triage._PROMPT_GLYPHS):
            continue
        # Match conflicting_codex_prompts only before the first prompt.
        if not prompts and re.match(r">_\s+OpenAI Codex\b", row):
            continue
        prompts.append(i)
    if len(prompts) == 1:
        index = prompts[0]
        if plain[index].startswith("›") and "\x1b" not in lines[index]:
            tail = plain[max(index + 1, len(lines) - triage._TAIL_LINES):]
            if any(re.match(r"(?:GPT-|gpt-|codex\b)", row) for row in tail):
                return "stripped-attributes"
            bottom = len(plain) - 1
            while bottom > index and triage._CODEX_WARNING_ROW.fullmatch(plain[bottom]):
                bottom -= 1
            if (index > 0 and 0 < bottom - index <= triage._CODEX_COMPOSER_ROWS
                    and triage._CODEX_RULE.fullmatch(plain[index - 1])
                    and triage._CODEX_RULE.fullmatch(plain[bottom])):
                return "stripped-attributes"
    return "ambiguous-codex-prompts"


def classify(screen, *, started_at, observed_at, elapsed_seconds):
    """Explain the existing classifier, retaining no screen or composer text."""
    state = triage.input_state(screen)
    reason = unknown_reason(screen) if state == triage.INPUT_UNKNOWN else {
        triage.INPUT_EMPTY: "empty-composer",
        triage.INPUT_PLACEHOLDER: "ghost-composer",
        triage.INPUT_QUEUED: "typed-composer",
        triage.INPUT_ABSENT: "no-composer-frame",
    }[state]
    return dict(schema=1, state=state, reason=reason,
                busy=triage.mid_flight(screen), started_at=started_at,
                observed_at=observed_at, elapsed_seconds=max(0, elapsed_seconds),
                shantytown_version=__version__, classifier_sha256=classifier_digest())


def capture(panes, pane, *, wall_clock=time.time, monotonic=time.monotonic):
    """Capture once with attributes and a deadline; failures stay UNKNOWN."""
    started, tick = wall_clock(), monotonic()
    try:
        screen = panes.capture(pane, attrs=True, timeout=5, check=True)
        if not isinstance(screen, str):
            reason = "invalid-capture"
        elif len(screen) > 131072:
            reason = "capture-limit"
        else:
            return classify(screen, started_at=started, observed_at=wall_clock(),
                            elapsed_seconds=monotonic() - tick)
    except subprocess.TimeoutExpired:
        reason = "capture-timeout"
    except (OSError, subprocess.SubprocessError):
        reason = "capture-failed"
    return dict(schema=1, state=triage.INPUT_UNKNOWN, reason=reason, busy=None,
                started_at=started, observed_at=wall_clock(),
                elapsed_seconds=max(0, monotonic() - tick),
                shantytown_version=__version__, classifier_sha256=classifier_digest())
