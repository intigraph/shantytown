"""The Bobbin transcript projection keeps signal and drops duplicated output."""
from __future__ import annotations

import json
import os
from pathlib import Path
import subprocess


ROOT = Path(__file__).resolve().parents[1]
SCRIPT = ROOT / "scripts" / "st-history-corpus.sh"


def _run(
    tmp_path: Path,
    files: dict[str, list[dict]],
    extra_env: dict[str, str] | None = None,
) -> dict[str, str]:
    source = tmp_path / "scrubbed"
    output = tmp_path / "corpus"
    for relative, rows in files.items():
        path = source / relative
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text("".join(json.dumps(row) + "\n" for row in rows))
    env = os.environ | {
        "ST_HISTORY_SCRUBBED_DIR": str(source),
        "ST_HISTORY_CORPUS_DIR": str(output),
    }
    env.update(extra_env or {})
    done = subprocess.run([str(SCRIPT)], env=env, capture_output=True, text=True)
    assert done.returncode == 0, done.stderr
    return {str(p.relative_to(output)): p.read_text() for p in output.rglob("*.md")}


def test_claude_keeps_dialogue_thinking_and_invocations_but_not_results(tmp_path):
    rows = [
        {"type": "assistant", "message": {"content": [
            {"type": "thinking", "thinking": "reasoned signal"},
            {"type": "text", "text": "assistant dialogue"},
            {"type": "tool_use", "name": "Read", "input": {"file": "x"}},
        ]}},
        {"type": "user", "message": {"content": [
            {"type": "text", "text": "human dialogue"},
            {"type": "tool_result", "content": "duplicated machine output"},
        ]}},
    ]
    corpus = _run(tmp_path, {"dearing/session.jsonl": rows})
    text = corpus["dearing/session.md"]
    assert "schema: agent-transcript/v1" in text
    assert "agent: dearing" in text
    assert "harness: claude" in text
    assert "[assistant/thinking] reasoned signal" in text
    assert "[assistant/text] assistant dialogue" in text
    assert "[assistant/tool:Read]" in text
    assert "[user/text] human dialogue" in text
    assert "duplicated machine output" not in text
    assert "/tool_result]" not in text


def test_codex_keeps_dialogue_and_invocations_but_not_outputs(tmp_path):
    rows = [
        {"type": "response_item", "payload": {
            "type": "message", "role": "assistant",
            "content": [{"type": "output_text", "text": "codex dialogue"}],
        }},
        {"type": "response_item", "payload": {
            "type": "custom_tool_call", "name": "exec_command", "input": "do thing",
        }},
        {"type": "response_item", "payload": {
            "type": "custom_tool_call_output", "output": "duplicated command output",
        }},
    ]
    corpus = _run(tmp_path, {"gennaro/rollout-2026-09-02.jsonl": rows})
    text = corpus["gennaro/rollout-2026-09-02.md"]
    assert "schema: agent-transcript/v1" in text
    assert "harness: codex" in text
    assert "[assistant/text] codex dialogue" in text
    assert "[assistant/tool:exec_command] do thing" in text
    assert "duplicated command output" not in text
    assert "/tool_result]" not in text


def test_old_projection_is_rebuilt_even_when_its_mtime_is_newer(tmp_path):
    files = {"agent/session.jsonl": [
        {"type": "user", "message": {"content": "current dialogue"}},
    ]}
    corpus = _run(tmp_path, files)
    output = tmp_path / "corpus" / "agent" / "session.md"
    output.write_text("# old projection without a version\n[user/tool_result] stale output\n")
    source = tmp_path / "scrubbed" / "agent" / "session.jsonl"
    os.utime(output, (source.stat().st_mtime + 60, source.stat().st_mtime + 60))

    corpus = _run(tmp_path, files)
    text = corpus["agent/session.md"]
    assert "# projection: 4" in text
    assert "current dialogue" in text
    assert "stale output" not in text


def test_v4_replaces_the_legacy_txt_derivative(tmp_path):
    output = tmp_path / "corpus" / "agent" / "session.txt"
    output.parent.mkdir(parents=True)
    output.write_text("[user/tool_result] legacy duplicated output\n")
    corpus = _run(tmp_path, {"agent/session.jsonl": [
        {"type": "user", "message": {"content": "kept dialogue"}},
    ]})
    assert "agent/session.md" in corpus
    assert not output.exists()


def test_optional_sync_publishes_only_after_projection(tmp_path):
    bindir = tmp_path / "bin"
    bindir.mkdir()
    calls = tmp_path / "rsync-calls"
    rsync = bindir / "rsync"
    rsync.write_text(
        "#!/bin/sh\n"
        f"printf '%s\\n' \"$@\" > {calls}\n"
        'echo unchecked > "$ST_HISTORY_CORPUS_DIR/agent/session.md"\n'
        'echo unchecked > "$ST_HISTORY_CORPUS_DIR/agent/new.md"\n'
        f'cp -R "$4" "{tmp_path}/sent"\n'
    )
    rsync.chmod(0o755)
    # The sync asks the capture's masking record first; give it a store of its
    # own that records a covered capture, so it never resolves a real one.
    import time
    from shantytown import stats
    shanty = tmp_path / "shanty"
    shanty.mkdir()
    conn = stats._db(shanty)
    stats._record_token_sources(conn, "agent", {
        "QUIPU_AUTH_TOKEN_FILE": ["config [env]"], "QUIPU_TOKEN_FILE": [],
        "config": "read", "files": [], "agent_override": False}, time.time())
    conn.commit()
    conn.close()
    # The gate also scans the projection for known token values, which needs
    # masking covered in its own process: a fixture token file and home only.
    token = tmp_path / "fixture-token"
    token.write_text("fixture-token-value-0123456789\n")
    (shanty / "shantytown.toml").write_text(f'[env]\nQUIPU_AUTH_TOKEN_FILE = "{token}"\n')
    home = tmp_path / "home"
    home.mkdir()
    _run(
        tmp_path,
        {"agent/session.jsonl": [
            {"type": "user", "message": {"content": "kept dialogue"}},
        ]},
        {
            "PATH": f"{bindir}:{os.environ['PATH']}",
            "ST_HISTORY_CORPUS_SYNC_DEST": "sync-target",
            "SHANTY_ROOT": str(shanty),
            "HOME": str(home),
        },
    )
    sent = tmp_path / "sent" / "agent"
    assert (tmp_path / "corpus/agent/session.md").read_text() == "unchecked\n"
    assert "kept dialogue" in (sent / "session.md").read_text()
    assert not (sent / "new.md").exists()
    args = calls.read_text()
    assert "--delete" in args
    assert "sync-target/" in args


def test_unshaped_credential_canaries_in_both_harness_results_never_project(tmp_path):
    """Security contract, independent of scrubber patterns and result omission."""
    canary = "opaque credential canary without any token prefix"
    rows = {
        "tester/session.jsonl": [
            {"type": "user", "message": {"content": [
                {"type": "text", "text": "claude dialogue control"},
                {"type": "tool_result", "content": [{"type": "text", "text": canary}]},
            ]}},
        ],
        "tester/rollout-session.jsonl": [
            {"type": "response_item", "payload": {"type": "message", "role": "user",
                "content": [{"type": "input_text", "text": "codex dialogue control"}]}},
            {"type": "response_item", "payload": {"type": "custom_tool_call_output", "output": canary}},
            {"type": "response_item", "payload": {"type": "function_call_output", "output": canary}},
            {"type": "response_item", "payload": {"type": "message", "role": "tool",
                "content": [{"type": "output_text", "text": canary}]}},
        ],
    }
    corpus = _run(tmp_path, rows)
    assert len(corpus) == 2
    assert "claude dialogue control" in corpus["tester/session.md"]
    assert "codex dialogue control" in corpus["tester/rollout-session.md"]
    assert all(canary not in text for text in corpus.values())
