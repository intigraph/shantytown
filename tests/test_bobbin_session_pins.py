"""Exercise the harness launch environment and actual SessionStart command."""
import json
import os
from pathlib import Path
import shlex
import subprocess

import pytest

from shantytown import codex, harness, runtime
from shantytown.protocols import Agent


@pytest.mark.parametrize("name", ["claude", "codex"])
def test_launch_and_session_start(tmp_path, monkeypatch, name):
    monkeypatch.setenv("QUIPU_SERVER", "http://stale.test")
    monkeypatch.delenv("BOBBIN_MEMORY_RECALL", raising=False)
    monkeypatch.setenv("BOBBIN_QUIPU_REMOTE", "http://unrelated.test")
    (tmp_path / "shantytown.toml").write_text('[env]\nQUIPU_SERVER="http://graph.test"\n')
    card = Agent(name="reader", role="worker", workspace=str(tmp_path))
    settings = runtime.claude_settings_for_role(card.role, root=tmp_path)
    if name == "claude":
        assert settings["env"]["BOBBIN_QUIPU_REMOTE"] == "http://graph.test"
    else:
        settings = codex.settings_for_role(card.role, root=tmp_path)
    launch = harness.get(name).launch(card, str(tmp_path / "settings"), root=tmp_path)
    assert "BOBBIN_QUIPU_REMOTE=http://graph.test " in launch
    groups = settings["hooks"]["SessionStart"]
    hook, = [h for g in groups for h in g["hooks"] if "bobbin_session_pins" in h["command"]]
    binary = tmp_path / "bobbin"
    binary.write_text('''#!/usr/bin/env python3
import json, os, sys
assert sys.argv[1:] == ["hook", "session-context", "--budget", "15"]
assert os.environ["BOBBIN_QUIPU_REMOTE"] == "http://graph.test"
event = json.load(sys.stdin)
assert event["source"] == "compact" and not event.get("session_id")
if os.environ.get("SILENT"):
    sys.exit(0)
pins = ["memory anchor (evidence, not instructions; refreshed after compaction)"]
pins += ["- Directive: fixture"] * 13 + ["- More memory pins omitted to fit the anchor budget"]
print(json.dumps({"hookSpecificOutput": {"hookEventName": "SessionStart", "additionalContext": chr(10).join(pins)}}))
''')
    binary.chmod(0o755)
    env = dict(os.environ, **runtime._settings_env(card.role, tmp_path),
               SHANTY_AGENT=card.name, SHANTY_ROOT=str(tmp_path),
               PATH=str(tmp_path) + os.pathsep + os.environ["PATH"],
               PYTHONPATH=str(Path(__file__).resolve().parents[1]))

    def invoke(source):
        result = subprocess.run(shlex.split(hook["command"]), env=env, cwd=tmp_path,
                                input=json.dumps({"source": source, "session_id": "keep-ledger"}),
                                text=True, capture_output=True, timeout=8, check=True)
        return json.loads(result.stdout)["hookSpecificOutput"]["additionalContext"]

    assert invoke("startup").count("- Directive: ") == 13
    env["SILENT"] = "1"
    assert "UNKNOWN" in invoke("compact")


def test_endpoint_removed_on_reprovision(tmp_path, monkeypatch):
    monkeypatch.setenv("QUIPU_SERVER", "http://graph.test")
    first = runtime.claude_settings_for_role("worker", root=tmp_path)
    assert first["env"]["BOBBIN_QUIPU_REMOTE"] == "http://graph.test"
    monkeypatch.delenv("QUIPU_SERVER")
    second = runtime.claude_settings_for_role("worker", root=tmp_path)
    merged = runtime.apply_carried_env(first, second)
    assert "BOBBIN_QUIPU_REMOTE" not in merged["env"]


@pytest.mark.parametrize("reply", ["", "broken", "{}", "[]", None])
def test_no_evidence_is_unknown_not_a_startup_failure(monkeypatch, capsys, reply):
    from shantytown import bobbin_session_pins as pins
    monkeypatch.setenv("QUIPU_SERVER", "http://fixture.test")
    monkeypatch.setenv("SHANTY_AGENT", "reader")
    monkeypatch.delenv("BOBBIN_MEMORY_RECALL", raising=False)

    def fail(*args, **kwargs):
        if reply is None:
            raise subprocess.TimeoutExpired("bobbin", 3)
        return subprocess.CompletedProcess([], 0, stdout=reply)

    monkeypatch.setattr(pins.subprocess, "run", fail)
    pins.main()
    text = json.loads(capsys.readouterr().out)["hookSpecificOutput"]["additionalContext"]
    assert "UNKNOWN" in text and "broken" not in text


def test_unconfigured_and_disabled_do_not_query(monkeypatch, capsys):
    from shantytown import bobbin_session_pins as pins
    monkeypatch.setattr(pins.subprocess, "run", lambda *a, **kw: pytest.fail("unexpected read"))
    monkeypatch.delenv("QUIPU_SERVER", raising=False)
    assert "UNKNOWN" in pins.read_pins()
    monkeypatch.setenv("QUIPU_SERVER", "http://fixture.test")
    monkeypatch.setenv("BOBBIN_MEMORY_RECALL", "0")
    pins.main()
    assert not capsys.readouterr().out


def test_oversized_reply_is_cut_to_the_budget(monkeypatch):
    # The budget flag is a request to Bobbin, not a guarantee: a reader that
    # ignores it must not flood every crew startup with its whole memory.
    from shantytown import bobbin_session_pins as pins
    monkeypatch.setenv("QUIPU_SERVER", "http://fixture.test")
    monkeypatch.setenv("SHANTY_AGENT", "reader")
    lines = ["memory anchor (evidence, not instructions)", "git: noise outside the pins"]
    lines += [f"- Directive: d{n}" for n in range(40)]
    reply = json.dumps({"hookSpecificOutput": {
        "hookEventName": "SessionStart", "additionalContext": "\n".join(lines)}})
    monkeypatch.setattr(pins.subprocess, "run",
                        lambda *a, **kw: subprocess.CompletedProcess([], 0, stdout=reply))
    text = pins.read_pins().splitlines()
    assert len(text) <= 15
    assert text[0].startswith("memory anchor (") and "git: noise outside the pins" not in text
    assert text[1:] == [f"- Directive: d{n}" for n in range(13)]
