"""aegis-zxor: the haul Stop hook reads its stdin payload ONCE.

On alpha (overdue_spec_changes on) the spec-boundary read drained the hook's
stdin, then stop_advice json-loaded an empty stream and wrote a NULL session
identity into context_budget on every such Stop, so soft self-cycles failed
"incomplete hook session identity" (wu, 2026-11-12).
"""
import io
import json
import os
from types import SimpleNamespace

import pytest

from shantytown import config, lapsed_blocks, spec_boundary, stop_event, stop_policy


class Stdin(io.StringIO):
    """A pipe-like stdin: not a tty, has a real fd for select/os.read."""

    def __init__(self, text):
        super().__init__(text)
        self._r, w = os.pipe()
        os.write(w, text.encode())
        os.close(w)

    def isatty(self):
        return False

    def fileno(self):
        return self._r

    def read(self, *args):
        return os.read(self._r, 1 << 20).decode()


@pytest.mark.parametrize("broken_digest", [False, True])
def test_spec_boundary_and_stop_advice_see_the_same_identity(tmp_path, monkeypatch, broken_digest):
    payload = {"session_id": "s-1", "transcript_path": "/t/s-1.jsonl",
               "hook_event_name": "Stop"}
    monkeypatch.setattr("sys.stdin", Stdin(json.dumps(payload)))
    monkeypatch.setenv("SHANTY_AGENT", "wu")
    monkeypatch.setattr(stop_event, "_stop_identity", lambda *a: "wu")
    monkeypatch.setattr(stop_event, "Tmux", lambda **k: None)
    monkeypatch.setattr(stop_event, "declared_socket", lambda root: None)
    monkeypatch.setattr(stop_event, "_ceiling_took_the_stop", lambda *a: (False,))
    seen = {}
    cfg = SimpleNamespace(overdue_enabled=True, overdue_spec_changes=True)
    if broken_digest:
        cfg.overdue_external_unlocks = True

        def unavailable(root, *, owner, stop):
            seen["digest"] = (owner, stop)
            raise OSError("unreadable reminder")

        monkeypatch.setattr(lapsed_blocks, "digest", unavailable)
    monkeypatch.setattr(config, "load_or_default", lambda root: (cfg, None))
    monkeypatch.setattr(spec_boundary, "at_boundary",
                        lambda root, me, reg, *, hook=None: seen.setdefault("boundary", hook) and None)

    def advice(root, card, payload=None):
        if payload is None:  # the pre-fix path: read the (possibly drained) stream
            try:
                payload = json.load(__import__("sys").stdin)
            except ValueError:
                payload = {}
        seen["advice"] = payload
        return True
    monkeypatch.setattr(stop_policy, "stop_advice", advice)
    monkeypatch.setattr(stop_event.FilesRegistry, "get", lambda self, name: SimpleNamespace(name=name, role="worker"))
    assert stop_event.main(["haul", "--root", str(tmp_path)]) == 0
    if broken_digest:
        assert seen["digest"] == ("wu", True)
    assert seen["boundary"] == payload
    assert seen["advice"] == payload, "the Stop advice got an empty, drained stream"


def test_read_hook_payload_is_empty_for_a_terminal_or_garbage(monkeypatch):
    monkeypatch.setattr("sys.stdin", SimpleNamespace(isatty=lambda: True))
    assert stop_policy.read_hook_payload() == {}
    monkeypatch.setattr("sys.stdin", Stdin("not json"))
    assert stop_policy.read_hook_payload() == {}
    monkeypatch.setattr("sys.stdin", Stdin("[1, 2]"))
    assert stop_policy.read_hook_payload() == {}
