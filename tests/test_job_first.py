"""With an ephemeral pool, every injected text sends work to jobs, not to hands.

Before: standing crew read "Execute the plate item now; there is no one
downstream to hand it to" at every session start and after every compaction,
beside a pool built to take that item. Each text is tested with and without a
declared pool, so both the new advice and the unchanged old text can fail.
"""
from __future__ import annotations

import json
import re
import shlex

import pytest

from shantytown import (cli, config, feed_check, help_topics, job_first, notify,
                        session_anchor as sa, stop_event, stop_policy, workflow as wf)
from shantytown.dispatch import Dispatcher
from shantytown.events import StopEvent
from shantytown.files import FilesRegistry, FilesTracker
from shantytown.protocols import Agent, WorkItem
from shantytown.tmux import NullPanes
from shantytown.tracker_examples import TrackerExamples

OLD = "Execute the plate item now; there is no one downstream to hand it to."
NEW = "Turn your plate into ephemeral jobs, independent ones at the same time."
SPAWN = "st agent spawn --ephemeral --job task --item"
CREW = ("worker", "lead", "administrator", "keeper")
MANAGERS = ("lead", "administrator")
EXAMPLES = TrackerExamples(argv=("sd",))


def deployment(tmp_path, toml="[ephemeral]\nmax_agents = 3\n"):
    root = tmp_path / ".shanty"
    (root / "crew").mkdir(parents=True)
    if toml is not None:
        (root / "shantytown.toml").write_text(toml)
    return root


def card(role, name="ana"):
    return Agent(name, role, "boss", "p-" + name)


# --- which deployments have a pool --------------------------------------------

@pytest.mark.parametrize("toml,expected", [
    ("[ephemeral]\nmax_agents = 3\n", True),
    ("[ephemeral]\nlifetime_minutes = 30\n", True),   # declared, default size
    ("[ephemeral]\nmax_agents = 0\n", False),         # declared off
    ("[fleet]\nstood_down = false\n", False),         # the default is no declaration
    (None, False),
    ("[ephemeral]\nmax_agents = 'many'\n", False),    # unreadable: keep the old text
])
def test_a_pool_is_only_what_the_deployment_declared(tmp_path, toml, expected):
    assert job_first.pool(deployment(tmp_path, toml)) is expected


def test_no_root_is_no_pool():
    assert job_first.pool(None) is False


def test_declared_is_not_a_key_an_operator_can_set(tmp_path):
    with pytest.raises(config.ConfigError):
        config._ephemeral(tmp_path, {"declared": True})


# --- startup ------------------------------------------------------------------

@pytest.mark.parametrize("role", CREW)
def test_startup_first_line_per_role_with_and_without_a_pool(role):
    assert sa.startup_lines(role, False)[1].strip() == OLD
    lines = sa.startup_lines(role, False, pool=True)
    text = "\n".join(lines)
    assert lines[1].strip() == NEW
    assert OLD not in text and job_first.BY_HAND in text
    # Only a role that may spawn is given the command that spawns.
    assert (SPAWN in text) is (role in MANAGERS)
    assert ("ask your lead (`st inbox" in text) is (role not in MANAGERS)


def test_lead_and_administrator_lines_fit_the_pool():
    lead, admin = ("\n".join(sa.startup_lines(r, False, pool=True)) for r in MANAGERS)
    assert "start jobs for YOUR OWN plate first" in lead
    assert "feeding reports" not in lead
    assert "start jobs for the ready work" in admin
    assert "feed idle agents" not in admin
    assert "sweep YOUR OWN plate" in "\n".join(sa.startup_lines("lead", False))
    assert "feed idle agents first" in "\n".join(sa.startup_lines("administrator", False))


def test_a_stale_plate_is_verified_before_a_job_starts():
    lines = sa.startup_lines("lead", False, True, pool=True)
    assert lines[1].strip() == NEW
    assert "before you start a job for it" in lines[2]


@pytest.mark.parametrize("pool", [True, False])
def test_an_ephemeral_job_finishes_its_own_item(pool):
    text = "\n".join(sa.startup_lines("worker", False, pool=pool, ephemeral=True))
    assert job_first.OWN_ITEM in text
    assert OLD not in text and NEW not in text and "spawn" not in text


@pytest.mark.parametrize("agent,toml,first", [
    ("ana", "[ephemeral]\nmax_agents = 3\n", NEW),
    ("ana", None, OLD),
    ("eph-task-abc123", "[ephemeral]\nmax_agents = 3\n", job_first.OWN_ITEM),
])
def test_render_reads_the_deployment_and_the_session_identity(
        tmp_path, monkeypatch, agent, toml, first):
    monkeypatch.setattr(sa, "_run_anchor", lambda *a: (
        0, f"  You are {agent} — worker, reports to boss.\n\n  ON YOUR PLATE\n    ▶ x-1 t (open)\n"))
    out = sa.render(str(deployment(tmp_path, toml)), agent)
    assert out.split("  STARTUP\n    ")[1].splitlines()[0] == first


# --- the stop, haul, dispatch and tend texts ------------------------------------

def test_hint_is_empty_for_a_job_and_without_a_pool(tmp_path):
    root = deployment(tmp_path)
    assert SPAWN + " x-1" in job_first.hint(root, card("lead"), "x-1")
    assert "start a job for x-1" in job_first.hint(root, card("worker"), "x-1")
    assert job_first.hint(root, card("worker", "eph-task-abc123"), "x-1") == ""
    assert job_first.hint(deployment(tmp_path / "none", None), card("lead"), "x-1") == ""


@pytest.mark.parametrize("examples", [EXAMPLES, None])
def test_haul_texts_suggest_the_job_before_the_task_boundary(tmp_path, examples):
    jobs = job_first.hint(deployment(tmp_path), card("lead"), "x-1")
    for new, old in (
            (feed_check.haul_feed_message("x-1", "fix", 1, examples=examples, jobs=jobs),
             feed_check.haul_feed_message("x-1", "fix", 1, examples=examples)),
            (feed_check.haul_resume_message("x-1", "fix", examples=examples, jobs=jobs),
             feed_check.haul_resume_message("x-1", "fix", examples=examples))):
        assert "execute" not in new and "Continue it now" not in new
        assert new.index(SPAWN) < new.index("If you do it by hand: Before task work")
        assert SPAWN not in old and "by hand" not in old
        assert "execute" in old or "Continue it now" in old
    assert "Do not stop merely" not in new


def _drain_text(root, capsys, role="administrator"):
    (root / "crew" / "boss.json").write_text(json.dumps({"role": role, "pane": "p-boss"}))
    (root / "crew" / "ana.json").write_text(json.dumps(
        {"role": "worker", "reports_to": "boss", "pane": "p-ana"}))
    events = stop_event.FilesEvents(root / "events")
    events.persist(to="boss", frm="ana", reason=None, rose=False)
    panes = NullPanes(live={"p-boss", "p-ana"})
    stop_event._drain(events, "boss", FilesRegistry(root / "crew"), panes,
                      plate=lambda who: None, root=root)
    return json.loads(capsys.readouterr().out)["reason"]


@pytest.mark.parametrize("toml,new", [("[ephemeral]\nmax_agents = 3\n", True), (None, False)])
def test_a_drained_stop_reads_the_declared_pool(tmp_path, capsys, toml, new):
    text = _drain_text(deployment(tmp_path, toml), capsys)
    assert "ana stopped" in text                    # CONTROL: the stop was delivered
    assert (SPAWN in text) is new
    assert ("absorb / delegate / escalate" in text) is not new


def test_stop_event_header_with_and_without_a_pool():
    event = StopEvent(id="1", to="boss", frm="ana", reason=None, rose=False, ts=1.0,
                      item="x-1", item_status="in_progress")
    assert "absorb / delegate / escalate" in stop_event._compose_reason([event], {}, 2.0)
    text = stop_event._compose_reason([event], {}, 2.0, pool=True)
    assert SPAWN in text and "absorb" not in text


def test_prioritize_starts_a_job_instead_of_continuing_the_agent():
    def cands():
        return [wf.Candidate("ana", "worker", wf.AgentState.TURN_ENDED,
                             item=WorkItem("x-1", "t", "in_progress", "ana",
                                           labels=("repo:org/app",))),
                wf.Candidate("bo", "worker", wf.AgentState.IDLE)]
    old = wf.prioritize(cands()).render()
    assert "continue x-1 ana" in old and "assign work bo" in old and SPAWN not in old
    new = wf.prioritize(cands(), pool=True).render()
    assert "1. start a job for x-1, held by ana" in new
    assert "2. assign lane work bo" in new and SPAWN in new
    assert "continue x-1" not in new
    stopped = [wf.Candidate("ana", "worker", wf.AgentState.STOPPED)]
    assert SPAWN not in wf.prioritize(stopped, pool=True).render()


def _policy_texts(pool):
    base = dict(me="boss", role="administrator",
                pool=stop_policy.stop_pool.Pool(size=1, ordinary=1, p0=1) if pool else None)
    zero = stop_policy.decide(stop_policy.Inputs(
        free_feedable=["ana"], dispatchable=2, **base))
    p0 = stop_policy.decide(stop_policy.Inputs(
        p0_plate=[stop_policy.P0Item("x-1", "t", "boss")],
        capacity=stop_policy.Capacity(self_slots=1), **base))
    assert zero.by == stop_policy.BY_RULE_ZERO and p0.by == stop_policy.BY_P0_PLATE
    return [zero.reason, p0.reason]


def _tend_texts(pool):
    ready = [("x-1", "fix")]
    return [feed_check._reason(["ana"], ready, pool=pool),
            notify._idle_fleet_message(["ana"], ["ana"], ready, pool=pool),
            notify.LeadStallAlerter._message("ana", ["x-1"], ["x-2"], 20, pool=pool)]


def test_rule_zero_and_tend_texts_with_and_without_a_pool():
    for text in _policy_texts(True) + _tend_texts(True):
        assert SPAWN in text, text
        assert "at the same time" in text, text
    for text in _policy_texts(False) + _tend_texts(False):
        assert SPAWN not in text, text


def test_idle_nudge_carries_the_job_advice_only_when_given(tmp_path):
    jobs = job_first.hint(deployment(tmp_path), card("lead"), "x-1")
    assert SPAWN in notify.StalledAlerter._nudge_message(["x-1"], 20, jobs)
    assert SPAWN not in notify.StalledAlerter._nudge_message(["x-1"], 20)


@pytest.mark.parametrize("toml,new", [("[ephemeral]\nmax_agents = 3\n", True), (None, False)])
def test_dispatch_names_the_job_before_begin_task(tmp_path, toml, new):
    root = deployment(tmp_path, toml)
    (root / "crew" / "ana.json").write_text(json.dumps({"role": "lead", "pane": "p"}))
    (root / "items").mkdir()
    (root / "items" / "item-1.json").write_text(json.dumps({"title": "fix", "status": "open"}))
    plan = Dispatcher(FilesRegistry(root / "crew"), FilesTracker(root / "items"),
                      NullPanes(), root=root).plan("item-1", "ana")
    text = plan.text
    assert "Before task work, run `st agent stats --begin-task item-1`" in text
    assert (SPAWN + " item-1" in text) is new


# --- every command named must be one st accepts -----------------------------------

def _texts(tmp_path):
    root = deployment(tmp_path)
    out = []
    for role in CREW:
        jobs = job_first.hint(root, card(role), "x-1")
        out += ["\n".join(sa.startup_lines(role, empty, stale, pool=True))
                for empty in (True, False) for stale in (True, False)]
        out += [jobs, feed_check.haul_feed_message("x-1", "t", 0, examples=EXAMPLES, jobs=jobs),
                feed_check.haul_resume_message("x-1", "t", examples=EXAMPLES, jobs=jobs),
                notify.StalledAlerter._nudge_message(["x-1"], 20, jobs)]
    return out + _policy_texts(True) + _tend_texts(True)


def test_every_named_st_command_parses(tmp_path):
    texts = _texts(tmp_path)
    spans = {s for t in texts for s in re.findall(r"`(st [^`]+)`", t)}
    assert any(s.startswith(SPAWN) for s in spans)     # CONTROL: the new command is seen
    verbs = {re.match(r"st((?: [a-z]+)+)(?= |$)", s).group(1).strip() for s in spans}
    assert {"agent spawn", "agent stats", "inbox", "go"} <= verbs
    bad = []
    for verb in sorted(verbs):
        try:
            cli._parse_args([*verb.split(), "--help"])
        except SystemExit as e:
            if e.code != 0:
                bad.append(verb)
    assert not bad, f"not st verbs: {bad}"


def test_the_spawn_command_and_its_job_kinds_parse_with_their_flags():
    args = shlex.split(job_first.command("x-1").strip("`"))[1:]
    parsed = cli._parse_args(args)
    assert (parsed.job, parsed.item, parsed.pr_repo) == ("task", "x-1", "OWNER/NAME")
    kinds = re.findall(r"--job (\w+)", job_first.start("lead", apply=True))
    assert kinds == ["task", "review", "apply"]
    for kind in kinds:
        assert cli._parse_args(["agent", "spawn", "--ephemeral", "--job", kind,
                                "--item", "x-1"]).job == kind
    with pytest.raises(SystemExit):                    # CONTROL: a phantom kind fails
        cli._parse_args(["agent", "spawn", "--ephemeral", "--job", "install", "--item", "x-1"])


@pytest.mark.parametrize("extra,on", [
    ("", False),                                               # nothing declared
    ("unattended = false\nunattended_uid_ready = true\n", False),
    ("unattended = true\n", False),                            # no ready job UID
    ("unattended_uid_ready = true\n", False),                  # inherited, so not proved
    ("unattended = true\nunattended_uid_ready = true\n", True),
])
def test_apply_is_named_only_where_spawn_would_accept_it(tmp_path, monkeypatch, extra, on):
    root = deployment(tmp_path, "[ephemeral]\nmax_agents = 3\n" + extra)
    monkeypatch.setattr(sa, "_run_anchor", lambda *a: (
        0, "  You are ana — lead, reports to boss.\n\n  ON YOUR PLATE\n    ▶ x-1 t (open)\n"))
    for text in (sa.render(str(root), "ana"), job_first.hint(root, card("lead"), "x-1")):
        assert "--job review" in text                 # CONTROL: the job advice is there
        assert ("--job apply" in text) is on
    assert "--job" not in job_first.hint(root, card("worker"), "x-1")


def test_no_pool_has_no_apply_jobs(tmp_path):
    toml = "[ephemeral]\nmax_agents = 0\nunattended = true\nunattended_uid_ready = true\n"
    assert job_first.apply_ready(deployment(tmp_path, toml)) is False


def test_haul_help_names_the_pool_route():
    assert "st agent spawn --ephemeral --job task" in help_topics.render("haul", examples=EXAMPLES)


@pytest.mark.parametrize("fields", [
    {"title": "Standing role: release lead"},
    {"labels": ()}, {"labels": ("no-repo", "repo:org/app")},
    {"labels": ("repo:org/app", "standing-role")}, {"issue_type": "role"},
    {"labels": ("repo:org/app", "hold")}, {"labels": ("repo:org/app", "blocked:human")},
    {"labels": ("repo:org/app", "parked:by-design")}, {"status": "blocked"},
    {"open_blockers": ("other",)}, {"blocker_kind": "human"},
])
def test_unavailable_items_drop_out_without_hiding_escalation(fields):
    item = WorkItem("x", **({"labels": ("repo:org/app",)} | fields))
    held = wf.Candidate("ana", "worker", wf.AgentState.TURN_ENDED, item)
    assert not wf.prioritize([held], pool=True).steps
    held.rose = True
    assert "decide ana" in wf.prioritize([held], pool=True).render()


def test_tracker_plate_carries_job_signals():
    from shantytown import br
    row = dict(id="x", status="in_progress", assignee="ana", title="fix",
               labels=["repo:org/app", "hold"])
    item = br._select_plate(None, "ana", [row], [], lambda: None, None)
    assert item.labels == tuple(row["labels"])
    assert not wf.job_item(item)


def test_stop_advice_tracks_decision_item_and_pool(tmp_path, capsys, monkeypatch):
    from shantytown import ephemeral
    root = deployment(tmp_path)
    for name, role in (("boss", "administrator"), ("ana", "worker")):
        (root / "crew" / f"{name}.json").write_text(json.dumps(
            {"role": role, "pane": "p-" + name}))
    reg = FilesRegistry(root / "crew")
    panes = NullPanes(live={"p-boss", "p-ana"})
    events = stop_event.FilesEvents(root / "events")
    monkeypatch.setattr(stop_event, "_liveness", lambda *args: stop_event.triage.IDLE)
    (root / "items").mkdir()
    path = root / "items" / "x.json"
    row = dict(id="x", status="in_progress", assignee="ana", title="fix",
               revision=1, labels=["repo:org/app"])

    def drain(expected):
        path.write_text(json.dumps(row))
        events.persist(to="boss", frm="ana", reason=None, rose=False)
        stop_event._drain(events, "boss", reg, panes, lambda _: True, root=root,
                          plate=stop_event._plate_reader(root))
        reason = json.loads(capsys.readouterr().out)["reason"]
        assert reason.count("ana stopped") == 1 and not events.pending("boss")
        assert ("start a job for x" in reason) is expected, reason
        assert (SPAWN in reason) is expected, reason

    drain(True)
    assert stop_event._leave_on_lane(root, reg, "ana", "ana", "x") == 1
    assert stop_event._leave_on_lane(root, reg, "boss", "ana", "other") == 1
    drain(True)
    monkeypatch.setenv("SHANTY_AGENT", "boss")
    monkeypatch.delenv("TMUX_PANE", raising=False)
    monkeypatch.setattr(stop_event, "_root", lambda argv: root)
    assert stop_event.main(["leave-on-lane", "ana", "x"]) == 0
    drain(False)
    drain(False)
    row["revision"] += 1
    drain(False)
    decision = next((root / "stop-lanes").glob("*.json"))
    saved = decision.read_bytes()
    row["priority"] = 1
    drain(True)
    assert decision.read_bytes() == saved
    del row["priority"]
    drain(False)
    clock = stop_event.time.time()
    monkeypatch.setattr(stop_event.time, "time", lambda: clock)
    assert stop_event._leave_on_lane(root, reg, "boss", "ana", "x") == 0
    ephemeral.set_pool(root, actor="boss", now=1, paused=True)
    drain(False)
    ephemeral.set_pool(root, actor="boss", now=2, paused=False)
    drain(False)
    for task, cap in ((1, 1), (2, 1), (2, 0), (2, 1)):
        (root / "shantytown.toml").write_text(
            "[ephemeral]\nmax_agents = 3\n[ephemeral.max_agents_by_harness]\n"
            f"claude = 0\ncodex = {cap}\n[ephemeral.limits.task]\nmax_concurrent = {task}\n")
        drain(False)
    clock += 86400 - 1
    drain(False)
    clock += 1
    drain(True)
    assert stop_event._leave_on_lane(root, reg, "boss", "ana", "x") == 0
    drain(False)
    decision.write_text("{")
    drain(True)
    ephemeral.set_pool(root, actor="boss", now=3, paused=True)
    drain(False)
    ephemeral.set_pool(root, actor="boss", now=4, paused=False)
    drain(True)
    row["labels"] = ["no-repo"]
    drain(False)


def test_lane_decision_is_scoped_to_holder_and_item(tmp_path):
    from dataclasses import replace
    first = WorkItem("x", labels=("hold", "repo:org/app"))
    def decision(holder, item):
        return stop_event._lane_decision(tmp_path, holder, item)
    path, stamp = decision("ana", first)
    assert decision("bo", first)[0] != path
    assert decision("ana", replace(first, id="y"))[0] != path
    for change in (dict(status="hooked"), dict(labels=()), dict(assignee="bo"),
                   dict(priority=2), dict(blocker_kind="human"),
                   dict(open_blockers=("y",)), dict(unreadable_deps=1)):
        assert decision("ana", replace(first, **change))[1] != stamp
    assert decision("ana", replace(first, due_at="2030-01-01"))[1] == stamp
    assert decision("ana", replace(first, tx=2, labels=first.labels[::-1]))[1] == stamp


def test_unknown_task_harness_cannot_run(tmp_path):
    root = deployment(tmp_path, '[ephemeral]\nmax_agents = 2\n'
                      '[ephemeral.harness_by_job]\ntask = "unknown"\n')
    assert stop_event._stop_pool(root) == (True, None)
