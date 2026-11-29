"""Finite, credential-free observations collected before job teardown."""
import re


MAX_LINES = 32
MAX_INPUT_CHARS = 16384
# Arbitrary terminal output cannot be made credential-free with a token regex.
# Only these constant diagnostic labels survive, never matching source text.
LABELS = (
    'out of memory', 'no space left on device', 'read-only file system',
    'permission denied', 'segmentation fault', 'traceback', 'sigkill',
    'sigterm', 'sighup', 'connection refused', 'timed out', 'unauthorized',
)


def safe_tail(screen):
    """Last lines represented by allowlisted labels; no free text survives."""
    if not isinstance(screen, str):
        return []
    text = screen[-MAX_INPUT_CHARS:]
    if len(screen) > MAX_INPUT_CHARS:
        text = text.partition('\n')[2]
    text = re.sub(r'\x1b\[[0-?]*[ -/]*[@-~]', '', text)
    return ['; '.join([label for label in LABELS if label in line.lower()][:3])
            or '[content omitted]' for line in text.splitlines()[-MAX_LINES:]]


def collect(panes, session, rec, now):
    started = rec.get('spawned_at')
    if type(started) not in (int, float) or not 0 <= started <= 2**53:
        started = None
    result = {'schema': 'shantytown.job-exit/v1', 'captured_at': now,
              'spawned_at': started, 'source': 'tmux pane observation',
              'exit_code': None, 'signal': None, 'exited_at': None,
              'exit_state': 'UNKNOWN', 'tail_state': 'UNKNOWN', 'last_lines': [],
              'tail_policy': 'last 32 lines: diagnostic labels only; other content omitted',
              'line_limit': MAX_LINES}
    try:
        native = panes.exit_observation(session)
        if native is not None:
            for field, maximum in (('exit_code', 255), ('signal', 128), ('exited_at', 2**53)):
                value = native.get(field)
                if type(value) is int and 0 <= value <= maximum:
                    result[field] = value
            if result['exit_code'] is not None or result['signal'] is not None:
                result['exit_state'] = 'OBSERVED'
    except Exception:  # diagnostics never prevent the original ending
        pass
    try:
        screen = panes.capture(session, history=MAX_LINES, timeout=2, check=True)
        result['last_lines'] = safe_tail(screen)
        result['tail_state'] = 'OBSERVED' if screen else 'UNKNOWN'
    except Exception:
        pass
    known = result['exit_state'] == 'OBSERVED'
    result['state'] = ('OBSERVED' if known and result['tail_state'] == 'OBSERVED'
                       else 'PARTIAL' if known or result['tail_state'] == 'OBSERVED'
                       else 'UNKNOWN')
    return result
