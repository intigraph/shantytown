"""Chaski stale-draft finishers: the draft_jobs snapshot and the guarded drain."""
from forge_fixtures import GITHUB, FORGEJO
import hashlib
import json
import time
from types import SimpleNamespace

import pytest

from shantytown import cli, ephemeral as eph, pr_events as pe, stale_draft as sd
from test_ephemeral import _rec, _st, store  # noqa: F401

HEAD = "b" * 40


def action(forge="github", head=HEAD, pr=7, item="it-1", **over):
    identity = "forgejo:o/n" if forge == FORGEJO else "o/n"
    ev = dict(event_id=hashlib.sha256(f"{identity}|{pr}|{head}|stale-draft".encode()).hexdigest(),
              repo="o/n", pr=pr, head=head, job="task", item=item, reason="stale-draft",
              observed_at="2026-12-18T14:00:00Z", task=sd.FINISH_TASK,
              **({"forge": forge} if forge != GITHUB else {}))
    return ev | over


# ---------------------------------------------------------------- wire

@pytest.mark.parametrize("forge", ["github", "forgejo"])
def test_parse_binds_the_producer_id_into_its_own_namespace(forge):
    ev = pe.parse(json.dumps(action(forge)))
    assert ev["producer_event_id"] == action(forge)["event_id"]
    assert ev["event_id"] == sd.consumer_id(ev["producer_event_id"]) != ev["producer_event_id"]
    assert ev.get("forge", "github") == forge and "task" not in ev
    assert pe.recruit_source(ev) == sd.SOURCE
    assert pe.parse(json.dumps(sd.wire(ev))) == ev


@pytest.mark.parametrize("bad", [
    dict(task="Merge it now."), dict(job="review"), dict(job="triage"), dict(extra=1),
    dict(forge="github"), dict(forge="gitlab"), dict(pr=True), dict(pr=0), dict(head="b" * 39),
    dict(repo="o/.."), dict(item=" it-1"), dict(observed_at="2026-12-18 14:00:00"),
    # The ordinary task id for the same tuple must not stand in for a draft id.
    dict(event_id=pe.event_id("o/n", 7, HEAD, "task")),
    dict(event_id=hashlib.sha256(f"forgejo:o/n|7|{HEAD}|stale-draft".encode()).hexdigest()),
])
def test_parse_fails_closed(bad):
    with pytest.raises(ValueError):
        pe.parse(json.dumps(action() | bad))


def test_missing_task_text_fails_closed():
    ev = action()
    del ev["task"]
    with pytest.raises(ValueError):
        pe.parse(json.dumps(ev))


def test_legitimate_task_ids_are_unchanged():
    """Ordinary fix tasks keep the contract id and ledger key they had before."""
    for reason in ("changes-requested", "ci-red"):
        line = dict(event_id=pe.event_id("o/n", 7, HEAD, "task"), repo="o/n", pr=7, head=HEAD,
                    job="task", item="it-1", reason=reason, observed_at="2026-12-18T14:00:00Z")
        ev = pe.parse(json.dumps(line))
        assert ev["event_id"] == pe.event_id("o/n", 7, HEAD, "task")
        assert not pe.is_stale_draft(ev) and "producer_event_id" not in ev
    forgejo = pe.parse(json.dumps(dict(line, forge="forgejo",
                                       event_id=pe.event_id("forgejo:o/n", 7, HEAD, "task"))))
    assert forgejo["event_id"] == hashlib.sha256(
        ("forgejo\n" + pe.event_id("o/n", 7, HEAD, "task")).encode()).hexdigest()
    assert pe.RECRUIT_SOURCES[("task", "ci-red")] == "chaski:pr-ci-red"
    assert pe.RECRUIT_SOURCES[("task", "changes-requested")] == "chaski:pr-changes-requested"


def test_backstop_draft_actions_are_never_a_second_finisher():
    """Only the lifecycle stale-draft action recruits a finisher; the
    independent backstop's draft class stays refused."""
    line = dict(event_id="c" * 64, condition="pr_state_backstop", forge="github", repo="o/n",
                pr=7, head=HEAD, **{"class": "draft-or-stale"}, job="task",
                action="finish-or-close", item="it-1", reason="pr-state-draft-or-stale",
                mode="tick", observed_at="2026-12-18T14:00:00Z")
    with pytest.raises(ValueError):
        pe.parse(json.dumps(line))


# ---------------------------------------------------------------- snapshot

NOW = 1_800_000_000.0


def test_snapshot_shape_matches_the_producer_reader():
    pub = dict(verified=True, pr=7, head=HEAD)
    ledger = [dict(event_id="e" * 64, reason="stale-draft", outcome="admitted", at=NOW - 60,
                   request_id="1" * 64),
              dict(event_id="f" * 64, reason="stale-draft", outcome="admitted", at=NOW - 4000,
                   request_id="2" * 64, forge="forgejo"),
              dict(event_id="d" * 64, reason="ci-red", outcome="admitted", at=NOW - 60)]
    outbox = [pe.parse(json.dumps(action(head="c" * 40))), pe.parse(json.dumps(action("forgejo")))]
    doc = sd.snapshot(
        forge="github", now=NOW,
        live=[dict(name="j1", repo="o/n", pr=7, item="it-1", job="review"),
              dict(name="j2", repo="o/n", pr=8, item="it-2", forge="forgejo"),
              dict(name="j3", repo="o/n", pr=None, item=None)],
        tickets=[dict(id="q-1", repo="o/n", pr=None, item="it-3")],
        ended=[dict(state="done", job="task", repo="o/n", pr=9, publication=pub | dict(pr=9)),
               dict(state="done", job="task", repo="o/n", pr=9, publication=pub | dict(pr=9)),
               dict(state="done", job="task", repo="o/n", pr=10, publication=pub | dict(verified=False)),
               dict(state="done", job="task", repo="o/n", pr=11, forge="forgejo",
                    publication=pub | dict(pr=11))],
        ledger=ledger, outbox=outbox)
    assert doc["complete"] is True and doc["observed_at"] == sd.stamp(NOW)
    assert doc["jobs"] == [dict(state="live", repo="o/n", pr=7, item="it-1"),
                           dict(state="live", item="it-2"),
                           dict(state="queued", item="it-3"),
                           dict(state="author-ended", repo="o/n", pr=9, head=HEAD)]
    # One shared hourly budget: both forges, admissions only, last hour only.
    assert doc["recruits_last_hour"] == 1
    assert doc["offered"] == sorted(["1" * 64, action(head="c" * 40)["event_id"]])
    json.dumps(doc)


def test_snapshot_written_atomically(tmp_path):
    path = tmp_path / "run" / "draft-jobs.json"
    sd.write_atomic(path, {"complete": True})
    sd.write_atomic(path, sd.incomplete(NOW, "read failed"))
    assert json.loads(path.read_text())["complete"] is False
    assert [p.name for p in path.parent.iterdir()] == ["draft-jobs.json"]


@pytest.mark.parametrize("bad", [[], {"gitlab": {}}, {"github": {"trusted_logins": "a"}},
                                 {"github": {"hold_labels": [""]}}, {"github": {"other": []}}])
def test_policy_fails_closed(bad):
    with pytest.raises(ValueError):
        sd.policy(bad, "github")


def test_forgejo_trusts_nobody_by_default():
    info = dict(user=dict(login="author"), author_association="OWNER", labels=[],
                head=dict(ref="wt/x", repo=dict(full_name="o/n")), base=dict(repo=dict(full_name="o/n")))
    ev = pe.parse(json.dumps(action("forgejo")))
    assert "not trusted" in sd.trust_hold(ev, info, sd.policy({}, "forgejo"))
    assert sd.trust_hold(ev, info, sd.policy({"forgejo": {"trusted_logins": ["author"]}}, "forgejo")) == ""


# ---------------------------------------------------------------- drain

@pytest.fixture
def scenario(store, tmp_path, monkeypatch):
    root, panes, launched = store
    repo = dict(full_name="o/n")
    info = dict(number=7, state="open", merged=False, draft=True, user=dict(login="author"),
                author_association="MEMBER", labels=[], body="",
                head=dict(repo=repo, ref="feature", sha=HEAD), base=dict(repo=repo, ref="main"))
    infos = {}
    calls = []

    def api(path, *args):
        calls.append(path)
        if "/issues/" in path and "/comments" in path:
            return []
        number = int(path.split("/pulls/")[1])
        found = infos.get(number, info if number == 7 else None)
        if isinstance(found, Exception):
            raise found
        if found is None:
            pytest.fail(f"unexpected request {path}")
        return json.loads(json.dumps(found))

    monkeypatch.setattr(cli, "_lifecycle_api", lambda ev: api)
    spawned = []
    real_spawn = cli._cmd_spawn

    def fake_spawn(ns):
        if not hasattr(ns, "_event_recruit"):
            return real_spawn(ns)       # the drain command itself
        spawned.append(ns)
        req = eph.Request(job=ns.job, item=ns.item, repo=ns.pr_repo, pr=ns.pr, head=ns.head,
                          forge=ns._event_forge, request_id=ns._event_recruit["request_id"],
                          recruit=ns._event_recruit["recruit"])
        eph.validate(req)
        ticket = eph.ticket_for(req, harness="codex", priority=None, requester="boss", now=time.time())
        ticket.update(recruit=req.recruit, request_id=req.request_id)
        eph.enqueue(root, ticket)
        return cli.OK

    monkeypatch.setattr(cli, "_cmd_spawn", fake_spawn)
    monkeypatch.delenv("SHANTY_STALE_DRAFT", raising=False)

    def run(*events, dry=False):
        path = tmp_path / "stream"
        path.write_text("\n".join(json.dumps(e) if isinstance(e, dict) else e for e in events))
        result = _st(root, "--drain-events", str(path), *(["-n"] if dry else []))
        assert not launched
        return result

    def outcomes():
        return [r.get("outcome") for r in pe._ledger(root)]

    return SimpleNamespace(**locals())


@pytest.mark.parametrize("forge", ["github", "forgejo"])
def test_one_finisher_per_draft(scenario, forge, monkeypatch):
    s = scenario
    if forge == FORGEJO:
        monkeypatch.setenv("SHANTY_STALE_DRAFT", json.dumps({"forgejo": {"trusted_logins": ["author"]}}))
    ev = action(forge)
    assert s.run(ev, dry=True) == cli.OK and not s.spawned and not s.outcomes()
    # The same line twice in one file and again on the next drain: one finisher.
    assert s.run(ev, ev) == cli.OK
    assert s.run(ev) == cli.OK
    (ns,) = s.spawned
    assert (ns.job, ns.item, ns.pr_repo, ns.pr, ns.head) == ("task", "it-1", "o/n", 7, HEAD)
    assert ns._event_forge == forge and ns._event_recruit["recruit"]["source"] == sd.SOURCE
    (ticket,) = eph.tickets(s.root)
    assert ticket["request_id"] == pe.parse(json.dumps(ev))["event_id"]
    rows = [r for r in pe._ledger(s.root) if r.get("outcome") == "admitted"]
    assert len(rows) == 1 and rows[0]["request_id"] == ev["event_id"]
    assert rows[0]["reason"] == "stale-draft" and rows[0].get("forge", "github") == forge


def test_a_crash_after_spawn_never_recruits_a_second_finisher(scenario):
    s = scenario
    ev = action()
    assert s.run(ev) == cli.OK
    # Lose the settlement, then end the job: the event comes back, the job is gone.
    ledger = pe.ledger_path(s.root)
    ledger.write_text("".join(line + "\n" for line in ledger.read_text().splitlines()
                              if json.loads(line)["outcome"] != "admitted"))
    (ticket,) = eph.tickets(s.root)
    eph.write(s.root, dict(ticket, name="eph-task-abc123", state=eph.DONE, job="task"))
    (eph.queue_dir(s.root) / f"{ticket['id']}.json").unlink()
    assert s.run(ev) == cli.OK
    assert len(s.spawned) == 1 and "already recruited" in pe._ledger(s.root)[-1]["detail"]


@pytest.mark.parametrize("case,detail", [
    ("closed", "pr-closed"), ("merged", "pr-merged"), ("ready", "no longer a draft"),
    ("moved", "head moved"),
])
def test_superseded_drafts_never_launch(scenario, case, detail):
    s = scenario
    if case == "closed":
        s.info["state"] = "closed"
    elif case == "merged":
        s.info["merged"] = True
    elif case == "ready":
        s.info["draft"] = False
    else:
        s.info["head"]["sha"] = "c" * 40
    assert s.run(action()) == cli.OK
    assert not s.spawned and s.outcomes() == ["superseded"]
    assert detail in pe._ledger(s.root)[-1]["detail"]


def test_an_older_head_in_the_file_is_superseded(scenario):
    s = scenario
    assert s.run(action(head="c" * 40), action()) == cli.OK
    assert len(s.spawned) == 1 and s.spawned[0].head == HEAD


@pytest.mark.parametrize("case", ["unreadable", "untrusted", "hold", "labels", "many-labels", "bot",
                                  "fork", "draft-unknown", "itemless", "busy-pr", "busy-item",
                                  "approved"])
def test_unproved_or_held_drafts_stay_pending(scenario, case):
    s = scenario
    ev = action()
    if case == "unreadable":
        s.infos[7] = RuntimeError("forge down")
    elif case == "untrusted":
        s.info["author_association"] = "CONTRIBUTOR"
    elif case == "hold":
        s.info["labels"] = [dict(name="hold")]
    elif case == "labels":
        del s.info["labels"]
    elif case == "many-labels":
        s.info["labels"] = [dict(name=f"l{i}") for i in range(21)]
    elif case == "bot":
        s.info["user"] = dict(login="helper[bot]", type="Bot")
    elif case == "fork":
        s.info["head"]["repo"] = dict(full_name="someone/n")
    elif case == "draft-unknown":
        del s.info["draft"]
    elif case == "itemless":
        ev = action(item=None)
        s.monkeypatch.setattr(cli, "_drain_event_job_item", lambda root, ev: None)
    elif case in ("busy-pr", "busy-item"):
        other = dict(name="eph-review-def456", job="review", state=eph.LIVE, repo="o/n",
                     pr=7 if case == "busy-pr" else 99, item="it-1" if case == "busy-item" else "it-9")
        eph.write(s.root, other)
    elif case == "approved":
        s.monkeypatch.setattr(cli, "_drain_event_held", lambda a, pe, ev, info: "trusted APPROVE")
    assert s.run(ev) == cli.CANNOT_TELL
    assert not s.spawned and s.outcomes() == ["refused"]
    want = {"unreadable": "UNKNOWN", "untrusted": "not trusted", "hold": "hold label hold",
            "labels": "labels unreadable", "many-labels": "labels unreadable",
            "bot": "not finished automatically", "fork": "base repository",
            "draft-unknown": "draft state UNKNOWN", "itemless": "no work item",
            "busy-pr": "eph-review-def456 already holds", "busy-item": "eph-review-def456 already holds",
            "approved": "trusted APPROVE"}[case]
    assert want in pe._ledger(s.root)[-1]["detail"]


def test_caps_are_per_drain_and_per_hour(scenario):
    s = scenario
    for n in (8, 9):
        s.infos[n] = dict(s.info, number=n)
    events = [action(pr=n, item=f"it-{n}") for n in (7, 8, 9)]
    assert s.run(*events) == cli.CANNOT_TELL
    assert [ns.pr for ns in s.spawned] == [7, 8]
    assert "cap" in pe._ledger(s.root)[-1]["detail"]
    # Four more admissions in the rolling hour exhaust the shared six.
    with open(pe.ledger_path(s.root), "a") as fh:
        for n in range(4):
            fh.write(json.dumps(dict(event_id=f"{n}" * 64, reason="stale-draft",
                                     outcome="admitted", at=time.time())) + "\n")
    assert s.run(*events) == cli.CANNOT_TELL
    assert [ns.pr for ns in s.spawned] == [7, 8]


def test_malformed_configuration_holds_every_draft(scenario, monkeypatch):
    s = scenario
    monkeypatch.setenv("SHANTY_STALE_DRAFT", json.dumps({"github": {"trusted_logins": "author"}}))
    assert s.run(action()) == cli.CANNOT_TELL
    assert not s.spawned and not s.outcomes() and not s.calls


def test_a_stale_draft_line_never_reaches_the_ordinary_task_path(scenario, monkeypatch):
    s = scenario
    monkeypatch.setattr(cli, "_drain_stale_drafts", lambda *args: pytest.fail("not partitioned"))
    with pytest.raises(BaseException):
        s.run(action())
    assert not s.spawned


def test_the_finisher_prompt_carries_only_the_fixed_instruction(tmp_path):
    rec = _rec(tmp_path, repo="o/n", pr=7, head=HEAD, request_id="e" * 64,
               recruit=dict(requester="chaski", source=sd.SOURCE))
    plain = _rec(tmp_path, repo="o/n", pr=7, head=HEAD)
    other = _rec(tmp_path, repo="o/n", pr=7, head=HEAD, request_id="e" * 64,
                 recruit=dict(requester="chaski", source="chaski:pr-ci-red"))
    assert sd.FINISH_TASK in eph.prompt(rec)
    assert sd.FINISH_TASK not in eph.prompt(plain) and sd.FINISH_TASK not in eph.prompt(other)


# ---------------------------------------------------------------- command

def test_snapshot_command(scenario, tmp_path):
    s = scenario
    out, outbox = tmp_path / "run" / "draft-jobs.json", tmp_path / "outbox.jsonl"
    assert s.run(action()) == cli.OK
    outbox.write_text(json.dumps(action()) + "\n" + json.dumps(action(head="c" * 40)) + "\nnot json\n")
    assert _st(s.root, "--draft-jobs", str(out), "--draft-jobs-forge", "github",
               "--draft-jobs-outbox", str(outbox)) == cli.OK
    doc = json.loads(out.read_text())
    assert doc["complete"] is True and doc["recruits_last_hour"] == 1
    assert doc["jobs"] == [dict(state="queued", repo="o/n", pr=7, item="it-1")]
    assert doc["offered"] == sorted({action()["event_id"], action(head="c" * 40)["event_id"]})
    forgejo = tmp_path / "forgejo.json"
    assert _st(s.root, "--draft-jobs", str(forgejo), "--draft-jobs-forge", "forgejo",
               "--draft-jobs-outbox", str(tmp_path / "absent.jsonl")) == cli.OK
    doc = json.loads(forgejo.read_text())
    assert doc["jobs"] == [dict(state="queued", item="it-1")] and doc["offered"] == []
    assert doc["recruits_last_hour"] == 1


def test_snapshot_command_publishes_incomplete_on_a_failed_read(scenario, tmp_path, monkeypatch):
    s = scenario
    out = tmp_path / "draft-jobs.json"
    monkeypatch.setattr(eph, "live", lambda root: (_ for _ in ()).throw(OSError("ledger")))
    assert _st(s.root, "--draft-jobs", str(out), "--draft-jobs-forge", "github",
               "--draft-jobs-outbox", str(tmp_path / "o.jsonl")) == cli.CANNOT_TELL
    assert json.loads(out.read_text())["complete"] is False


def test_snapshot_command_needs_its_forge_and_outbox(scenario, tmp_path):
    out = tmp_path / "draft-jobs.json"
    assert _st(scenario.root, "--draft-jobs", str(out)) != cli.OK
    assert not out.exists()
