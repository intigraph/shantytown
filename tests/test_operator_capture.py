"""aegis-za4f.20: st captures every operator message verbatim, exactly once."""
import json
from pathlib import Path
from datetime import datetime, timedelta, timezone

import pytest

from shantytown import operator_capture as oc
from shantytown import runtime
from shantytown.quipu_auth import CredentialRefused

AT = datetime(2026, 11, 27, 4, 45, 12, 345000, tzinfo=timezone.utc)
TEXT = 'Ya good idea! Do that for auto directives / St is the right place fkr it too "quoted"\n\\ ünïcode'
ONTO = "https://example.org/ontology/"
SEED = "demo-seed.1"   # any seed id; a real-looking one trips the secret scanner


@pytest.fixture(autouse=True)
def _private_home(monkeypatch, tmp_path):
    monkeypatch.setenv("HOME", str(tmp_path / "home"))


class Writer:
    def __init__(self, fail=0):
        self.calls, self.fail = [], fail

    def __call__(self, record, statement):
        if self.fail:
            self.fail -= 1
            raise OSError("quipu down")
        self.calls.append((record.key, statement))


def capture(root, writer, text=TEXT, at=AT, channel="inbox"):
    return oc.capture(root, text, recipient="sattler", session="sess-1",
                      channel=channel, received_at=at, writer=writer)


@pytest.mark.parametrize("failure", [OSError("profile unavailable"),
    oc.CaptureRefused("unserved vocabulary"), CredentialRefused("writes disabled")])
def test_failed_writer_setup_is_once_per_drain(tmp_path, monkeypatch, failure):
    pending = []
    for index in range(5):
        record = oc.capture(tmp_path, f"instruction {index}", recipient="admin",
                            session="test", channel="pane-prompt", received_at=AT,
                            deliver=False)
        record.directive = True
        record.tracked_by = [SEED]
        oc._save(tmp_path, record)
        pending.append(record)
    current = oc.capture(tmp_path, "already delivered", recipient="admin",
                         session="test", channel="pane-prompt", received_at=AT,
                         writer=Writer())
    before = {r.key: oc._path(tmp_path, r.key).read_bytes() for r in pending + [current]}
    attempts = []

    def setup(root):
        attempts.append(root)
        raise failure

    monkeypatch.setattr(oc, "_default_writer", setup)
    done, failed = oc.flush(tmp_path)
    assert len(attempts) == 1
    assert done == 0 and len(failed) == len(pending)
    for record in pending:
        assert any(record.key + " message:" in detail for detail in failed)
        assert oc.load(tmp_path, record.key).owed() == ["message", "directive", "tracked:" + SEED]
    assert {k: oc._path(tmp_path, k).read_bytes() for k in before} == before

    writer = Writer()
    monkeypatch.setattr(oc, "_default_writer", lambda root: writer)
    assert oc.flush(tmp_path) == (15, [])
    assert all(not oc.load(tmp_path, r.key).owed() for r in pending)
    assert oc.flush(tmp_path) == (0, [])


def test_one_message_one_node_verbatim_with_real_utc(tmp_path):
    w = Writer()
    record = capture(tmp_path, w)
    assert w.calls == [(record.key, "message")]
    assert record.text == TEXT
    assert record.received_at == "2026-11-27T04:45:12Z"
    assert (record.recipient, record.session, record.channel) == ("sattler", "sess-1", "inbox")
    assert not record.directive and record.owed() == []
    ttl = oc.turtle(ONTO, record, "message")
    assert "a:OperatorMessage" in ttl and "a:Directive" not in ttl
    assert f'a:receivedAt "2026-11-27T04:45:12Z"^^xsd:dateTime' in ttl
    assert "a:recipient a:sattler" in ttl and 'a:sourceKind "operator-verbatim"' in ttl
    # The literal round-trips to the exact text: verbatim, not paraphrased.
    comment = ttl.split("rdfs:comment ", 1)[1].split(" ;\n", 1)[0]
    assert json.loads(comment) == TEXT


def test_redelivery_writes_nothing(tmp_path):
    w = Writer()
    first = capture(tmp_path, w)
    assert capture(tmp_path, w) is None
    assert w.calls == [(first.key, "message")]
    assert len(oc.records(tmp_path)) == 1


def test_redelivery_with_a_later_clock_writes_nothing(tmp_path):
    """Keying on the capture instant alone deduped only within one second."""
    w = Writer()
    first = capture(tmp_path, w)
    for later in (timedelta(seconds=1), timedelta(minutes=5), oc.REDELIVERY_WINDOW):
        assert capture(tmp_path, w, at=AT + later) is None, later
    assert w.calls == [(first.key, "message")]
    assert len(oc.records(tmp_path)) == 1


def test_same_text_after_the_window_is_a_new_message(tmp_path):
    w = Writer()
    capture(tmp_path, w)
    capture(tmp_path, w, at=AT + oc.REDELIVERY_WINDOW + timedelta(seconds=1))
    assert len(oc.records(tmp_path)) == 2


def test_same_text_to_another_recipient_is_a_new_message(tmp_path):
    w = Writer()
    capture(tmp_path, w)
    oc.capture(tmp_path, TEXT, recipient="ellie", session="sess-1",
               channel="inbox", received_at=AT + timedelta(seconds=5), writer=w)
    assert sorted(r.recipient for r in oc.records(tmp_path)) == ["ellie", "sattler"]


@pytest.mark.parametrize("later", [timedelta(0), timedelta(seconds=0.4), timedelta(seconds=3)])
def test_a_repeated_pane_prompt_is_two_records(tmp_path, later):
    """A prompt hook is never redelivered: "go" typed twice was typed twice."""
    w, env = Writer(), {"SHANTY_AGENT": "sattler"}
    for when in (AT, AT + later):
        assert oc.hook(tmp_path, json.dumps({"prompt": "go", "session_id": "s1"}),
                       env=env, now=when, writer=w) is not None
    found = oc.records(tmp_path)
    assert [r.text for r in found] == ["go", "go"]
    assert len({r.key for r in found}) == 2 and len(w.calls) == 2


def test_hook_without_an_agent_identity_still_spools(tmp_path, capsys):
    record = oc.hook(tmp_path, json.dumps({"prompt": TEXT}), env={}, now=AT, writer=Writer())
    assert record.text == TEXT and record.recipient == ""
    assert "a:recipient" not in oc.turtle(ONTO, record, "message")
    assert "UNKNOWN" in capsys.readouterr().err


def test_a_corrupt_spool_record_is_skipped_and_reported_unknown(tmp_path, monkeypatch, capsys):
    from shantytown.cli import CANNOT_TELL
    good = capture(tmp_path, Writer())
    bad = oc.spool_dir(tmp_path) / "om-20261127T000000Z-0000000000000000.json"
    bad.write_text("{not json")
    (oc.spool_dir(tmp_path) / "om-20261127T000001Z-0000000000000001.json").write_text('{"x": 1}')
    seen = []
    assert [r.key for r in oc.records(tmp_path, seen)] == [good.key] and len(seen) == 2
    assert any("UNKNOWN (2)" in line for line in oc.notices(tmp_path, now=AT))
    monkeypatch.setattr(oc, "_default_writer", lambda root: Writer())
    assert _directive(tmp_path, "list") == 0
    assert "UNKNOWN" in capsys.readouterr().out
    assert _directive(tmp_path, "flush") == CANNOT_TELL     # cannot vouch for the corrupt one
    assert bad.exists()                                      # never deleted


@pytest.mark.parametrize("name", ["aegis-x1.", "x.", "-x", "X1"])
def test_a_name_that_would_break_turtle_is_refused(tmp_path, name):
    record = capture(tmp_path, Writer())
    with pytest.raises(oc.CaptureRefused):
        oc.track(tmp_path, record.key, name, writer=Writer())
    with pytest.raises(oc.CaptureRefused):
        oc.capture(tmp_path, "other text", recipient=name, session="", channel="inbox",
                   received_at=AT)
    assert oc.load(tmp_path, record.key).tracked_by == []


def test_flush_keeps_a_mark_that_lands_while_it_writes(tmp_path):
    """flush used to save the copy it loaded, overwriting directive=True."""
    record = capture(tmp_path, Writer(fail=1))
    marked = []

    def writer(rec, statement):
        if not marked:   # the administrator marks while the node write is in flight
            marked.append(oc._update(tmp_path, rec.key, lambda r: setattr(r, "directive", True)))

    oc.flush(tmp_path, writer=writer)
    after = oc.load(tmp_path, record.key)
    assert after.directive and after.written == ["message"]
    assert after.owed() == ["directive"]


def test_quipu_failure_spools_and_retries_idempotently(tmp_path):
    w = Writer(fail=1)
    record = capture(tmp_path, w)
    assert record.owed() == ["message"] and w.calls == []
    assert oc.records(tmp_path)[0].text == TEXT          # never lost
    assert any("SPOOLED" in line for line in oc.notices(tmp_path, now=AT))
    done, failed = oc.flush(tmp_path, writer=w)
    assert (done, failed) == (1, [])
    assert oc.flush(tmp_path, writer=w) == (0, [])        # retry again: no rewrite
    assert w.calls == [(record.key, "message")]


def test_failed_node_write_holds_back_the_link(tmp_path):
    w = Writer(fail=1)
    record = capture(tmp_path, w)
    w.fail = 5
    oc.track(tmp_path, record.key, SEED, writer=w)
    assert oc.load(tmp_path, record.key).owed() == ["message", "directive", f"tracked:{SEED}"]
    assert w.calls == []


def test_seed_link_writes_directive_and_tracked_by(tmp_path):
    w = Writer()
    record = capture(tmp_path, w)
    linked = oc.track(tmp_path, f"{ONTO}{record.key}", SEED, writer=w)
    assert linked.directive and linked.tracked_by == [SEED]
    assert w.calls[1:] == [(record.key, "directive"), (record.key, f"tracked:{SEED}")]
    # The work item is a full IRI: Quipu's SPARQL parser rejects a prefixed name
    # whose local part has dots, and the read-back reuses this exact pattern.
    emitted = oc.turtle(ONTO, linked, f"tracked:{SEED}")
    assert f"q:aboutWorkItem <{ONTO}{SEED}> ." in emitted and f"a:{SEED}" not in emitted
    oc.track(tmp_path, record.key, SEED, writer=w)
    assert len(w.calls) == 3                               # relinking is not a second edge


def test_untracked_directive_raises_notice_only_after_window(tmp_path, monkeypatch):
    # 7, not the default 30: a test at the default cannot see the knob ignored.
    monkeypatch.setenv(oc.TRACK_MINUTES_KEY, "7")
    assert oc.TRACK_MINUTES != 7
    w = Writer()
    record = capture(tmp_path, w)
    assert any("TO REVIEW" in line for line in oc.notices(tmp_path, now=AT))
    oc.mark(tmp_path, record.key, writer=w)
    assert not any("UNTRACKED" in l for l in oc.notices(tmp_path, now=AT + timedelta(minutes=6)))
    late = oc.notices(tmp_path, now=AT + timedelta(minutes=8))
    assert any("UNTRACKED DIRECTIVES (1)" in l for l in late)
    assert any(record.key in l for l in late)
    oc.track(tmp_path, record.key, "aegis-x1", writer=w)
    assert oc.notices(tmp_path, now=AT + timedelta(days=1)) == []


@pytest.mark.parametrize("minutes", [7, 45])
def test_directive_rdf_deadline_matches_notice_boundary(tmp_path, monkeypatch, minutes):
    import rdflib
    from shantytown import quipu

    class Registry:
        onto = ONTO

        def __init__(self):
            self.graph = rdflib.Graph()

        def _query(self, query):
            return [{str(k): str(v) for k, v in row.asdict().items()}
                    for row in self.graph.query(query)]

        def _knot(self, turtle):
            self.graph.parse(data=turtle, format="turtle")

    registry = Registry()
    monkeypatch.setenv(oc.TRACK_MINUTES_KEY, str(minutes))
    monkeypatch.setattr(quipu, "QuipuRegistry", lambda **kw: registry)
    monkeypatch.setattr(oc, "_shape", lambda registry, name=None: {
        "classes": [ONTO + "OperatorMessage", oc.QUECHUA + "Directive"],
        "turtle": (f"@prefix q: <{oc.QUECHUA}> . "
                   "q:Directive q:verbatimText q:traceabilityDueAt . q:aboutWorkItem ."),
    })
    record = capture(tmp_path, Writer())
    oc.mark(tmp_path, record.key)
    due = registry.graph.value(rdflib.URIRef(ONTO + record.key),
                               rdflib.URIRef(oc.QUECHUA + "traceabilityDueAt")).toPython()
    assert due == AT.replace(microsecond=0) + timedelta(minutes=minutes)
    assert not any("UNTRACKED" in line for line in oc.notices(
        tmp_path, now=due - timedelta(seconds=1)))
    assert any("UNTRACKED DIRECTIVES (1)" in line
               for line in oc.notices(tmp_path, now=due))


def test_hook_captures_operator_and_skips_st_deliveries(tmp_path):
    w = Writer()
    env = {"SHANTY_AGENT": "sattler"}
    got = oc.hook(tmp_path, json.dumps({"prompt": TEXT, "session_id": "s9"}),
                  env=env, now=AT, writer=w)
    assert got.session == "s9" and got.text == TEXT
    for crew in ("[from ellie] please record this", "[from st startup] You are x"):
        assert oc.hook(tmp_path, json.dumps({"prompt": crew}), env=env, now=AT, writer=w) is None
    assert len(oc.records(tmp_path)) == 1


def test_an_invalid_recipient_name_is_refused(tmp_path):
    with pytest.raises(oc.CaptureRefused):
        oc.capture(tmp_path, TEXT, recipient="Not A Name", session="", channel="inbox",
                   received_at=AT)


def test_hook_is_administrator_only():
    assert runtime.operator_capture_hooks("worker", "/r") == []
    hooks = runtime.operator_capture_hooks("administrator", "/r")
    assert "shantytown.operator_capture" in hooks[0]["hooks"][0]["command"]
    prompt = runtime.claude_settings_for_role("administrator", "/r")["hooks"]["UserPromptSubmit"]
    assert any("operator_capture" in h["command"] for g in prompt for h in g["hooks"])


def test_hook_spools_and_hands_the_write_to_a_detached_flush(tmp_path, monkeypatch):
    """The prompt must not wait on Quipu: no writer runs inside the hook."""
    inline = Writer()
    monkeypatch.setattr(oc, "_default_writer", lambda root: inline)
    spawned = []
    got = oc.hook(tmp_path, json.dumps({"prompt": TEXT}), env={"SHANTY_AGENT": "sattler"},
                  now=AT, spawn=lambda root, key: spawned.append(key))
    assert spawned == [got.key] and inline.calls == []
    assert oc.load(tmp_path, got.key).owed() == ["message"]


def test_detached_flush_entry_point_delivers_one_record(tmp_path, monkeypatch):
    record = capture(tmp_path, Writer(fail=1))
    w = Writer()
    monkeypatch.setattr(oc, "_default_writer", lambda root: w)
    assert oc.main(["--root", str(tmp_path), "--flush", record.key]) == 0
    assert w.calls == [(record.key, "message")]
    assert oc.load(tmp_path, record.key).owed() == []


# --- the CLI wiring: deleting any of these call sites must fail a test -------

class _NoPanes:
    def exists(self, pane):
        return False


def _cli_store(tmp_path, **card):
    crew = tmp_path / "crew"
    crew.mkdir(parents=True, exist_ok=True)
    # A pane name nothing runs: the routine send ends "pane is not there".
    (crew / "dearing.json").write_text(json.dumps(
        {"role": "lead", "reports_to": "sattler", "pane": "st-test-no-such-pane", **card}))
    return tmp_path


def _inbox(monkeypatch, root, *, operator, sender="operator-a"):
    from shantytown import cli
    monkeypatch.setattr(cli, "_panes", lambda a: _NoPanes())
    spawned = []
    monkeypatch.setattr(oc, "spawn_flush", lambda r, key: spawned.append(key))
    monkeypatch.delenv("TMUX_PANE", raising=False)
    monkeypatch.setenv("SHANTY_AGENT", sender)
    if operator:
        monkeypatch.setenv(oc.OPERATOR_KEY, operator)
    rc = cli.main(["--root", str(root), "inbox", "dearing", "ship", "it"])
    return rc, spawned


def test_st_inbox_from_the_operator_is_captured_and_flushed_detached(tmp_path, monkeypatch):
    root = _cli_store(tmp_path)
    rc, spawned = _inbox(monkeypatch, root, operator="operator-a")
    found = oc.records(root)
    assert [(r.text, r.recipient, r.channel) for r in found] == [("ship it", "dearing", "inbox")]
    assert spawned == [found[0].key]
    assert rc != 0          # the pane is absent; capture still happened first


@pytest.mark.parametrize("operator", [None, "someone-else"])
def test_st_inbox_without_a_matching_operator_captures_nothing(tmp_path, monkeypatch, operator):
    root = _cli_store(tmp_path)
    _inbox(monkeypatch, root, operator=operator)
    assert not oc.spool_dir(root).exists() or oc.records(root) == []


def test_st_inbox_relayed_off_host_is_captured_by_the_far_side_only(tmp_path, monkeypatch):
    root = _cli_store(tmp_path, host="far-host")
    monkeypatch.setenv("SHANTY_HOST", "this-host")
    _inbox(monkeypatch, root, operator="operator-a")
    assert not oc.spool_dir(root).exists() or oc.records(root) == []


def _directive(tmp_path, *argv):
    from shantytown import cli
    return cli.main(["--root", str(tmp_path), "work", "directive", *argv])


def test_st_work_directive_exit_codes(tmp_path, monkeypatch, capsys):
    from shantytown.cli import CANNOT_TELL, OK, REFUSED
    record = capture(tmp_path, Writer())
    assert _directive(tmp_path, "list") == OK
    assert record.key in capsys.readouterr().out
    assert _directive(tmp_path, "mark") == REFUSED                 # missing key
    assert _directive(tmp_path, "mark", "om-nope") == REFUSED      # not a key
    assert _directive(tmp_path, "track", record.key, "bad.") == REFUSED
    monkeypatch.setattr(oc, "_default_writer", lambda root: Writer(fail=99))
    assert _directive(tmp_path, "mark", record.key) == CANNOT_TELL  # spooled, owed
    assert oc.load(tmp_path, record.key).directive
    assert _directive(tmp_path, "flush") == CANNOT_TELL
    w = Writer()
    monkeypatch.setattr(oc, "_default_writer", lambda root: w)
    assert _directive(tmp_path, "flush") == OK
    assert w.calls == [(record.key, "directive")]
    assert _directive(tmp_path, "track", record.key, SEED) == OK
    assert oc.load(tmp_path, record.key).tracked_by == [SEED]


def test_st_task_directive_links_the_new_seed(tmp_path, monkeypatch, capsys):
    from shantytown import cli
    record = capture(tmp_path, Writer())
    w = Writer()
    monkeypatch.setattr(oc, "_default_writer", lambda root: w)
    rc = cli.main(["--root", str(tmp_path), "task", "record the directive",
                   "--directive", record.key])
    out = capsys.readouterr()
    linked = oc.load(tmp_path, record.key)
    assert linked.directive and len(linked.tracked_by) == 1, (rc, out)
    seed = linked.tracked_by[0]
    assert seed in out.out and w.calls[-1] == (record.key, f"tracked:{seed}")


def test_st_task_directive_refuses_an_unlinkable_ref_before_creating(tmp_path, monkeypatch, capsys):
    from shantytown import cli
    created = []
    monkeypatch.setattr(cli, "_tracker", lambda a: created.append(1) or (_ for _ in ()).throw(AssertionError))
    rc = cli.main(["--root", str(tmp_path), "task", "x",
                   "--directive", "https://example.org/ontology/operator-directive-hand-minted"])
    assert rc == cli.REFUSED and not created
    assert "not an operator message key" in capsys.readouterr().err


def test_st_task_directive_link_refused_after_create_exits_refused(tmp_path, monkeypatch):
    from shantytown import cli
    record = capture(tmp_path, Writer())
    monkeypatch.setattr(oc, "track", lambda *a, **k: (_ for _ in ()).throw(oc.CaptureRefused("no")))
    rc = cli.main(["--root", str(tmp_path), "task", "x", "--directive", record.key])
    assert rc == cli.REFUSED


def test_st_task_directive_link_still_owed_exits_cannot_tell(tmp_path, monkeypatch):
    from shantytown import cli
    record = capture(tmp_path, Writer())
    monkeypatch.setattr(oc, "_default_writer", lambda root: Writer(fail=99))
    rc = cli.main(["--root", str(tmp_path), "task", "x", "--directive", record.key])
    assert rc == cli.CANNOT_TELL
    assert oc.load(tmp_path, record.key).tracked_by


# --- third review of #764 ------------------------------------------------------

def test_an_env_only_operator_sender_is_claimed_not_verbatim(tmp_path, monkeypatch):
    """`SHANTY_AGENT=<operator> st inbox ...` from any agent shell must not mint
    the vocabulary real operator directives carry."""
    root = _cli_store(tmp_path)
    _inbox(monkeypatch, root, operator="operator-a")
    (record,) = oc.records(root)
    assert record.source_kind == oc.CLAIMED_KIND
    ttl = oc.turtle(ONTO, record, "message")
    assert 'a:sourceKind "operator-claimed"' in ttl and "operator-verbatim" not in ttl


def test_an_authenticated_operator_sender_is_verbatim(tmp_path, monkeypatch):
    from shantytown import actor_identity
    monkeypatch.setattr(actor_identity, "authenticated_actor", lambda **k: "operator-a")
    root = _cli_store(tmp_path)
    _inbox(monkeypatch, root, operator="operator-a")
    (record,) = oc.records(root)
    assert record.source_kind == oc.SOURCE_KIND
    assert 'a:sourceKind "operator-verbatim"' in oc.turtle(ONTO, record, "message")


def test_an_unknown_source_kind_is_refused(tmp_path):
    with pytest.raises(oc.CaptureRefused):
        oc.capture(tmp_path, TEXT, recipient="sattler", session="", channel="inbox",
                   received_at=AT, source_kind="operator-ish")


def test_dismiss_clears_the_review_notice_and_keeps_the_node(tmp_path, capsys):
    from shantytown.cli import OK, REFUSED
    w = Writer()
    first = capture(tmp_path, w)
    second = capture(tmp_path, w, text="go", channel="pane-prompt")
    assert any("TO REVIEW (2)" in line for line in oc.notices(tmp_path, now=AT))
    assert _directive(tmp_path, "dismiss", second.key) == OK
    assert any("TO REVIEW (1)" in line for line in oc.notices(tmp_path, now=AT))
    assert _directive(tmp_path, "dismiss", first.key) == OK
    assert not any("TO REVIEW" in line for line in oc.notices(tmp_path, now=AT))
    assert len(oc.records(tmp_path)) == 2                 # nothing deleted
    assert w.calls == [(first.key, "message"), (second.key, "message")]  # no retraction
    assert _directive(tmp_path, "dismiss") == REFUSED     # missing key
    # Marking a dismissed message makes it a Directive again, and a Directive
    # cannot be dismissed by a review keystroke.
    oc.mark(tmp_path, first.key, writer=w)
    assert not oc.load(tmp_path, first.key).dismissed
    assert _directive(tmp_path, "dismiss", first.key) == REFUSED
    assert oc.load(tmp_path, first.key).directive


def test_a_secret_in_a_prompt_is_masked_in_the_graph_and_kept_in_the_spool(tmp_path):
    token = "gh" + "p_" + "Q7" * 18          # assembled so the repo scanner sees no token
    text = f"use this: {token} for the push"
    record = capture(tmp_path, Writer(), text=text, channel="pane-prompt")
    assert oc.load(tmp_path, record.key).text == text      # raw, in the 0700 spool
    ttl = oc.turtle(ONTO, record, "message")
    assert token not in ttl and "[REDACTED]" in ttl and "a:textRedacted true" in ttl
    plain = oc.turtle(ONTO, capture(tmp_path, Writer()), "message")
    assert "a:textRedacted" not in plain


def test_a_folded_inbox_resend_keeps_its_receive_time(tmp_path):
    w = Writer()
    first = capture(tmp_path, w)
    assert capture(tmp_path, w, at=AT + timedelta(minutes=3)) is None
    assert oc.load(tmp_path, first.key).redelivered_at == ["2026-11-27T04:48:12Z"]
    assert w.calls == [(first.key, "message")]


def test_a_relayed_off_host_send_is_captured_by_the_far_side(tmp_path, monkeypatch):
    """Run the far host's `st inbox` exactly as the relay composes it."""
    import shlex
    import subprocess
    from shantytown import actor_identity, cli
    near, far = tmp_path / "near", tmp_path / "far"
    _cli_store(near, host="far-host")
    _cli_store(far)
    (near / "shantytown.toml").write_text(
        f'[host]\nname="this-host"\n[host.peers.far-host]\nssh="user@example.test"\nroot="{far}"\n')
    monkeypatch.setattr(actor_identity, "POLICY_PATH", tmp_path / "no-identity-policy.json")
    remote = []

    def ssh(argv, **kw):
        words = shlex.split(argv[-1])
        env = dict(w.split("=", 1) for w in words[:words.index("st")])
        argv_st = words[words.index("st") + 1:]
        remote.append(argv_st)
        monkeypatch.setenv("SHANTY_AGENT", env["SHANTY_AGENT"])
        monkeypatch.delenv("SHANTY_HOST", raising=False)
        rc = cli.main(argv_st)
        return subprocess.CompletedProcess(argv, rc, "", "")

    monkeypatch.setattr(subprocess, "run", ssh)
    monkeypatch.setenv("SHANTY_HOST", "this-host")
    _inbox(monkeypatch, near, operator="operator-a")
    assert remote, "the send did not relay"
    assert not oc.spool_dir(near).exists() or oc.records(near) == []
    (record,) = oc.records(far)
    assert (record.text, record.recipient, record.channel) == ("ship it", "dearing", "inbox")
    assert record.source_kind == oc.CLAIMED_KIND     # carried by $SHANTY_AGENT only


# --- fourth review of #764 -----------------------------------------------------

def test_st_task_directive_refuses_a_well_formed_key_not_in_the_spool(tmp_path, monkeypatch, capsys):
    """A well-formed om- key that was never captured here must be refused before
    the seed is created, not after (the orphan-seed state)."""
    from shantytown import cli
    real = capture(tmp_path, Writer())
    missing = real.key[:-1] + ("0" if real.key[-1] != "0" else "1")
    created = []
    monkeypatch.setattr(cli, "_tracker", lambda a: created.append(1) or (_ for _ in ()).throw(AssertionError))
    rc = cli.main(["--root", str(tmp_path), "task", "x", "--directive", missing])
    assert rc == cli.REFUSED and not created
    assert "no captured operator message" in capsys.readouterr().err


def test_hook_with_a_malformed_agent_name_still_spools(tmp_path, capsys):
    record = oc.hook(tmp_path, json.dumps({"prompt": TEXT}), env={"SHANTY_AGENT": "Not An Agent"},
                     now=AT, writer=Writer())
    assert record.text == TEXT and record.recipient == ""
    assert [r.text for r in oc.records(tmp_path)] == [TEXT]
    assert "UNKNOWN" in capsys.readouterr().err


def test_a_record_with_a_malformed_receive_time_is_reported_unknown(tmp_path):
    good = capture(tmp_path, Writer())
    bad = oc.load(tmp_path, good.key)
    bad.key = "om-20261127T000000Z-0000000000000000"
    bad.received_at = "yesterday"
    oc._save(tmp_path, bad)
    lines = oc.notices(tmp_path, now=AT)
    assert any("UNKNOWN (1)" in line and bad.key in line for line in lines)
    assert any("TO REVIEW (1)" in line for line in lines)


@pytest.fixture(autouse=True)
def _dataset_queries_never_fetch_remote_graphs(monkeypatch):
    import rdflib.plugins.sparql
    monkeypatch.setattr(rdflib.plugins.sparql, "SPARQL_LOAD_GRAPHS", False)


class DirectiveRegistry:
    onto = ONTO
    iri = ONTO + "mem/directive/crew/pr-landing/20261129T055417Z"

    def __init__(self, fault=None):
        self.fault, self.writes = fault, []

    def _query(self, query):
        if "aboutWorkItem" in query:
            return [] if self.fault == "readback" else [{"directive": self.iri}]
        if self.fault == "absent": return []
        if self.fault == "ambiguous":
            return [{"directive": self.iri}, {"directive": self.iri.replace("055417", "055418")}]
        if 'STRSTARTS' not in query and f'"{self.iri}"' not in query:
            return []
        return [{"directive": self.iri}]

    def _knot(self, turtle, *, graph=None):
        if self.fault == "refused": raise RuntimeError("SHACL refused")
        self.writes.append(turtle)


@pytest.mark.parametrize("ref", [DirectiveRegistry.iri, DirectiveRegistry.iri.rsplit("/", 1)[0],
                                "mem/directive/crew/pr-landing", "a:mem/directive/crew/pr-landing"])
def test_track_existing_directive_iri_or_natural_key(tmp_path, ref):
    registry = DirectiveRegistry()
    result = oc.track(tmp_path, ref, SEED, registry=registry)
    assert result.key == registry.iri and result.tracked_by == [SEED] and not result.owed()
    assert registry.writes == [f"<{registry.iri}> <{oc.QUECHUA}aboutWorkItem> <{ONTO}{SEED}> ."]
    assert not oc.records(tmp_path)  # no fabricated OperatorMessage or local capture


@pytest.mark.parametrize("fault", ["absent", "ambiguous", "refused", "readback"])
def test_track_existing_directive_requires_typed_unique_resolution_and_readback(tmp_path, fault):
    registry = DirectiveRegistry(fault)
    with pytest.raises(oc.CaptureRefused):
        oc.track(tmp_path, registry.iri.rsplit("/", 1)[0], SEED, registry=registry)
    if fault in ("absent", "ambiguous", "refused"):
        assert registry.writes == []


def test_existing_directive_track_queries_real_typed_graph_and_cli_readback(tmp_path, monkeypatch, capsys):
    import rdflib
    from shantytown import cli, quipu

    class Registry:
        onto = ONTO
        def __init__(self):
            self.graph = rdflib.Dataset(default_union=False)
            self.graph.parse(data=f"<{DirectiveRegistry.iri}> a <{ONTO}Directive> .", format="turtle")
        def _query(self, query):
            return [{str(k): str(v) for k, v in row.asdict().items()}
                    for row in self.graph.query(query)]
        def _knot(self, turtle, *, graph=None):
            (self.graph.graph(rdflib.URIRef(graph)) if graph else self.graph.default_context).parse(data=turtle, format="turtle")

    registry = Registry()
    monkeypatch.setattr(quipu, "QuipuRegistry", lambda **kw: registry)
    ref = DirectiveRegistry.iri.rsplit("/", 1)[0]
    assert cli.main(["--root", str(tmp_path), "work", "directive", "track", ref, SEED]) == cli.OK
    assert f"trackedBy {SEED}" in capsys.readouterr().out
    assert (rdflib.URIRef(DirectiveRegistry.iri), rdflib.URIRef(oc.QUECHUA + "aboutWorkItem"),
            rdflib.URIRef(ONTO + SEED)) in registry.graph
    # An identically named untyped node must never gain trackedBy.
    registry.graph.remove((rdflib.URIRef(DirectiveRegistry.iri), rdflib.RDF.type, None))
    with pytest.raises(oc.CaptureRefused, match="absent"):
        oc.track(tmp_path, ref, "another-seed", registry=registry)


def test_track_existing_directive_refuses_truncated_graph_read(tmp_path):
    registry = DirectiveRegistry()
    registry._last_query_truncated = True
    with pytest.raises(oc.CaptureRefused, match="truncated"):
        oc.track(tmp_path, registry.iri, SEED, registry=registry)
    assert not registry.writes


@pytest.mark.parametrize("plane_ns", ["https://camayoc.local/plane/", "https://memory.example/planes/"])
def test_track_directive_in_declared_memory_plane(tmp_path, monkeypatch, plane_ns):
    """Match cy recall's dataset, and keep the link in the declaring plane."""
    import rdflib
    monkeypatch.setenv("CAMAYOC_PLANE_NS", plane_ns)
    plane = plane_ns + "crew/declared"

    class Registry:
        onto = ONTO
        def __init__(self):
            self.dataset = rdflib.Dataset(default_union=False)
            self.dataset.graph(rdflib.URIRef(plane)).parse(
                data=f"<{DirectiveRegistry.iri}> a <{ONTO}Directive> .", format="turtle")
            self.writes = []
        def _query(self, query):
            return [{str(k): str(v) for k, v in row.asdict().items()}
                    for row in self.dataset.query(query)]
        def _knot(self, turtle, *, graph=None):
            self.writes.append(graph)
            target = self.dataset.graph(rdflib.URIRef(graph)) if graph else self.dataset.default_context
            target.parse(data=turtle, format="turtle")

    registry = Registry()
    for ref in (DirectiveRegistry.iri, DirectiveRegistry.iri.rsplit("/", 1)[0]):
        assert oc.track(tmp_path, ref, SEED, registry=registry).key == DirectiveRegistry.iri
    assert registry.writes == [plane, plane]
    assert len(registry.dataset.default_context) == 0


@pytest.mark.parametrize("graph", ["https://camayoc.local/plane/crew/inferred", "urn:test:scratch"])
def test_track_does_not_promote_untrusted_graph_directives(tmp_path, graph):
    import rdflib
    class Registry:
        onto = ONTO
        def __init__(self):
            self.dataset = rdflib.Dataset(default_union=False)
            self.dataset.graph(rdflib.URIRef(graph)).parse(
                data=f"<{DirectiveRegistry.iri}> a <{ONTO}Directive> .", format="turtle")
            self.writes = []
        def _query(self, query):
            return [{str(k): str(v) for k, v in row.asdict().items()}
                    for row in self.dataset.query(query)]
        def _knot(self, *args, **kwargs):
            self.writes.append(args)
    registry = Registry()
    with pytest.raises(oc.CaptureRefused, match="absent"):
        oc.track(tmp_path, DirectiveRegistry.iri, SEED, registry=registry)
    assert not registry.writes


def test_declared_plane_transport_error_never_falls_back_to_root_write(tmp_path):
    class Registry(DirectiveRegistry):
        def _query(self, query):
            if " FROM " in query:
                raise RuntimeError("declared plane unreadable")
            return super()._query(query)
    registry = Registry()
    with pytest.raises(oc.CaptureRefused, match="unreadable"):
        oc.track(tmp_path, registry.iri, SEED, registry=registry)
    assert not registry.writes


MACHINE_TEXTS = [
    'GH CI state change. FAILED(1): example\n(gh-ci-watch: transitions only. Triage and delegate.) ... [ci:0123456789abcdef]',
    '<task-notification>\n<status>completed</status>\n</task-notification>',
    '<system-reminder>result</system-reminder>',
    '<local-command-stdout>result</local-command-stdout>',
    '<local-command-stderr>result</local-command-stderr>',
    '[st spawn queue] completed',
    'NEW: example CVE-2026-12345 HIGH libcrypto3; example CVE-2026-12346 HIGH busybox. aegis-example: fixes/CVSS in bead. 33 UNKNOWN coverage checks; raw 117549 candidates. [cve:0123456789abcdef]',

    'GH CI state change. RECOVERED(1): example (gh-ci-watch: transitions only. Triage and delegate.)',
    'NEW: example CVE-2026-12345 HIGH libcrypto3 vulnerable demo aegis-example',
]


@pytest.mark.parametrize('text', MACHINE_TEXTS)
def test_machine_envelopes_are_retained_but_never_written(tmp_path, text):
    writer = Writer()
    record = oc.hook(tmp_path, json.dumps({'prompt': text}),
                     env={'SHANTY_AGENT': 'sattler'}, now=AT, writer=writer)
    assert record.text == text and record.source_kind == oc.MACHINE_KIND
    assert record.received_at == '2026-11-27T04:45:12Z'
    assert record.owed() == [] and writer.calls == []
    assert oc.flush(tmp_path, writer=writer) == (0, [])
    assert not any('TO REVIEW' in line for line in oc.notices(tmp_path, now=AT))
    assert any('MACHINE NOTICES (1)' in line for line in oc.notices(tmp_path, now=AT))
    for action in (lambda: oc.mark(tmp_path, record.key, writer=writer),
                   lambda: oc.track(tmp_path, record.key, SEED, writer=writer)):
        with pytest.raises(oc.CaptureRefused, match='machine notice'):
            action()
    with pytest.raises(oc.CaptureRefused):
        oc.turtle(ONTO, record, 'message')


@pytest.mark.parametrize('text', [TEXT, 'Please investigate CVE-2026-12345 HIGH',
    'GH CI state change. please investigate',
    'Please inspect <task-notification> and <system-reminder> tags',
    'Quote: <local-command-stdout>result</local-command-stdout>',
    'GH CI state change. gh-ci-watch: quoted\nplease investigate',
    'NEW: example CVE-2026-12345 HIGH libcrypto3 please investigate'])
def test_classifier_requires_the_complete_known_envelope(tmp_path, text):
    record = oc.hook(tmp_path, json.dumps({'prompt': text}),
                     env={'SHANTY_AGENT': 'sattler'}, now=AT, writer=Writer())
    assert record.source_kind == oc.SOURCE_KIND and record.text == text


def test_reclassification_is_dry_run_and_preserves_confirmed_records(tmp_path, capsys):
    from shantytown import cli
    keys = []
    for index, (directive, tracked) in enumerate([(False, False), (True, False), (False, True)]):
        record = oc.capture(tmp_path, MACHINE_TEXTS[0], recipient='sattler', session='s',
                            channel='inbox', received_at=AT + timedelta(minutes=index * 20), writer=Writer())
        record.channel = 'pane-prompt'
        record.directive = directive
        record.tracked_by = [SEED] if tracked else []
        oc._save(tmp_path, record)
        keys.append(record.key)
    before = {p.name: p.read_bytes() for p in oc.spool_dir(tmp_path).glob('*.json')}
    assert cli.main(['--root', str(tmp_path), 'work', 'directive', 'reclassify']) == cli.OK
    assert keys[0] in capsys.readouterr().out
    assert {p.name: p.read_bytes() for p in oc.spool_dir(tmp_path).glob('*.json')} == before
    assert cli.main(['--root', str(tmp_path), 'work', 'directive', 'reclassify', '--apply']) == cli.OK
    assert oc.load(tmp_path, keys[0]).source_kind == oc.MACHINE_KIND
    for key in keys[1:]:
        assert oc._path(tmp_path, key).read_bytes() == before[key + '.json']
    assert oc.load(tmp_path, keys[0]).written == ['message']  # no graph retraction
    assert oc.reclassify(tmp_path, apply=True) == []


@pytest.fixture
def capture_registry(monkeypatch):
    import rdflib
    from shantytown import quipu
    class Registry:
        onto = ONTO
        def __init__(self):
            self.graph = rdflib.Graph()
            self.writes = []
        def _query(self, query):
            return [{str(k): str(v) for k, v in row.asdict().items()}
                    for row in self.graph.query(query)]
        def _knot(self, turtle):
            self.writes.append(turtle)
            self.graph.parse(data=turtle, format='turtle')
    registry = Registry()
    monkeypatch.setattr(quipu, 'QuipuRegistry', lambda **kw: registry)
    return registry


def test_missing_directive_profile_isolated_and_alerted(tmp_path, monkeypatch, capture_registry):
    import rdflib
    from urllib.error import HTTPError
    from shantytown import quipu_auth

    registry = capture_registry
    registry.server = "https://example.org"
    registry.timeout = 1
    monkeypatch.setattr(quipu_auth, "write_headers", lambda server: {})
    calls = []

    def serve(req, timeout):
        from io import BytesIO
        name = json.loads(req.data).get("name")
        calls.append(name)
        if name is None:
            return BytesIO(json.dumps({"classes": [ONTO + "OperatorMessage"]}).encode())
        raise HTTPError(req.full_url, 400, "missing", {}, None)

    monkeypatch.setattr("urllib.request.urlopen", serve)
    for index in range(20):
        record = oc.capture(tmp_path, f"instruction {index}", recipient="admin",
                            session="test", channel="pane-prompt", received_at=AT,
                            deliver=False)
        record.directive = True
        oc._save(tmp_path, record)
    initial = oc.notices(tmp_path, now=AT)
    done, failures = oc.flush(tmp_path)
    assert done == len(failures) == 20
    assert "40 statements" in " ".join(initial)
    assert calls == [None, "quechua-capture-directive"]
    assert all("directive:" in f and "quechua-capture-directive" in f and "HTTP 400" in f
               for f in failures)
    for record in oc.records(tmp_path):
        assert record.owed() == ["directive"]
        subject = rdflib.URIRef(ONTO + record.key)
        assert (subject, rdflib.RDF.type, rdflib.URIRef(ONTO + "OperatorMessage")) in registry.graph
        assert (subject, rdflib.RDFS.comment, rdflib.Literal(record.text)) in registry.graph
    boundary = AT.replace(microsecond=0) + timedelta(minutes=30)
    assert "CAPTURE ALERT" not in " ".join(oc.notices(tmp_path, now=boundary))
    late = boundary + timedelta(seconds=1)
    assert "CAPTURE ALERT (20 statements" in " ".join(oc.notices(tmp_path, now=late))
    assert oc.flush(tmp_path, writer=Writer()) == (20, [])
    assert "CAPTURE ALERT" not in " ".join(oc.notices(tmp_path, now=late))


@pytest.mark.parametrize(("missing", "owed"), [
    ("quechua-capture-directive", "directive"),
    ("quechua-capture-workitem", "tracked:" + SEED),
])
def test_missing_profile_only_holds_its_statement(tmp_path, monkeypatch, capture_registry, missing, owed):
    def shape(registry, name=None):
        if name is None:
            return {"classes": [ONTO + "OperatorMessage", oc.QUECHUA + "Directive"]}
        if name == missing:
            raise oc.CaptureRefused("HTTP 400")
        return {"turtle": f"@prefix q: <{oc.QUECHUA}> . q:Directive q:verbatimText "
                          "q:traceabilityDueAt ; q:aboutWorkItem q:WorkItem ."}

    monkeypatch.setattr(oc, "_shape", shape)
    record = oc.capture(tmp_path, TEXT, recipient="admin", session="s", channel="inbox",
                        received_at=AT, deliver=False)
    record.directive = True
    record.tracked_by = [SEED]
    oc._save(tmp_path, record)
    done, failures = oc.flush(tmp_path)
    assert done == 2 and len(failures) == 1 and missing in failures[0]
    assert oc.load(tmp_path, record.key).owed() == [owed]


def test_public_directive_writer_checks_vocabulary_and_exact_readback(tmp_path, monkeypatch, capture_registry):
    import rdflib
    registry = capture_registry
    def shape(registry, name=None):
        if name is None:
            return {'classes': [ONTO + 'OperatorMessage', oc.QUECHUA + 'Directive']}
        return {'turtle': f'@prefix q: <{oc.QUECHUA}> . q:Directive q:verbatimText q:traceabilityDueAt ; q:aboutWorkItem q:WorkItem .'}
    monkeypatch.setattr(oc, '_shape', shape)
    record = oc.capture(tmp_path, TEXT, recipient='sattler', session='s', channel='inbox', received_at=AT)
    linked = oc.track(tmp_path, record.key, SEED)
    assert not linked.owed(), oc.flush(tmp_path)
    subject = rdflib.URIRef(ONTO + record.key)
    assert (subject, rdflib.RDF.type, rdflib.URIRef(oc.QUECHUA + 'Directive')) in registry.graph
    assert (subject, rdflib.URIRef(oc.QUECHUA + 'verbatimText'), rdflib.Literal(TEXT)) in registry.graph
    assert (subject, rdflib.URIRef(oc.QUECHUA + 'aboutWorkItem'), rdflib.URIRef(ONTO + SEED)) in registry.graph
    assert not list(registry.graph.triples((subject, rdflib.URIRef(ONTO + 'trackedBy'), None)))
    # A lying write acknowledgement cannot clear the spool's debt.
    registry._knot = lambda ttl: None
    other = oc.capture(tmp_path, 'another instruction', recipient='sattler', session='s',
                       channel='pane-prompt', received_at=AT)
    assert other.owed() == ['message']
    monkeypatch.setattr(oc, '_shape', lambda *a: {'classes': []})
    pending = oc.mark(tmp_path, other.key)
    assert pending.owed() == ['message', 'directive']
    assert 'unserved' in oc.flush(tmp_path)[1][0]


@pytest.mark.parametrize('target', ['ROOT', 'https://example.org/capture'])
def test_capture_audit_proposes_exact_corrections_without_writes(tmp_path, target):
    import rdflib
    from shantytown.operator_capture_audit import audit
    record = oc.capture(tmp_path, MACHINE_TEXTS[0], recipient='admin', session='test',
                        channel='inbox', received_at=AT, writer=Writer())
    record.channel = 'pane-prompt'
    oc._save(tmp_path, record)
    before = oc._path(tmp_path, record.key).read_bytes()
    result = audit(tmp_path, ontology=ONTO, graph=target)
    assert result['counts_by_reason'] == {'gh-ci-watch': 1}
    assert result['records'][0]['current_type'] == 'OperatorMessage'
    assert result['records'][0]['current_source_kind'] == oc.SOURCE_KIND
    dataset = rdflib.Dataset()
    graph = dataset.default_graph if target == 'ROOT' else dataset.graph(rdflib.URIRef(target))
    graph.parse(data=oc.turtle(ONTO, record, 'message'), format='turtle')
    subject = rdflib.URIRef(ONTO + record.key)
    dataset.update(result['governed_write_proposal']['payload'])
    assert (subject, rdflib.RDF.type, rdflib.URIRef(ONTO + 'OperatorMessage')) not in graph
    assert (subject, rdflib.URIRef(ONTO + 'sourceKind'), rdflib.Literal(oc.MACHINE_KIND)) in graph
    assert list(graph.objects(subject, rdflib.RDFS.comment))
    after = set(graph)
    dataset.update(result['governed_write_proposal']['payload'])
    assert set(graph) == after
    assert oc._path(tmp_path, record.key).read_bytes() == before
    record.directive = True
    oc._save(tmp_path, record)
    assert audit(tmp_path, ontology=ONTO, graph='https://example.org/capture')['records'] == []


def test_capture_audit_refuses_missing_or_corrupt_spool(tmp_path):
    from shantytown.operator_capture_audit import audit
    with pytest.raises(oc.CaptureRefused, match='unavailable'):
        audit(tmp_path, ontology=ONTO, graph='https://example.org/capture')
    oc.spool_dir(tmp_path).mkdir()
    (oc.spool_dir(tmp_path) / 'om-broken.json').write_text('{')
    with pytest.raises(oc.CaptureRefused, match='unreadable'):
        audit(tmp_path, ontology=ONTO, graph='https://example.org/capture')


def test_ephemeral_relay_is_machine_and_hook_already_excludes_attribution(tmp_path):
    text = '[from st ephemeral result] completed'
    assert oc.machine_notice(text)
    assert oc.hook(tmp_path, json.dumps({'prompt': text}), now=AT, writer=Writer()) is None
    record = oc.capture(tmp_path, text, recipient='admin', session='test',
                        channel='pane-prompt', received_at=AT, writer=Writer())
    assert record.source_kind == oc.MACHINE_KIND
    assert record.owed() == []


@pytest.mark.parametrize("harness", ["claude", "codex"])
@pytest.mark.parametrize("role, override, enabled", [
    ("administrator", None, True), ("worker", None, False),
    ("worker", True, True), ("administrator", False, False),
])
def test_per_agent_capture_settings(tmp_path, harness, role, override, enabled):
    from shantytown.runtime import settings_for_role
    if override is not None:
        (tmp_path / "shantytown.toml").write_text(
            f'[agents.operator-pane]\noperator_capture = {str(override).lower()}\n')
    settings = settings_for_role(role, root=tmp_path, harness_name=harness,
                                 agent="operator-pane")
    commands = [h["command"] for g in settings["hooks"]["UserPromptSubmit"] for h in g["hooks"]]
    assert any("shantytown.operator_capture" in command for command in commands) is enabled
    # One agent's explicit override cannot affect another pane of the same role.
    assert bool(runtime.operator_capture_hooks(role, tmp_path, "another-pane")) is (role == "administrator")


@pytest.mark.parametrize("harness", ["claude", "codex"])
@pytest.mark.parametrize("role", ["worker", "administrator"])
def test_unreadable_capture_configuration_keeps_role_default(tmp_path, harness, role):
    from shantytown.runtime import settings_for_role
    (tmp_path / "shantytown.toml").write_text("[broken")
    settings = settings_for_role(role, root=tmp_path, harness_name=harness,
                                 agent="operator-pane")
    commands = [h["command"] for g in settings["hooks"]["UserPromptSubmit"]
                for h in g["hooks"]]
    assert any("shantytown.operator_capture" in c for c in commands) is (role == "administrator")


@pytest.mark.parametrize("harness", ["claude", "codex"])
def test_peer_store_materializes_capture_for_selected_agent(tmp_path, harness):
    from shantytown import cli
    from shantytown.protocols import Agent
    import tomllib
    peer = tmp_path / "peer-store"
    peer.mkdir()
    (peer / "shantytown.toml").write_text(
        '[host]\nname = "peer"\n[agents.operator-pane]\noperator_capture = true\n')
    cli._emit_role_settings(peer, {"worker"}, harness_name=harness)
    card = Agent(name="operator-pane", role="worker", harness=harness)
    path = Path(cli._default_settings(peer, [card])(card))
    text = path.read_text()
    data = json.loads(text) if harness == "claude" else tomllib.loads(text)
    commands = [h["command"] for g in data["hooks"]["UserPromptSubmit"] for h in g["hooks"]]
    command = next(c for c in commands if "shantytown.operator_capture" in c)
    assert str(peer.resolve()) in command
    assert "agent-operator-pane" in str(path)
    # Explicitly disabling must remove the owned hook from an existing artifact.
    (peer / "shantytown.toml").write_text('[agents.operator-pane]\noperator_capture = false\n')
    path = Path(cli._default_settings(peer, [card])(card))
    assert "shantytown.operator_capture" not in path.read_text()
    (peer / "shantytown.toml").write_text('[agents.operator-pane]\noperator_capture = true\n')
    cli._default_settings(peer, [card])(card)
    (peer / "shantytown.toml").write_text('')
    path = Path(cli._default_settings(peer, [card])(card))
    assert "shantytown.operator_capture" not in path.read_text()


@pytest.mark.parametrize("value", ['"true"', '1', '[]'])
def test_capture_configuration_refuses_non_boolean(tmp_path, value):
    from shantytown.config import load, ConfigError
    (tmp_path / "shantytown.toml").write_text(f'[agents.operator-pane]\noperator_capture = {value}\n')
    with pytest.raises(ConfigError, match="must be boolean"):
        load(tmp_path)


@pytest.fixture
def knot_sessions(monkeypatch):
    import io
    import rdflib
    from shantytown import quipu_auth
    from shantytown.quipu import QuipuRegistry

    for key in ("QUIPU_SESSION", "CLAUDECODE", "CODEX_HOME", "CLAUDE_SESSION_ID",
                "CLAUDE_CODE_SESSION_ID", "CODEX_THREAD_ID", "CODEX_SESSION_ID"):
        monkeypatch.delenv(key, raising=False)
    monkeypatch.setenv("QUIPU_HARNESS", "claude")
    monkeypatch.setenv("QUIPU_SERVER", "https://fixture.invalid")
    monkeypatch.setenv("SHANTY_ONTO_NS", ONTO)
    monkeypatch.setenv("SHANTY_AGENT", "admin")
    monkeypatch.setattr(quipu_auth, "status", lambda server: "ready")
    monkeypatch.setattr(quipu_auth, "token", lambda: "fixture-only")
    graph = rdflib.Graph()
    sessions = {}

    def query(self, query):
        return [{"subject": str(row.subject)} for row in graph.query(query)]

    def shape(registry, name=None):
        return {"classes": [registry.onto + "OperatorMessage", oc.QUECHUA + "Directive"],
                "turtle": f"<{oc.QUECHUA}> q:Directive q:verbatimText q:traceabilityDueAt q:aboutWorkItem"}

    def send(req, **kwargs):
        assert req.full_url == "https://fixture.invalid/knot"
        assert req.get_header("X-quipu-client") == "st-operator-capture"
        ttl = json.loads(req.data)["turtle"]
        triples = rdflib.Graph().parse(data=ttl, format="turtle")
        for triple in triples:
            graph.add(triple)
        key = str(next(triples.subjects())).removeprefix(ONTO)
        sessions.setdefault(key, []).append(req.get_header("X-quipu-session"))
        return io.BytesIO(b'{"conforms": true}')

    monkeypatch.setattr(QuipuRegistry, "_query", query)
    monkeypatch.setattr(oc, "_shape", shape)
    monkeypatch.setattr("urllib.request.urlopen", send)
    return sessions


@pytest.mark.parametrize("harness", ["claude", "codex"])
def test_hook_knot_sessions(tmp_path, monkeypatch, knot_sessions, harness):
    from shantytown.quipu_provenance import headers

    monkeypatch.setenv("QUIPU_HARNESS", harness)
    first = oc.hook(tmp_path, json.dumps({"prompt": "first", "session_id": "one"}),
                    now=AT, writer=oc._default_writer(tmp_path))
    assert knot_sessions == {first.key: ["one"]}
    monkeypatch.setenv("QUIPU_SESSION", "unrelated")
    pending = []
    for prompt, session in [("second", "two"), ("third", "three"), ("unknown", None)]:
        oc.hook(tmp_path, json.dumps({"prompt": prompt, "session_id": session}),
                now=AT, spawn=lambda root, key: pending.append(key))
    assert oc.flush(tmp_path) == (3, [])
    assert [knot_sessions[key] for key in pending] == [["two"], ["three"], [None]]
    assert not oc.track(tmp_path, first.key, SEED).owed()
    assert knot_sessions[first.key] == ["one"] * 3
    assert headers()["X-Quipu-Session"] == "unrelated"


def test_hook_knot_sessions_mismatched_harness(tmp_path, monkeypatch, knot_sessions):
    record = oc.hook(tmp_path, json.dumps({"prompt": "first", "session_id": "one"}),
                     now=AT, spawn=lambda *_: None)
    monkeypatch.setenv("QUIPU_HARNESS", "codex")
    monkeypatch.setenv("CODEX_THREAD_ID", "other")
    monkeypatch.setenv("CLAUDE_SESSION_ID", "inherited")
    second = oc.hook(tmp_path, json.dumps({"prompt": "second"}), now=AT, spawn=lambda *_: None)
    assert oc.flush(tmp_path) == (2, [])
    assert knot_sessions == {record.key: [None], second.key: [None]}


def test_unverified_hook_sessions_stay_partial(tmp_path, monkeypatch, knot_sessions):
    monkeypatch.setenv("QUIPU_SESSION", "other")
    legacy = oc.capture(tmp_path, "legacy", recipient="admin", session="old",
                        channel="pane-prompt", received_at=AT, deliver=False)
    malformed = oc.hook(tmp_path, json.dumps({"prompt": "bad", "session_id": ["invalid"]}),
                        now=AT, spawn=lambda *_: None)
    monkeypatch.delenv("QUIPU_HARNESS")
    unknown = oc.hook(tmp_path, json.dumps({"prompt": "unknown", "session_id": "unknown"}),
                      now=AT, spawn=lambda *_: None)
    assert oc.flush(tmp_path) == (3, [])
    assert knot_sessions == {record.key: [None] for record in (legacy, malformed, unknown)}
