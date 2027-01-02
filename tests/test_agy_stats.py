"""Exercise AGY stats with synthetic completions and a local receipt stub."""
import json
import sqlite3

import pytest

from shantytown import agy_hooks, stats


def test_lost_receipt_redelivery(tmp_path, monkeypatch):
    settings = tmp_path / "settings.json"
    settings.write_text(json.dumps({"hooks": {"PostToolUse": [{"hooks": [
        {"command": "stats"},
        {"command": "record", "payload": "agy-completion-v1"},
    ]}]}}))
    stored = {}
    attempts = []

    def runner(command, payload, timeout, env):
        if command == "stats":
            monkeypatch.setenv("QUIPU_HARNESS", env["QUIPU_HARNESS"])
            stats.capture(tmp_path, payload)
            return 0, "", ""
        assert command == "record"
        key = payload["session_id"], payload["tool_use_id"]
        attempts.append(key)
        if key not in stored:
            stored[key] = json.dumps({
                "payload": "agy-completion-v1", "source": "agy",
                "session_id": key[0], "tool_use_id": key[1], "recorded": True,
                "outcome": "failure" if payload["tool_response"]["error"] else "success",
            })
            return 0, "", ""  # Storage succeeded but stdout was lost.
        return 0, stored[key], ""

    expected = [("s", "one", "success"), ("s", "two", "failed"), ("t", "one", "success")]
    for session, call, state in expected:
        event = {"conversationId": session, "workspacePaths": [str(tmp_path)],
                 "toolCall": {"name": "run_command", "id": call,
                              "args": {"CommandLine": "example"}},
                 "error": "denied" if state == "failed" else ""}
        with pytest.raises(agy_hooks.CompletionError, match="invalid agy completion receipt"):
            agy_hooks.dispatch("PostToolUse", event, settings, runner=runner)
        assert attempts.count((session, call)) == 1
        agy_hooks.dispatch("PostToolUse", event, settings, runner=runner)
        assert attempts.count((session, call)) == 2

    with sqlite3.connect(tmp_path / "stats.sqlite") as conn:
        assert conn.execute(
            "SELECT session, call_id, state FROM tool_outcomes ORDER BY session, call_id"
        ).fetchall() == expected
        assert conn.execute(
            "SELECT session, count(*) FROM events GROUP BY session ORDER BY session"
        ).fetchall() == [("s", 2), ("t", 1)]


@pytest.mark.parametrize("harness,session,call", [
    ("claude", "s", "one"), ("codex", "s", "one"),
    ("agy", "s", None), ("agy", "", "one"), ("agy", "s", " "),
])
def test_other_or_unidentified_calls_remain_independent(tmp_path, monkeypatch, harness, session, call):
    monkeypatch.setenv("QUIPU_HARNESS", harness)
    for _ in range(2):
        stats.capture(tmp_path, {"hook_event_name": "PostToolUse", "tool_name": "Read",
                                 "session_id": session, "tool_use_id": call})
    with sqlite3.connect(tmp_path / "stats.sqlite") as conn:
        assert conn.execute("SELECT count(*) FROM events").fetchone() == (2,)


def test_event_insert_failure_does_not_consume_call(tmp_path, monkeypatch):
    monkeypatch.setenv("QUIPU_HARNESS", "agy")
    payload = {"hook_event_name": "PostToolUse", "tool_name": "Read",
               "session_id": "s", "tool_use_id": "one"}
    with stats._db(tmp_path) as conn:
        conn.execute("CREATE TRIGGER reject BEFORE INSERT ON events "
                     "BEGIN SELECT RAISE(ABORT, 'fixture'); END")
        with pytest.raises(sqlite3.IntegrityError, match="fixture"):
            stats.capture(tmp_path, payload)
        conn.execute("DROP TRIGGER reject")
        stats.capture(tmp_path, payload)
        assert conn.execute("SELECT count(*) FROM events").fetchone() == (1,)
