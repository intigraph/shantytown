"""Harness-owned session usage parsing (aegis-8c1cv)."""
from __future__ import annotations

import json
import io

import pytest

from shantytown.harness import ClaudeHarness, CodexHarness
from shantytown import stats


def test_claude_sums_message_deltas_and_keeps_cache_dimensions(tmp_path):
    p = tmp_path / "claude.jsonl"
    p.write_text("\n".join(json.dumps({"message": {"usage": u}}) for u in [
        {"input_tokens": 2, "cache_read_input_tokens": 3,
         "cache_creation_input_tokens": 5, "output_tokens": 7},
        {"input_tokens": 11, "output_tokens": 13},
    ]) + "\n")
    got = ClaudeHarness().read_usage(p)
    assert got is not None
    assert (got.input_tokens, got.cached_input_tokens,
            got.cache_write_input_tokens, got.output_tokens, got.total_tokens) == (13, 3, 5, 20, 41)


def test_codex_uses_final_cumulative_snapshot_not_the_sum(tmp_path):
    p = tmp_path / "codex.jsonl"
    def event(total, inp, out):
        return {"type": "event_msg", "payload": {"type": "token_count", "info": {
            "total_token_usage": {"total_tokens": total, "input_tokens": inp,
                                  "cached_input_tokens": 4, "output_tokens": out,
                                  "reasoning_output_tokens": 2}}}}
    p.write_text("\n".join(map(json.dumps, [event(10, 7, 3), event(30, 21, 9)])) + "\n")
    got = CodexHarness().read_usage(p)
    assert got is not None
    assert (got.total_tokens, got.input_tokens, got.output_tokens) == (30, 21, 9)


def test_absent_usage_is_unknown_not_zero(tmp_path):
    p = tmp_path / "empty.jsonl"; p.write_text(json.dumps({"type": "event_msg"}) + "\n")
    assert ClaudeHarness().read_usage(p) is None
    assert CodexHarness().read_usage(p) is None


def test_stats_reads_each_harness_store_and_keeps_missing_usage_unknown(tmp_path, monkeypatch):
    """The end-to-end seam: card -> harness-owned store -> provider-labelled stats.

    Codex is mapped by its recorded cwd; Claude's hyphenated workspace proves we
    compare the encoded project slug rather than trying to decode it.
    """
    root, home = tmp_path / "store", tmp_path / "home"
    crew = root / "crew"; crew.mkdir(parents=True)
    claude_ws = "/work/a-team"
    codex_ws = "/work/codex-team"
    role_codex_ws = "/work/role-codex-team"
    (crew / "claude-agent.json").write_text(json.dumps({"role": "worker", "workspace": claude_ws}))
    (crew / "codex-agent.json").write_text(json.dumps({"role": "worker", "workspace": codex_ws,
                                                        "harness": "codex"}))
    (crew / "role-codex-agent.json").write_text(json.dumps(
        {"role": "worker", "workspace": role_codex_ws, "harness": "codex"}))
    # The resolver's per-agent override wins over the role home.  Usage must
    # follow this path, not the default ~/.codex home.
    codex_home = root / "settings" / "codex" / "agent-codex-agent"
    codex_home.mkdir(parents=True)
    (codex_home / "config.toml").write_text("model = \"test\"\n")
    role_codex_home = root / "settings" / "codex" / "worker"
    role_codex_home.mkdir(parents=True)
    (role_codex_home / "config.toml").write_text("model = \"test\"\n")
    cp = home / ".claude" / "projects" / "-work-a-team" / "one.jsonl"
    cp.parent.mkdir(parents=True)
    cp.write_text(json.dumps({"message": {"usage": {"input_tokens": 2, "output_tokens": 3}}}) + "\n")
    xp = codex_home / "sessions" / "2026" / "08" / "07" / "rollout.jsonl"
    xp.parent.mkdir(parents=True)
    xp.write_text("\n".join(json.dumps(x) for x in [
        {"payload": {"cwd": codex_ws}},
        {"type": "event_msg", "payload": {"info": {"total_token_usage": {
            "total_tokens": 12, "input_tokens": 8, "output_tokens": 4}}}},
    ]) + "\n")
    # A second Codex session belonging to the same card has no token snapshot.
    (xp.parent / "unknown.jsonl").write_text(json.dumps({"payload": {"cwd": codex_ws}}) + "\n")
    rp = role_codex_home / "sessions" / "2026" / "08" / "07" / "role.jsonl"
    rp.parent.mkdir(parents=True)
    rp.write_text("\n".join(json.dumps(x) for x in [
        {"payload": {"cwd": role_codex_ws}},
        {"type": "event_msg", "payload": {"info": {"total_token_usage": {
            "total_tokens": 9, "input_tokens": 5, "output_tokens": 4}}}},
    ]) + "\n")

    got = stats.session_usage(root, home=home)
    assert got["claude-agent"]["claude"][0].total_tokens == 5
    assert got["codex-agent"]["codex"][0].total_tokens == 12
    assert got["codex-agent"]["codex"][1] == 1
    assert got["codex-agent"]["codex"][2] == 1
    assert got["role-codex-agent"]["codex"][0].total_tokens == 9
    # A transcript-only agent is included even before a capture hook event exists.
    monkeypatch.setattr(stats.Path, "home", lambda: home)
    buf = io.StringIO()
    assert stats.stats_report(root, out=buf) == 0
    rendered = buf.getvalue()
    assert "claude_tokens=5" in rendered
    assert "codex_tokens=12 (1 session unknown)" in rendered
    assert "usage_known=1 usage_in=8 usage_out=4 cache_read=0" in rendered


def test_stats_normalises_cache_hit_denominator_across_providers():
    rendered = stats._render_usage({
        "claude": (stats.Usage(input_tokens=10, cached_input_tokens=30,
                               cache_write_input_tokens=10, output_tokens=5,
                               total_tokens=55), 0, 1),
        # Codex input already includes its cached subset.
        "codex": (stats.Usage(input_tokens=50, cached_input_tokens=20,
                              output_tokens=7, total_tokens=57), 0, 1),
    })
    assert "usage_known=1 usage_in=100 usage_out=12 cache_read=50" in rendered


def test_unknown_only_usage_does_not_claim_measured_zeros():
    rendered = stats._render_usage({"codex": (stats.Usage(), 2, 0)})
    assert "usage_known=" not in rendered
    assert "codex_tokens=0 (2 sessions unknown)" in rendered


def _block(mid, kind, usage, **extra):
    """One assistant line: Claude Code writes one per content block, each
    repeating the whole message's usage."""
    return dict({"type": "assistant", "requestId": "req_" + mid,
                 "message": {"id": mid, "content": [{"type": kind}], "usage": usage}},
                **extra)


def _write(path, records):
    path.write_text("".join(json.dumps(r) + "\n" for r in records))
    return path


U1 = {"input_tokens": 2, "cache_read_input_tokens": 100,
      "cache_creation_input_tokens": 50, "output_tokens": 30}
U2 = {"input_tokens": 1, "cache_read_input_tokens": 200, "output_tokens": 5}


def test_claude_counts_a_message_once_however_many_blocks_repeat_its_usage(tmp_path):
    p = _write(tmp_path / "s.jsonl", [
        _block("msg_a", "thinking", U1), _block("msg_a", "text", U1),
        _block("msg_a", "tool_use", U1), _block("msg_a", "tool_use", U1),
        {"type": "user", "message": {"content": [{"type": "tool_result"}]}},
        _block("msg_b", "text", U2)])
    got = ClaudeHarness().read_usage(p)
    assert (got.input_tokens, got.cached_input_tokens, got.cache_write_input_tokens,
            got.output_tokens, got.total_tokens) == (3, 300, 50, 35, 388)
    # The old line sum, which this must not equal, was 4x msg_a plus msg_b.
    assert got.total_tokens != 4 * 182 + 206


def test_claude_streaming_updates_of_one_message_keep_the_last_usage(tmp_path):
    early = dict(U1, output_tokens=1)
    p = _write(tmp_path / "s.jsonl", [
        _block("msg_a", "text", early), _block("msg_a", "text", dict(U1, output_tokens=12)),
        _block("msg_a", "tool_use", U1)])
    got = ClaudeHarness().read_usage(p)
    assert got.output_tokens == 30 and got.total_tokens == 182


def test_claude_sidechain_messages_count_once_each_beside_the_main_thread(tmp_path):
    p = _write(tmp_path / "s.jsonl", [
        _block("msg_main", "tool_use", U1),
        _block("msg_sub1", "text", U2, isSidechain=True),
        _block("msg_sub1", "tool_use", U2, isSidechain=True),
        _block("msg_sub2", "text", U2, isSidechain=True)])
    assert ClaudeHarness().read_usage(p).total_tokens == 182 + 2 * 206


def test_claude_api_request_blob_lines_add_nothing(tmp_path):
    """A request blob replays the conversation sent to the API; even one
    carrying a usage-shaped message must not count a call a second time."""
    blob = {"type": "api-request-blob", "hash": "h",
            "message": {"role": "assistant", "id": "msg_a",
                        "content": [{"type": "tool_use"}], "usage": U1}}
    p = _write(tmp_path / "s.jsonl", [_block("msg_a", "tool_use", U1), blob, blob,
                                      dict(blob, message=dict(blob["message"], id="msg_z"))])
    assert ClaudeHarness().read_usage(p).total_tokens == 182


def test_claude_once_per_message_check_can_fail(tmp_path):
    """Two distinct messages with equal usage are two calls, not one."""
    p = _write(tmp_path / "s.jsonl", [_block("msg_a", "text", U1), _block("msg_b", "text", U1)])
    assert ClaudeHarness().read_usage(p).total_tokens == 2 * 182


def test_stop_hook_tokens_count_each_message_once(tmp_path):
    p = _write(tmp_path / "s.jsonl", [_block("msg_a", "thinking", U1),
                                      _block("msg_a", "tool_use", U1),
                                      _block("msg_b", "text", U2)])
    assert stats._transcript_tokens(str(p)) == (3, 35)


def _only_request_id(mid, kind, usage):
    """A line of the same message that names only its request id."""
    line = _block(mid, kind, usage)
    del line["message"]["id"]
    return line


@pytest.mark.parametrize("order", ["message_id_first", "request_id_first"])
def test_claude_message_keyed_by_message_id_and_by_request_id_counts_once(tmp_path, order):
    lines = [_block("msg_a", "text", U1), _only_request_id("msg_a", "tool_use", U1)]
    if order == "request_id_first":
        lines.reverse()
    p = _write(tmp_path / "s.jsonl", lines + [_block("msg_b", "text", U2)])
    assert ClaudeHarness().read_usage(p).total_tokens == 182 + 206


def test_claude_request_id_alias_does_not_merge_distinct_requests(tmp_path):
    """The alias check can fail: two request ids are two calls."""
    p = _write(tmp_path / "s.jsonl", [_block("msg_a", "text", U1),
                                      _only_request_id("msg_b", "text", U1)])
    assert ClaudeHarness().read_usage(p).total_tokens == 2 * 182
