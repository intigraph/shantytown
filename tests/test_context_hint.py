"""Exercise the actual Stop consumers, including their formerly silent exits."""
import io
import json

import pytest

from shantytown import context_hint as ch, context_spend as cs, session_budget as sb
from shantytown import stop_event, stop_policy
from shantytown.protocols import Agent


def world(tmp_path, role="worker", extra=""):
    (tmp_path / "shantytown.toml").write_text(
        '[session_budget]\ncontext_window = 1000\ncontext_threshold_pct = 70\n' + extra)
    path = tmp_path / "session.jsonl"
    turn(path, 700)
    card = Agent(name="reader", role=role, pane="p")
    return card, {"session_id": "session-one", "transcript_path": str(path)}


def turn(path, tokens):
    from pathlib import Path
    Path(path).write_text(json.dumps({"message": {"model": "ambiguous-model", "usage": {
        "input_tokens": 2, "cache_read_input_tokens": tokens - 2,
        "cache_creation_input_tokens": 0}}}) + "\n")


@pytest.mark.parametrize("role", ["worker", "lead", "administrator"])
def test_actual_stop_paths_emit_once_even_with_active_work(tmp_path, monkeypatch, capsys, role):
    card, payload = world(tmp_path, role)
    class Reg:
        def get(self, _):
            return card
    monkeypatch.setattr("sys.stdin", io.StringIO(json.dumps(payload)))
    # If occupancy were checked after the old early-return/decision paths,
    # these calls would run instead of the hint reaching the model.
    def forbidden(*args, **kwargs):
        raise AssertionError("ordinary stop policy reached before context feedback")
    monkeypatch.setattr(stop_event, "_bd_json", forbidden)
    monkeypatch.setattr(stop_policy, "gather", forbidden)
    if role == "administrator":
        stop_policy.run(tmp_path, card.name, reg=Reg())
    else:
        stop_event._haul(Reg(), None, card.name, tmp_path)
    message = json.loads(capsys.readouterr().out)
    assert message["decision"] == "block"
    assert message["systemMessage"] == message["reason"]
    assert "70%" in message["reason"]
    assert "st agent cycle --self --checkpoint-file <notes-file>" in message["reason"]
    assert "Handoff decision" in message["reason"]
    assert not ch.emit(tmp_path, card, payload)
    assert capsys.readouterr().out == ""
    assert not (tmp_path / "notify/cycle-requests.json").exists()
    assert not (tmp_path / "session_budget").exists(), "never latch a work ceiling"
    assert sb.gate(tmp_path, card.name)[2] is None


def test_session_start_rebinds_before_first_stop_without_guessing_usage(tmp_path, monkeypatch):
    card, payload = world(tmp_path)
    ch.emit(tmp_path, card, payload)
    fresh = tmp_path / "fresh.jsonl"
    fresh.write_text("{}\n")
    new = {"session_id": "after-clear", "transcript_path": str(fresh)}
    monkeypatch.setattr(sb, "current_session", lambda *_: "session-one")
    ch.session_start(tmp_path, card, new)
    snapshot = ch._load(ch._path(tmp_path, card))
    assert snapshot["payload"] == new
    assert snapshot["reported"] is None
    assert "UNKNOWN" in ch.crew_label(tmp_path, card)
    assert "70%" not in ch.crew_label(tmp_path, card)
    turn(fresh, 120)
    assert "12%" in ch.crew_label(tmp_path, card)


def test_repeated_session_start_does_not_rearm_a_reported_crossing(tmp_path, capsys):
    card, payload = world(tmp_path)
    assert ch.emit(tmp_path, card, payload)
    capsys.readouterr()
    ch.session_start(tmp_path, card, payload)
    assert not ch.emit(tmp_path, card, payload)
    assert capsys.readouterr().out == ""


def test_below_threshold_rearms_and_new_session_rearms(tmp_path, capsys):
    card, payload = world(tmp_path)
    assert ch.emit(tmp_path, card, payload)
    turn(payload["transcript_path"], 699)
    assert ch.emit(tmp_path, card, payload)  # earlier preparation band
    turn(payload["transcript_path"], 701)
    assert ch.emit(tmp_path, card, payload)
    assert not ch.emit(tmp_path, card, payload)
    payload["session_id"] = "new-session"
    assert ch.emit(tmp_path, card, payload)


@pytest.mark.parametrize("change,expected", [
    ({"transcript_path": "missing"}, "UNKNOWN"),
    ({"session_id": None}, "UNKNOWN"),
])
def test_unreadable_identity_or_transcript_is_not_zero(tmp_path, capsys, change, expected):
    card, payload = world(tmp_path)
    payload.update(change)
    assert ch.emit(tmp_path, card, payload)
    message = json.loads(capsys.readouterr().out)["reason"]
    assert expected in message and "0%" not in message


def test_over_window_is_configuration_fault_not_cycle_hint(tmp_path, capsys):
    card, payload = world(tmp_path)
    turn(payload["transcript_path"], 1001)
    assert ch.emit(tmp_path, card, payload)
    message = json.loads(capsys.readouterr().out)["reason"]
    assert "EXCEEDS" in message and "CONTEXT HINT" not in message
    assert not ch.emit(tmp_path, card, payload), "fault must not trap the session"


def test_crew_reads_same_transcript_but_rejects_stale_session(tmp_path, monkeypatch):
    card, payload = world(tmp_path)
    ch.emit(tmp_path, card, payload)
    monkeypatch.setattr(sb, "current_session", lambda *_: payload["session_id"])
    assert "ceiling (context), advisory" in ch.crew_label(tmp_path, card)
    turn(payload["transcript_path"], 400)
    assert "40%" in ch.crew_label(tmp_path, card)
    monkeypatch.setattr(sb, "current_session", lambda *_: "other-session")
    assert "UNKNOWN" in ch.crew_label(tmp_path, card)


@pytest.mark.parametrize("key,value", [
    ("context_window", 0), ("context_window", 1000.5), ("context_window", True),
    ("context_threshold_pct", 0), ("context_threshold_pct", 100),
    ("context_threshold_pct", float("nan")), ("context_threshold_pct", True),
    ("context_by_role", []), ("context_by_role", {"lead": {"typo": 1}}),
])
def test_invalid_window_or_threshold_fails_loud(key, value):
    with pytest.raises(sb.BudgetError):
        sb.parse({key: value})


def test_role_override_inherits_and_omission_stays_off():
    assert sb.parse({}).context_for("worker") is None
    limits = sb.parse({"context_window": 1000, "context_by_role": {
        "lead": {"context_threshold_pct": 60}}})
    assert limits.context_for("worker") == sb.ContextLimits(1000, 50)
    assert limits.context_for("lead") == sb.ContextLimits(1000, 60)
    assert sb.parse({"context_threshold_pct": 70}).context.window is None


def test_bad_config_emits_unknown_not_silent_off(tmp_path, capsys):
    card, payload = world(tmp_path)
    (tmp_path / "shantytown.toml").write_text('[session_budget]\ncontext_window = -1\n')
    assert ch.emit(tmp_path, card, payload)
    assert "UNKNOWN" in json.loads(capsys.readouterr().out)["reason"]


@pytest.mark.parametrize("usage", [{"output_tokens": 90}, {"input_tokens": -1},
                                    {"input_tokens": True}, {"input_tokens": "100"}])
def test_malformed_latest_usage_is_unknown_not_zero_or_old_value(tmp_path, usage):
    path = tmp_path / "s.jsonl"
    turn(path, 700)
    with path.open("a") as f:
        f.write(json.dumps({"message": {"usage": usage}}) + "\n")
    assert cs.read(path, 1000).state == cs.UNKNOWN


def test_reverse_reader_crosses_large_records_and_ignores_sidechain(tmp_path):
    path = tmp_path / "s.jsonl"
    turn(path, 700)
    with path.open("a") as f:
        f.write(json.dumps({"content": "x" * 140000}) + "\n")
        f.write(json.dumps({"isSidechain": True, "message": {"usage": {"input_tokens": 1}}}) + "\n")
        f.write('{"partial":')
    assert cs.read_consumed(path)[0] == 700


def test_codex_uses_last_input_not_cumulative_or_cached_again(tmp_path):
    path = tmp_path / "s.jsonl"
    path.write_text(json.dumps({"type": "event_msg", "payload": {
        "type": "token_count", "info": {
            "total_token_usage": {"input_tokens": 9000000},
            "last_token_usage": {"input_tokens": 700, "cached_input_tokens": 650}}}}))
    assert cs.read_consumed(path)[0] == 700


@pytest.mark.parametrize("data", [{"payload": []}, {"payload": {"session_id": "s"}, "at": "bad"}])
def test_corrupt_snapshot_is_unknown(tmp_path, data):
    card, _ = world(tmp_path)
    ch._save(ch._path(tmp_path, card), data)
    assert "UNKNOWN" in ch.crew_label(tmp_path, card)


def test_explicit_agent_window_overrides_role_and_reaches_hook(tmp_path, capsys):
    card, payload = world(tmp_path, extra='[session_budget.context_by_agent.reader]\ncontext_window = 500\n')
    assert ch.policy(tmp_path, card)[0].window == 500
    assert ch.emit(tmp_path, card, payload)
    assert "EXCEEDS" in json.loads(capsys.readouterr().out)["reason"]
    assert sb.parse({"context_by_agent": {"reader": {"context_window": 1000}}}).context_for("worker", "other") == sb.ContextLimits()


@pytest.mark.parametrize("native,expected", [(1000, cs.MEASURED), (0, cs.UNKNOWN),
                                             (True, cs.UNKNOWN), ("1000", cs.UNKNOWN),
                                             (None, cs.UNKNOWN)])
def test_codex_native_capacity_without_declaration(tmp_path, native, expected):
    path = tmp_path / "native.jsonl"
    path.write_text(json.dumps({"type": "event_msg", "payload": {"type": "token_count",
        "info": {"last_token_usage": {"input_tokens": 750}, "model_context_window": native}}}))
    reading = cs.read(path, None)
    assert reading.state == expected
    if expected == cs.MEASURED:
        assert reading.pct == 75
    assert cs.read(path, 2000).pct == 37.5, "explicit override remains authoritative"


def test_native_window_and_usage_come_from_same_latest_record(tmp_path, capsys):
    card, payload = world(tmp_path)
    (tmp_path / "shantytown.toml").write_text('[session_budget]\ncontext_threshold_pct = 70\n')
    from pathlib import Path
    def record(window):
        return {"type": "event_msg", "payload": {"type": "token_count", "info": {
            "model_context_window": window, "last_token_usage": {"input_tokens": 750}}}}
    path = Path(payload["transcript_path"])
    path.write_text(json.dumps(record(2000)) + "\n" + json.dumps(record(1000)))
    assert ch.emit(tmp_path, card, payload)
    assert "75%" in json.loads(capsys.readouterr().out)["reason"]
    path.write_text(json.dumps(record(1000)) + "\n" + json.dumps(record(None)))
    assert cs.read(path, None).state == cs.UNKNOWN, "never reuse old capacity after a change"


@pytest.mark.parametrize("scope", ["context_by_agent", "context_by_role"])
def test_partial_rollout_measures_native_capacity_and_exposes_missing_window(
        tmp_path, capsys, scope):
    card, payload = world(tmp_path)
    (tmp_path / "shantytown.toml").write_text(
        f'[session_budget.{scope}.other]\ncontext_window = 2000\n')
    assert ch.policy(tmp_path, card)[0] == sb.ContextLimits()
    # Another agent's declaration must not disguise this Claude session's gap.
    assert ch.emit(tmp_path, card, payload)
    reason = json.loads(capsys.readouterr().out)["reason"]
    assert "for reader" in reason and "UNKNOWN" in reason
    assert "context_window" in reason and "under-threshold" in reason
    assert not ch.emit(tmp_path, card, payload), "unknown must not trap a Stop loop"
    from pathlib import Path
    Path(payload["transcript_path"]).write_text(json.dumps({
        "type": "event_msg", "payload": {"type": "token_count", "info": {
            "model_context_window": 1000, "last_token_usage": {"input_tokens": 750}}}}))
    assert ch.emit(tmp_path, card, payload), "native capacity resolves without a stanza"
    reason = json.loads(capsys.readouterr().out)["reason"]
    assert "75%" in reason and "50%" in reason


def test_completely_unconfigured_deployment_stays_disabled(tmp_path, capsys):
    card, payload = world(tmp_path)
    (tmp_path / "shantytown.toml").write_text("")
    assert not ch.emit(tmp_path, card, payload)
    assert ch.crew_label(tmp_path, card) is None
    assert capsys.readouterr().out == ""


@pytest.mark.parametrize('tokens,decision', [(700, 'handoff'), (700, 'continue'), (950, 'handoff')])
def test_cycle_hint_names_owned_background_task_cleanup(tmp_path, monkeypatch, capsys, tokens, decision):
    card, payload = world(tmp_path)
    turn(payload['transcript_path'], tokens)
    monkeypatch.setattr(ch, '_decide', lambda *a: dict(decision=decision, reason='fixture'))
    assert ch.emit(tmp_path, card, payload)
    message = json.loads(capsys.readouterr().out)['reason']
    assert 'stop or await only your own running background tasks' in message
    assert 'Claude: TaskStop' in message and 'Codex: /ps' in message
    assert 'Before ending your turn' in message


@pytest.mark.parametrize("role", ["worker", "lead", "administrator"])
def test_pending_self_cycle_allows_actual_stop_without_context_rewake(
        tmp_path, monkeypatch, capsys, role):
    from shantytown.cycle import Requests
    card, payload = world(tmp_path, role)
    turn(payload["transcript_path"], 990)
    requests = Requests(tmp_path)
    requests.request(card.name, "saved checkpoint")
    before = requests.path.read_bytes()
    class Reg:
        def get(self, _):
            return card
    def forbidden(*args, **kwargs):
        raise AssertionError("pending self-cycle must not gather or self-feed")
    monkeypatch.setattr("sys.stdin", io.StringIO(json.dumps(payload)))
    monkeypatch.setattr(stop_policy, "gather", forbidden)
    monkeypatch.setattr(stop_event, "_bd_json", forbidden)
    for _ in range(2):
        if role == "administrator":
            assert stop_policy.run(tmp_path, card.name, reg=Reg()) == 0
        else:
            assert stop_event._haul(Reg(), None, card.name, tmp_path) == 0
        assert capsys.readouterr().out == ""
    assert requests.path.read_bytes() == before


@pytest.mark.parametrize("kind", ["refused", "stale", "automatic", "other-agent"])
def test_nonserving_cycle_does_not_silence_hard_context_hint(
        tmp_path, monkeypatch, capsys, kind):
    from shantytown import cycle
    card, payload = world(tmp_path)
    turn(payload["transcript_path"], 990)
    requests = cycle.Requests(tmp_path)
    requests.request("someone-else" if kind == "other-agent" else card.name,
                     "checkpoint", auto=kind == "automatic")
    if kind == "refused":
        # A tree refusal names its tree; committing it is the agent's to do,
        # so it keeps blocking (aegis-zxor silences only path-less refusals).
        class Risk:
            path = "/w/quipu-wt/reader"
        requests.mark_refused(card.name, "tracked changes", [Risk()])
    if kind == "stale":
        monkeypatch.setattr(cycle.Requests, "age", lambda *_: cycle.stuck_after() + 1)
    monkeypatch.setattr("sys.stdin", io.StringIO(json.dumps(payload)))
    assert stop_policy.stop_advice(tmp_path, card)
    assert "HARD HANDOFF" in json.loads(capsys.readouterr().out)["reason"]


@pytest.mark.parametrize("bad", [{}, {"session_id": "session-one"},
                                 {"transcript_path": "x.jsonl"},
                                 {"session_id": "", "transcript_path": ""}])
def test_identityless_stop_keeps_the_bound_session_for_soft_cycle(tmp_path, capsys, bad):
    """aegis-zxor: a Stop whose payload lacks the session identity (empty or
    unreadable stdin) overwrote the bound identity with nulls, so every later
    soft self-cycle failed "incomplete hook session identity" (alpha, wu)."""
    from shantytown import soft_cycle
    card, payload = world(tmp_path)
    (tmp_path / "crew").mkdir(exist_ok=True)
    ch.session_start(tmp_path, card, payload)
    bound = json.loads((tmp_path / "context_budget/reader.json").read_text())
    ch.emit(tmp_path, card, bad)
    capsys.readouterr()
    row = json.loads((tmp_path / "context_budget/reader.json").read_text())
    assert row["payload"] == {k: payload[k] for k in ("session_id", "transcript_path")}
    assert row["at"] == bound["at"], "an identityless Stop proves nothing is current"
    assert soft_cycle.snapshot(tmp_path, card.name)["identity"]["session_id"] == "session-one"


# --- capacity by harness ------------------------------------------------------
# A mixed fleet: the fleet window is sized for one harness, another harness's
# model has a smaller one. Capacity follows the harness, policy follows the card.
MIXED = {"context_window": 1000, "context_threshold_pct": 65,
         "context_by_harness": {"codex": {"context_window": 400}},
         "context_by_role": {"lead": {"context_threshold_pct": 60},
                             "pinned": {"context_window": 900}},
         "context_by_agent": {"tuned": {"context_threshold_pct": 55},
                              "declared": {"context_window": 500}}}


def test_harness_window_ranks_below_declarations_and_above_fleet():
    limits = sb.parse(MIXED)
    assert limits.context_for("worker", "w", "codex").window == 400
    assert limits.context_for("worker", "w", "claude").window == 1000
    assert limits.context_for("worker", "w").window == 1000, "no harness: fleet window"
    lead = limits.context_for("lead", "l", "codex")
    assert (lead.window, lead.threshold_pct) == (400, 60), "role policy, harness capacity"
    tuned = limits.context_for("worker", "tuned", "codex")
    assert (tuned.window, tuned.threshold_pct) == (400, 55), "agent policy, harness capacity"
    assert limits.context_for("worker", "declared", "codex").window == 500
    assert limits.context_for("pinned", "p", "codex").window == 900
    # Unchanged contract for deployments that never declare a harness window.
    assert sb.parse({"context_window": 1000}).context_for("worker", "w", "codex") == sb.ContextLimits(1000, 50)


@pytest.mark.parametrize("harness", ["codex", "claude"])
def test_thresholds_only_agent_does_not_hide_the_role_window(harness):
    # An agent table was taken whole, so one that tuned only a threshold dropped
    # the role's declared window and read against the harness or fleet capacity.
    raw = {"context_window": 1000, "context_threshold_pct": 65,
           "context_by_harness": {"codex": {"context_window": 400},
                                  "claude": {"context_window": 800}},
           "context_by_role": {"pinned": {"context_window": 900, "context_threshold_pct": 60,
                                          "context_nudge_pct": 20}},
           "context_by_agent": {"tuned": {"context_threshold_pct": 55},
                                "declared": {"context_window": 500}}}
    limits = sb.parse(raw)
    tuned = limits.context_for("pinned", "tuned", harness)
    assert tuned.window == 900, "the role's explicit window outranks the harness"
    # Policy is still the agent table over the fleet; the role lends only capacity.
    assert (tuned.threshold_pct, tuned.hard_pct, tuned.nudge_pct) == (55, 75, None)
    assert limits.context_for("pinned", "tuned").window == 900, "no harness resolved"
    declared = limits.context_for("pinned", "declared", harness)
    assert (declared.window, declared.threshold_pct) == (500, 65), "the agent's window wins"
    # Without a fleet window there is nothing to inherit, and the role still counts.
    del raw["context_window"], raw["context_by_harness"]
    assert sb.parse(raw).context_for("pinned", "tuned", harness).window == 900


@pytest.mark.parametrize("harness,capacity", [("codex", 400), ("claude", 800)])
def test_removing_window_declarations_falls_through_in_order(harness, capacity):
    raw = {"context_window": 1000,
           "context_by_harness": {"codex": {"context_window": 400},
                                  "claude": {"context_window": 800}},
           "context_by_role": {"pinned": {"context_window": 900, "context_threshold_pct": 60}},
           "context_by_agent": {"a": {"context_window": 500, "context_threshold_pct": 55}}}
    def read():
        got = sb.parse(raw).context_for("pinned", "a", harness)
        return got.window, got.threshold_pct
    assert read() == (500, 55)
    del raw["context_by_agent"]["a"]["context_window"]
    assert read() == (900, 55)
    del raw["context_by_role"]["pinned"]["context_window"]
    assert read() == (capacity, 55)
    del raw["context_by_harness"][harness]
    assert read() == (1000, 55), "the other harness's window is never borrowed"
    del raw["context_window"]
    assert read() == (None, 55), "native transcript capacity decides"
    # Restoring one declaration restores its rank, whatever was removed below it.
    raw["context_by_role"]["pinned"]["context_window"] = 900
    assert read() == (900, 55)


@pytest.mark.parametrize("table", ["context_by_harness.codex", "context_by_harness.claude",
                                   "context_by_role.worker", "context_by_agent.reader"])
def test_emptied_override_table_is_refused_out_loud(tmp_path, table):
    # Deleting a table's only key leaves the header behind. That must name the
    # table, never read as an override that quietly does nothing.
    card, _ = world(tmp_path, extra=f"[session_budget.{table}]\n")
    limits, error = ch.policy(tmp_path, card)
    assert error and table in error
    assert limits == sb.ContextLimits(), "a refused config lends no capacity"


@pytest.mark.parametrize("harness", ["codex", "claude"])
def test_hook_policy_uses_role_window_under_a_thresholds_only_agent(tmp_path, harness):
    world(tmp_path, extra=(
        '[session_budget.context_by_harness.codex]\ncontext_window = 400\n'
        '[session_budget.context_by_harness.claude]\ncontext_window = 800\n'
        '[session_budget.context_by_role.worker]\ncontext_window = 900\n'
        '[session_budget.context_by_agent.reader]\ncontext_threshold_pct = 55\n'))
    card = Agent(name="reader", role="worker", pane="p", harness=harness)
    limits, error = ch.policy(tmp_path, card)
    assert error is None
    assert (limits.window, limits.threshold_pct) == (900, 55)


def test_harness_window_alone_arms_coverage_without_inventing_capacity():
    limits = sb.parse({"context_by_harness": {"codex": {"context_window": 400}}})
    assert limits.context_for("worker", "w", "codex") == sb.ContextLimits(400, 50)
    assert limits.context_for("worker", "w", "claude") == sb.ContextLimits(), "never borrowed"


@pytest.mark.parametrize("value", [
    [], {"codex": 400}, {"codex": {}}, {"codex": {"context_window": 0}},
    {"codex": {"context_window": True}}, {"codex": {"context_window": "400"}},
    {"codex": {"context_window": 400, "context_threshold_pct": 60}},
])
def test_invalid_harness_window_fails_loud(value):
    with pytest.raises(sb.BudgetError):
        sb.parse({"context_by_harness": value})


@pytest.mark.parametrize("card_harness,fleet,expected", [
    ("codex", "", 400),                                   # the card names it
    (None, '[harness]\ndefault = "codex"\n', 400),        # launched by fleet default
    (None, '[harness]\ndefault = "codex"\n[harness.by_role]\nworker = "claude"\n', 1000),
    ("claude", '[harness]\ndefault = "codex"\n', 1000),    # the card wins
])
def test_hook_policy_resolves_the_cards_harness(tmp_path, capsys, card_harness, fleet, expected):
    card, payload = world(tmp_path, extra='[session_budget.context_by_harness.codex]\ncontext_window = 400\n')
    (tmp_path / "shantytown.toml").write_text(fleet + (tmp_path / "shantytown.toml").read_text())
    card = Agent(name="reader", role="worker", pane="p", harness=card_harness)
    assert ch.policy(tmp_path, card)[0].window == expected
    assert ch.emit(tmp_path, card, payload)
    reason = json.loads(capsys.readouterr().out)["reason"]
    # 700 tokens: over a 400 window, 70% of 1000 (the 70% threshold).
    assert ("EXCEEDS" in reason) == (expected == 400)


def test_unresolvable_harness_keeps_the_hint(tmp_path, monkeypatch):
    card, _ = world(tmp_path, extra='[session_budget.context_by_harness.codex]\ncontext_window = 400\n')
    from shantytown import harness
    def broken(*args, **kwargs):
        raise harness.UnknownHarness("unresolvable")
    monkeypatch.setattr(harness, "name_for", broken)
    assert ch.policy(tmp_path, card)[0].window == 1000


@pytest.mark.parametrize("tokens", [700, 750])
def test_bound_haul_guard(tmp_path, monkeypatch, capsys, tokens):
    from shantytown import ephemeral
    card, payload = world(tmp_path)
    turn(payload["transcript_path"], tokens)
    monkeypatch.setattr(ephemeral, "is_ephemeral_name", lambda *_: True)
    monkeypatch.setattr(ephemeral, "read", lambda *_: {"bound_haul": {"started": True}})
    assert ch.emit(tmp_path, card, payload)
    message = json.loads(capsys.readouterr().out)["reason"]
    assert "st haul handoff --reason context" in message and "agent cycle" not in message
    assert ("HARD HANDOFF" in message) == (tokens == 750)


def test_bound_haul_tool_feedback(tmp_path, monkeypatch, capsys):
    from shantytown import ephemeral, files
    card, payload = world(tmp_path)
    name = "eph-task-abcdef"
    monkeypatch.setattr(files.FilesRegistry, "get", lambda *_: card)
    monkeypatch.setattr(ephemeral, "read", lambda *_: {"bound_haul": {"started": True}})
    assert ch.tool_feedback(tmp_path, name, dict(payload, hook_event_name="PostToolUse"))
    text = json.loads(capsys.readouterr().out)["hookSpecificOutput"]["additionalContext"]
    assert "st haul handoff" in text and "agent cycle" not in text
