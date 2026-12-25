"""Which crew roles may queue jobs, who hears the result, and queued applies."""
import dataclasses
import json
import types

import pytest

from shantytown import cli, config, ephemeral as eph, host_admission, job_apply, job_launch
from shantytown.events import FilesEvents
from tests.test_ephemeral import _Card, _rec, _route, _st, store  # noqa: F401

HEAD, MOVED = "a" * 40, "b" * 40
TASK = ("--ephemeral", "--job", "task", "--repo", "o/n", "--item")
APPLY = ("--ephemeral", "--job", "apply", "--repo", "o/n", "--item", "it-1", "--ref", HEAD,
         "--limit", "web", "--tags", "frontend", "--harness", "codex")


def _allow(root, table):
    path = root / "shantytown.toml"
    path.write_text(path.read_text() + "\n[ephemeral.spawn_roles]\n" + table)


@pytest.fixture
def worker(store, monkeypatch):  # noqa: F811
    root, panes, launched = store
    for name, role in (("wkr", "worker"), ("lea", "lead"), ("odd", "mystery")):
        (root / "crew" / f"{name}.json").write_text(json.dumps(
            {"role": role, "pane": f"st-{name}", "reports_to": "boss"}))
    monkeypatch.setattr(cli, "_spawn_item_state", lambda a, i: "open")
    monkeypatch.setattr(eph, "kick_drain", lambda *a, **k: None)

    def act(name):
        panes.verified_actor = name
        monkeypatch.setenv("SHANTY_AGENT", name)
    act("wkr")
    return types.SimpleNamespace(root=root, panes=panes, launched=launched, act=act)


# --- the setting --------------------------------------------------------------

@pytest.mark.parametrize("table", [None, "", 'apply = ["worker"]\n', 'jobs = []\n', 'jobs = ["lead"]\n'])
def test_a_worker_is_refused_unless_the_jobs_setting_names_it(worker, capsys, table):
    if table is not None:
        _allow(worker.root, table)
    assert _st(worker.root, *TASK, "it-1") == cli.REFUSED
    assert "wkr" in capsys.readouterr().err
    assert not worker.launched and eph.tickets(worker.root) == []


def test_an_admitted_worker_spawns_queues_and_is_the_requester(worker, capsys):
    _allow(worker.root, 'jobs = ["lead", "worker"]\n')
    assert _st(worker.root, *TASK, "it-1") == cli.OK
    assert _st(worker.root, *TASK, "it-2") == cli.OK      # max_agents = 1 still holds
    (rec,), (ticket,) = eph.records(worker.root), eph.tickets(worker.root)
    assert rec["spawned_by"] == ticket["requester"] == "wkr" and len(worker.launched) == 1
    # Queueing work is not managing other agents' jobs.
    for args in (("--stop", rec["name"]), ("--retry", rec["name"]), ("--stop", ticket["id"]),
                 ("--pool", "size", "9"), ("--reap",)):
        assert _st(worker.root, *args) == cli.REFUSED
    assert eph.read(worker.root, rec["name"])["state"] == eph.LIVE
    assert [t["id"] for t in eph.tickets(worker.root)] == [ticket["id"]]


def test_the_queued_ticket_starts_as_its_requester_and_rechecks_the_setting(worker, capsys):
    base = (worker.root / "shantytown.toml").read_text()
    _allow(worker.root, 'jobs = ["worker"]\n')
    for item in ("it-1", "it-2", "it-3"):
        assert _st(worker.root, *TASK, item) == cli.OK
    worker.act("boss")
    assert _st(worker.root, "--stop", eph.live(worker.root)[0]["name"]) == cli.OK
    assert _st(worker.root, "--drain") == cli.OK
    (second,) = eph.live(worker.root)
    assert (second["item"], second["spawned_by"]) == ("it-2", "wkr")
    assert _st(worker.root, "--stop", second["name"]) == cli.OK
    (worker.root / "shantytown.toml").write_text(base)
    capsys.readouterr()
    assert _st(worker.root, "--drain") == cli.REFUSED
    assert "wkr is not the administrator or a lead" in capsys.readouterr().err
    assert eph.tickets(worker.root) == [] and len(worker.launched) == 2


@pytest.mark.parametrize("name,shown", [("odd", "mystery"), ("ghost", "UNKNOWN")])
def test_an_unknown_role_is_refused(worker, capsys, name, shown):
    _allow(worker.root, 'jobs = ["lead", "worker", "keeper"]\n')
    worker.act(name)
    assert _st(worker.root, *TASK, "it-1") == cli.REFUSED
    assert shown in capsys.readouterr().err and not worker.launched


@pytest.mark.parametrize("flags", [("--despite-governor", "x"), ("--despite-host", "x"),
                                   ("--memory-max", "8G")])
def test_an_admitted_worker_cannot_waive_a_limit(worker, capsys, flags):
    _allow(worker.root, 'jobs = ["worker"]\n')
    assert _st(worker.root, *TASK, "it-1", *flags) == cli.REFUSED
    assert flags[0] in capsys.readouterr().err and not worker.launched


def test_a_job_cannot_start_a_job_whatever_the_setting_says(worker, monkeypatch, capsys):
    _allow(worker.root, 'jobs = ["worker"]\napply = ["worker"]\n')
    assert _st(worker.root, *TASK, "it-1") == cli.OK
    (rec,) = eph.live(worker.root)
    # As itself, and as a process that claims to be the worker from inside the job.
    worker.act(rec["name"])
    assert _st(worker.root, *TASK, "it-2") == cli.REFUSED
    worker.act("wkr")
    monkeypatch.setattr(cli, "_spawn_inside", lambda a, **k: rec["name"])
    assert _st(worker.root, *TASK, "it-2") == cli.REFUSED
    assert capsys.readouterr().err.count("ephemeral agent cannot spawn") == 2
    assert eph.tickets(worker.root) == [] and len(worker.launched) == 1


def test_jobs_and_apply_are_admitted_separately():
    policy = config.Ephemeral(spawn_roles={"jobs": ("worker",)})
    assert eph.spawn_admit(policy, "review") == ("administrator", "worker")
    assert eph.spawn_admit(policy, "apply") == eph.spawn_admit(policy, "merge") == eph.JOB_MANAGERS
    assert eph.spawn_admit(config.Ephemeral(), "task") == eph.JOB_MANAGERS


@pytest.mark.parametrize("table", ['jobs = ["worekr"]', 'jobs = "worker"', 'task = ["worker"]',
                                   'jobs = [1]'])
def test_a_bad_setting_is_refused(tmp_path, table):
    (tmp_path / "shantytown.toml").write_text("[ephemeral.spawn_roles]\n" + table + "\n")
    with pytest.raises(config.ConfigError, match="spawn_roles"):
        config.load(tmp_path)


# --- the result ---------------------------------------------------------------

def _notify(tmp_path, job, verdict, role, up):
    kw = dict(repo="o/n", pr=4) if job in ("review", "triage") else {}
    rec = _rec(tmp_path, job="task" if job == "apply" else job, spawned_by="wkr", **kw)
    eph.write(tmp_path, dict(rec, job=job))
    eph.record_result(tmp_path, rec["name"], verdict, "summary", "report", 100)
    events, woke = FilesEvents(tmp_path / "events"), []
    card_of, is_up = _route({"wkr": _Card("wkr", role)}, up)
    eph.notify(eph.read(tmp_path, rec["name"]), persist_event=events.persist,
               comment=lambda *a: None, card_of=card_of, is_up=is_up,
               wake=lambda n, t: woke.append(n) or True)
    return [len(events.pending(n)) for n in ("wkr", "boss")], woke


@pytest.mark.parametrize("job,verdict", [("task", "done"), ("review", "approve"),
    ("triage", "done"), ("triage", "failed"), ("apply", "done")])
def test_the_result_goes_to_the_worker_that_queued_the_job(tmp_path, job, verdict):
    assert _notify(tmp_path, job, verdict, "worker", {"wkr"}) == ([1, 0], ["wkr"])


def test_a_lead_or_a_stopped_worker_keeps_the_old_review_route(tmp_path):
    assert _notify(tmp_path / "a", "review", "approve", "lead", {"wkr"}) == ([0, 0], [])
    assert _notify(tmp_path / "b", "review", "approve", "worker", set()) == ([0, 0], [])
    assert _notify(tmp_path / "c", "task", "done", "worker", set()) == ([0, 1], [])


# --- queued applies -----------------------------------------------------------

@pytest.fixture
def applies(worker, monkeypatch):
    """One protected apply slot, a full pool of one, and a movable main."""
    root = worker.root
    forge = "https://forge.example"
    path = root / "shantytown.toml"
    path.write_text(path.read_text().replace("unattended = false",
                                             "unattended = true\nunattended_uid_ready = true"))
    _allow(root, 'apply = ["worker"]\n')
    monkeypatch.setenv("SHANTY_FORGE_URL", forge)
    monkeypatch.setattr(cli, "_request_forge", lambda *a, **kw: "forgejo")
    worker.main = HEAD
    monkeypatch.setattr(cli, "_spawn_api", lambda *a: lambda path: {
        "name": "main", "commit": {"id": worker.main}})
    worker.comments = []
    monkeypatch.setattr(cli, "_spawn_item_comment",
                        lambda a, **k: lambda item, text: worker.comments.append((item, text)))
    spec = dict(principal="eph-apply-123abc", uid=51001, workspace=str(root / "apply-work"),
                settings=str(root / "apply-settings"), apply=dict(forge_url=forge))
    worker.selected = []
    monkeypatch.setattr(job_launch, "select", lambda req, **k: (
        worker.selected.append(req) or (spec, "d" * 64)))
    _rec(root, name="eph-task-0000aa", item="it-9", state=eph.LIVE)
    return worker


def _free(root):
    rec = eph.read(root, "eph-task-0000aa")
    eph.write(root, dict(rec, state=eph.DONE, ended_at=1))


def test_an_apply_waits_when_the_pool_is_full(applies, capsys):
    assert _st(applies.root, *APPLY) == cli.OK
    assert "QUEUED" in capsys.readouterr().out
    (ticket,) = eph.tickets(applies.root)
    assert {k: ticket[k] for k in ("job", "head", "limit", "tags", "requester")} == dict(
        job="apply", head=HEAD, limit="web", tags="frontend", requester="wkr")
    assert _st(applies.root, "--list") == cli.OK
    assert "web/frontend at " + HEAD[:12] in capsys.readouterr().out
    # Repeating the command must not apply the change twice.
    assert _st(applies.root, *APPLY) == cli.REFUSED
    assert "already live or queued" in capsys.readouterr().err
    assert _st(applies.root, "--drain") == cli.OK          # still full
    assert [t["id"] for t in eph.tickets(applies.root)] == [ticket["id"]] and not applies.launched


def test_a_queued_apply_is_admitted_again_with_its_exact_scope(applies, monkeypatch):
    assert _st(applies.root, *APPLY) == cli.OK
    (ticket,) = eph.tickets(applies.root)
    _free(applies.root)
    applies.selected.clear()
    plans, real = [], eph.plan

    def plan(req, **kw):
        plans.append((req, kw["actor"], real(req, **kw)))
        raise eph.Refused("stop before the launch")
    monkeypatch.setattr(eph, "plan", plan)
    assert _st(applies.root, "--drain") == cli.REFUSED
    ((req, actor, rec),) = plans
    assert (req.job, req.head, req.limit, req.tags, actor) == ("apply", HEAD, "web", "frontend", "wkr")
    assert rec["spawned_by"] == "wkr" and rec["limit"] == "web" and rec["state"] == eph.LAUNCHING
    assert [r.head for r in applies.selected] == [HEAD]     # the protected slot is proved again
    assert ticket["id"] not in [t["id"] for t in eph.tickets(applies.root)]


def test_a_queued_apply_whose_main_moved_on_is_refused_at_start(applies, capsys):
    assert _st(applies.root, *APPLY) == cli.OK
    _free(applies.root)
    applies.main = MOVED
    sent = []
    applies.panes.new_session("st-wkr")
    applies.panes.send = lambda pane, text: sent.append((pane, text))
    capsys.readouterr()
    assert _st(applies.root, "--drain") == cli.REFUSED
    line = f"main moved on while this apply was queued: it asked for {HEAD}, main is now {MOVED}"
    assert line in capsys.readouterr().err
    assert not applies.launched and eph.tickets(applies.root) == []
    ((item, text),) = applies.comments
    assert item == "it-1" and line in text
    ((pane, text),) = sent
    assert pane == "st-wkr" and line in text


def test_a_role_without_apply_cannot_queue_one(applies, capsys):
    path = applies.root / "shantytown.toml"
    path.write_text(path.read_text().replace('apply = ["worker"]', 'jobs = ["worker"]'))
    assert _st(applies.root, *APPLY) == cli.REFUSED
    assert "not the administrator or a lead" in capsys.readouterr().err
    assert eph.tickets(applies.root) == []


def test_host_pressure_does_not_hold_a_queued_apply(tmp_path):
    req = eph.Request("apply", "it-1", repo="o/n", forge="forgejo", head=HEAD, limit="web", tags="x")
    for job in (req, dataclasses.replace(req, job="task", item="it-2", limit=None, tags=None)):
        eph.enqueue(tmp_path, eph.ticket_for(job, harness="codex", priority=1, requester="wkr", now=100))
    claimed, _ = eph.claim_next(tmp_path, cap=5, item_state=lambda i: "open", now=101,
                                host_hold="busy")
    assert claimed["job"] == "apply" and host_admission.overridden(claimed)
    again, notes = eph.claim_next(tmp_path, cap=5, item_state=lambda i: "open", now=102,
                                  host_hold="busy", pid_alive=lambda p: True)
    assert again is None and "busy; nothing launched" in notes


def test_an_unreadable_main_still_refuses_a_queued_apply():
    req = eph.Request("apply", "it-1", repo="o/n", forge="forgejo", head=HEAD, limit="web", tags="x")
    with pytest.raises(eph.Refused, match="UNKNOWN"):
        job_apply.require_merged(req, lambda path: {}, queued=True)
