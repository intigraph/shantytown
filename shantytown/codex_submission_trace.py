"""Bounded private launch frames; retained custody evidence for flagged recovery."""
from datetime import datetime, timezone
import hashlib
import json
import os
from pathlib import Path
import re
import stat
import sys
import time
import uuid

from . import job_names

CAPTURE_BYTES = 16_384
STAGES = ('paste-end', 'enter-sent', 'verify')
RETRY_STAGES = ('retry-check', 'retry-enter-sent')


class Trace:
    def __init__(self, root, pane, text):
        self.path = (Path(root) / 'ephemeral' /
                     f'{pane.removeprefix("st-")}.submission-{uuid.uuid4().hex}.jsonl')
        self.pane = pane
        self.body_sha256 = hashlib.sha256(text.encode()).hexdigest()
        self.seen = set()
        self.identity = None

    def capture(self, stage, capture, *, key=None, outcome=None):
        """At most five frames, 16 KiB each. Return only retained evidence."""
        if stage not in STAGES + RETRY_STAGES or stage in self.seen:
            return
        self.seen.add(stage)
        row = dict(schema=1, stage=stage, pane=self.pane,
                   body_sha256=self.body_sha256,
                   at=datetime.now(timezone.utc).isoformat(), monotonic_ns=time.monotonic_ns())
        if key is not None:
            row['key'] = key
        if outcome is not None:
            row['outcome'] = outcome
        try:
            screen = capture(self.pane, attrs=True, timeout=0.5)
            encoded = screen.encode('utf-8')
            row['screen_bytes'] = len(encoded)
            row['truncated'] = len(encoded) > CAPTURE_BYTES
            row['screen'] = encoded[-CAPTURE_BYTES:].decode('utf-8', errors='ignore')
        except Exception as exc:  # observation must not become a delivery gate
            row['capture_error'] = type(exc).__name__
        row['capture_finished_monotonic_ns'] = time.monotonic_ns()
        try:
            self.path.parent.mkdir(parents=True, exist_ok=True)
            flags = os.O_WRONLY | os.O_NOFOLLOW | os.O_APPEND
            flags |= os.O_CREAT | os.O_EXCL if self.identity is None else 0
            fd = os.open(self.path, flags, 0o600)
            try:
                meta = os.fstat(fd)
                identity = (meta.st_dev, meta.st_ino)
                if (not stat.S_ISREG(meta.st_mode) or meta.st_uid != os.geteuid()
                        or meta.st_nlink != 1 or stat.S_IMODE(meta.st_mode) != 0o600
                        or self.identity is not None and identity != self.identity):
                    raise OSError('unsafe trace file')
                self.identity = identity
                with os.fdopen(fd, 'a', encoding='utf-8', closefd=False) as stream:
                    stream.write(json.dumps(row, ensure_ascii=True) + '\n')
            finally:
                os.close(fd)
        except Exception as exc:
            print(f'  warning: Codex submission trace {stage} not retained '
                  f'({type(exc).__name__})', file=sys.stderr)
            return None
        return row


def for_launch(root, pane, text):
    """Default on for ephemeral panes; no screen collection for other sends."""
    if root and re.fullmatch('st-' + job_names.ANY, pane):
        return Trace(root, pane, text)
    return None


def record_unverified(root, name, panes, pane, *, text=None, error=None):
    """Retain failure evidence before teardown/requeue: the full diagnostic in the job
    ledger, and a receipt without terminal text that outlives that ledger."""
    from . import ephemeral, launch_failures
    from .br import redact_cause
    from .triage import codex_composer, strip_attrs
    diagnostic = {'pane_tail': None, 'ms_since_spawn': None,
                  'prompt_chars': len(text) if text is not None else None,
                  'prompt_bytes': len(text.encode('utf-8')) if text is not None else None,
                  'readiness_marker_seen': None}
    try:
        screen = panes.capture(pane, attrs=True, timeout=0.5)
        diagnostic['readiness_marker_seen'] = codex_composer(screen) is not None
        # Redact before slicing so a credential cut at the tail boundary
        # cannot evade the shared credential matcher.
        clean = redact_cause(strip_attrs(screen)).encode('utf-8')
        diagnostic['pane_tail'] = clean[-4096:].decode('utf-8', errors='ignore')
    except Exception as exc:
        diagnostic['capture_error'] = type(exc).__name__
    try:
        with ephemeral.lock(root):
            rec = ephemeral.read(root, name)
            if rec is None:
                raise ValueError('missing job ledger')
            spawned = rec.get('spawned_at')
            if isinstance(spawned, (int, float)):
                diagnostic['ms_since_spawn'] = max(0, round((time.time() - spawned) * 1000))
            try:
                launch_failures.record(root, rec, diagnostic, error=error, now=time.time())
            except Exception as exc:
                print(f'  warning: launch failure receipt not retained '
                      f'({type(exc).__name__})', file=sys.stderr)
            rec['submission_unverified'] = diagnostic
            ephemeral.write(root, rec)
    except Exception as exc:
        print(f'  warning: Codex failure diagnostics not retained '
              f'({type(exc).__name__})', file=sys.stderr)
