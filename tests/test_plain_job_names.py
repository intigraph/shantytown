"""Plain job names: `raptor-3f9a1c` for every kind of job.

The kind is in the record and never in the name. Every reader knows the plain
shape and the older ones, whether or not this host allocates plain names.
"""
import json
import os
import re
import shutil
import subprocess
import time
import types

import pytest

from shantytown import (attribution, cli, codex_submission_trace, config, ephemeral as eph,
                        ephemeral_archive as archive, fleet_storage, gate_verdict, incident_review,
                        incident_task, job_economics, job_launch, job_names, launch_failures,
                        live_jobs, publication_binding, reclaim_builds, scaffold,
                        submission_trace_retention, tend, terminal_reconciliation, tmux)
from shantytown.codex_daemon import runtime_home
from shantytown.files import FilesRegistry

NOW = 1_800_000_000.0
PLAIN = "raptor-3f9a1c"
OLD = ["eph-task-raptor", "eph-task-raptor-190", "eph-task-16c32a"]
ALL = [PLAIN, "rex-000000", "apato-123456", *OLD]
NOT_JOBS = ["raptor", "raptor-190", "raptor-3f9a1", "raptor-3f9a1c7", "raptor-3F9A1C",
            "team-facade", "eph-raptor-3f9a1c-2", "raptor-3f9a1c\n", "../raptor-3f9a1c", "", None]


def policy(**kw):
    return config.Ephemeral(max_agents=10_000, plain_names=True, **kw)


def job(root, *, kind="task", name=None, pol=None, **fields):
    pr = dict(repo="o/n", pr=4) if kind in ("review", "merge", "triage") else {}
    if kind == "merge":
        pr["head"] = "a" * 40
    rec = eph.plan(eph.Request(job=kind, item="it-1", **pr), root=root, policy=pol or policy(),
                   actor="boss", administrator="boss", host=None, now=NOW,
                   role_of=lambda n: "administrator" if n == "boss" else None, name=name)
    rec.update(fields)
    eph.write(root, rec)
    return rec


def draws(*names):
    pairs, now = iter(n.split("-") for n in names), []

    def pick(words):
        now[:] = next(pairs)
        assert now[0] in words
        return now[0]
    return dict(pick=pick, token=lambda: now[1])


# --- the shape ----------------------------------------------------------------

@pytest.mark.parametrize("name", ALL)
def test_every_reader_of_a_name_or_a_file_name_knows_every_shape(tmp_path, name):
    assert eph.is_ephemeral_name(name) and job_names.looks_like_job(name)
    assert job_names.is_record_file(f"{name}.json")
    assert eph._path(tmp_path, name).stem == name
    assert tmux._codex_launch_body("st-" + name, "x")
    assert codex_submission_trace.for_launch(tmp_path, "st-" + name, "x") is not None
    assert launch_failures._FILE.fullmatch(f"{name}.1700000000.json")[1] == name
    trace = f"{name}.submission-{'a' * 32}.jsonl"
    assert submission_trace_retention.TRACE.fullmatch(trace)[1] == name
    assert terminal_reconciliation.capture(dict(id="it-1", assignee=name, revision=1)) is None


@pytest.mark.parametrize("name", NOT_JOBS)
def test_other_names_are_not_plain_job_names(name):
    assert not eph.is_ephemeral_name(name) and not job_names.is_plain(name)
    assert not tmux._codex_launch_body(f"st-{name}", "x")


def test_a_crew_member_cannot_look_like_a_job(tmp_path, capsys, monkeypatch):
    for name in (PLAIN, "eph-task-raptor"):
        with pytest.raises(scaffold.ScaffoldError, match="shape of a job name"):
            scaffold.validate_name(name)
    assert scaffold.validate_name("team-facade") == "team-facade"


@pytest.mark.parametrize("plain", [True, False])
def test_config_refuses_a_crew_member_with_a_job_name(tmp_path, plain):
    text = f'[ephemeral]\nplain_names = {str(plain).lower()}\n[crew."%s"]\nrole = "worker"\n'
    (tmp_path / "shantytown.toml").write_text(text % PLAIN)
    with pytest.raises(config.ConfigError, match="shape of a job name"):
        config.load(tmp_path)
    (tmp_path / "shantytown.toml").write_text(text % "team-facade")
    assert set(config.load(tmp_path).crew) == {"team-facade"}


def archived(root, **fields):
    month = archive.archive_dir(root) / "2026-01"
    month.mkdir(parents=True)
    (month / f"{PLAIN}.json").write_text(json.dumps(dict(name=PLAIN, job="task", **fields)))


# What the ledger says about the name -> may a card with this name be launched?
RECORDS = [
    ("absent", lambda root: None, False),
    ("archived", lambda root: archived(root, state=eph.DONE), False),
    ("ended", lambda root: job(root, name=PLAIN, state=eph.DONE), False),
    ("unreadable", lambda root: leftover(root, None, "unreadable record", PLAIN), False),
    ("launching", lambda root: job(root, name=PLAIN), True),
    ("live", lambda root: job(root, name=PLAIN, state=eph.LIVE), True)]


@pytest.mark.parametrize("prepare,allowed", [r[1:] for r in RECORDS], ids=[r[0] for r in RECORDS])
def test_only_a_running_job_may_use_a_card_with_a_job_name(tmp_path, monkeypatch, prepare, allowed):
    prepare(tmp_path)
    crew = tmp_path / "crew"
    crew.mkdir()
    (crew / f"{PLAIN}.json").write_text(json.dumps(dict(role="worker", pane=f"st-{PLAIN}")))
    card = FilesRegistry(crew).get(PLAIN)

    # Every launch from the command line goes through _launch.
    monkeypatch.setattr(cli, "_launch_locked", lambda *args, **kw: 0)
    a = types.SimpleNamespace(root=tmp_path, agent=PLAIN, dry_run=False)
    assert (cli._launch(a, card, None, None) == 0) is allowed
    assert (cli._launch(a, card, None, None, dry_run=True) == 0) is allowed

    # Supervision creates its own sessions.
    panes = tmux.NullPanes()
    panes._live = set()
    tender = tend.Tender(panes, types.SimpleNamespace(_root=tmp_path), None,
                         spawn=lambda card, session: None)
    finding = tender._respawn(card, False)
    assert (finding.verdict != tend.REFUSED) is allowed, finding
    assert panes.exists(card.pane) is allowed

    if allowed:
        FilesRegistry(crew).set(card)
    else:
        with pytest.raises(ValueError, match="shape of a job name"):
            FilesRegistry(crew).set(card)


# --- the setting --------------------------------------------------------------

def load(tmp_path, text):
    (tmp_path / "shantytown.toml").write_text("[ephemeral]\n" + text)
    return config.load(tmp_path).ephemeral


def test_the_setting_switches_on_and_back(tmp_path):
    root = tmp_path / "root"
    assert load(tmp_path, "").plain_names is False
    off = load(tmp_path, "max_agents = 9\n")
    assert re.fullmatch(r"eph-task-[0-9a-f]{6}", job(root, pol=off)["name"])
    on = load(tmp_path, "max_agents = 9\nplain_names = true\n")
    plain = job(root, pol=on)["name"]
    assert job_names.is_plain(plain)
    off = load(tmp_path, 'max_agents = 9\nplain_names = false\nnames = ["raptor"]\n')
    assert job(root, pol=off)["name"] == "eph-task-raptor"
    # The job that started with a plain name is still a job after the way back.
    assert eph.is_ephemeral(root, plain) and plain in {r["name"] for r in eph.live(root)}


@pytest.mark.parametrize("text,why", [
    ('plain_names = "yes"', "must be true or false"),
    ('plain_names = true\nnames = ["raptor", "wolf"]', "wolf is not in it"),
    ("plain_names = true\nnames = []", "names is empty")])
def test_config_refuses_a_plain_name_that_nobody_could_recognise(tmp_path, text, why):
    with pytest.raises(config.ConfigError, match=why):
        load(tmp_path, text + "\n")
    assert load(tmp_path, 'plain_names = true\nnames = ["rex"]\n').names == ("rex",)


# --- allocation ---------------------------------------------------------------

@pytest.mark.parametrize("kind", ["task", "review", "triage", "merge"])
def test_every_kind_of_job_gets_the_same_shape_and_keeps_its_kind_in_the_record(tmp_path, kind):
    rec = job(tmp_path, kind=kind)
    assert re.fullmatch(job_names.PLAIN, rec["name"]) and rec["job"] == kind
    line, = eph.render([rec], NOW)
    assert line.split()[:3] == [rec["name"], kind, "it-1"]
    done = dict(rec, state=eph.DONE, ended_at=NOW, result=dict(verdict="done", cause="report"))
    assert eph.render([done], NOW)[0].split()[:3] == [rec["name"], kind, "it-1"]
    assert eph.report_head(done).startswith(f"[ephemeral {kind}")


def test_two_hosts_with_separate_records_and_one_list_get_different_names(tmp_path):
    words = ("rex", "raptor")
    a, b = ({job(tmp_path / host, pol=policy(names=words))["name"] for _ in range(25)}
            for host in ("a", "b"))
    assert len(a) == len(b) == 25 and a.isdisjoint(b)
    # They read nothing of each other: one fixed source gives both the same name.
    first, second = (eph.new_plain_name(root=tmp_path / host, words=words, **draws(PLAIN))
                     for host in ("c", "d"))
    assert first == second == PLAIN


def test_ten_thousand_names_without_a_sequence(tmp_path):
    names = [eph.new_plain_name(root=tmp_path) for _ in range(10_000)]
    assert all(map(job_names.is_plain, names))
    assert {n.split("-")[0] for n in names} == set(job_names.WORDS)
    # 18 words times 24 random bits: about 0.2 repeats are expected.
    assert len(set(names)) >= 9_990
    tokens = [int(n.split("-")[1], 16) for n in names]
    assert sum(abs(y - x) == 1 for x, y in zip(tokens, tokens[1:])) < 5


def leftover(root, repo, what, name):
    if what == "record":
        job(root, name=name, state=eph.DONE)
    elif what == "unreadable record":
        eph.ledger_dir(root).mkdir(parents=True, exist_ok=True)
        eph._path(root, name).write_text("not a record")
    elif what == "archived record":
        month = archive.archive_dir(root) / "2026-01"
        month.mkdir(parents=True)
        (month / f"{name}.json").write_text("{}")
    elif what == "mini":
        (root / "minis" / name).mkdir(parents=True)
    elif what == "runtime home":
        runtime_home(name).mkdir(parents=True)
    elif what == "held name":
        hold = eph._name_hold_path(root, name)
        hold.parent.mkdir(parents=True)
        hold.write_text("{not json")
    else:
        subprocess.run(["git", "-C", str(repo), "branch", f"wt/{name}"], check=True)


@pytest.mark.parametrize("what", ["record", "unreadable record", "archived record", "mini",
                                  "runtime home", "held name", "branch"])
def test_a_name_this_host_still_uses_is_drawn_again(tmp_path, what):
    root, repo = tmp_path / "root", tmp_path / "repo"
    subprocess.run(["git", "init", "-q", str(repo)], check=True)
    subprocess.run(["git", "-C", str(repo), "-c", "user.email=a@b", "-c", "user.name=a", "commit",
                    "-q", "--allow-empty", "-m", "x"], check=True)
    # The control: the first draw is taken as long as nothing uses it.
    assert eph.new_plain_name(root=root, checkout=repo, **draws("rex-abc123")) == "rex-abc123"
    leftover(root, repo, what, "rex-abc123")
    assert eph.new_plain_name(root=root, checkout=repo, **draws("rex-abc123", PLAIN)) == PLAIN


def test_eight_used_names_in_a_row_refuse_clearly(tmp_path):
    job(tmp_path, name=PLAIN)
    tried = []
    with pytest.raises(eph.Refused, match="no free job name after 8 random tries"):
        eph.new_plain_name(root=tmp_path, pick=lambda words: tried.append(1) or "raptor",
                           token=lambda: "3f9a1c")
    assert len(tried) == 8


def test_a_checkout_that_git_cannot_read_does_not_block_a_name(tmp_path):
    assert eph.new_plain_name(root=tmp_path, checkout=tmp_path / "absent", **draws(PLAIN)) == PLAIN


# --- the kind comes from the record -------------------------------------------

def test_a_plain_name_alone_proves_no_kind_and_grants_nothing():
    for kind in config.EPHEMERAL_JOBS:
        assert not eph.is_job_name(PLAIN, kind)
        assert eph.name_fits(PLAIN, kind)
    assert not job_launch._NAME.fullmatch(PLAIN)
    pin = {"public_key": "a" * 64, "principal": PLAIN, "repo": "o/n", "pr": 7,
           "pr_node": "PR_node7", "head": "b" * 40, "author_agent": "crewmate"}
    assert not gate_verdict.valid_job_pin("st-job-verifier." + PLAIN, pin)


@pytest.mark.parametrize("name,kind,ok", [
    (PLAIN, "task", True), (PLAIN, "review", False), (PLAIN, None, False),
    ("eph-task-raptor-2", "task", True), ("eph-task-raptor-2", "review", False),
    ("eph-review-raptor-2", "task", False), ("crewmate", "task", False)])
def test_the_record_decides_and_an_older_name_may_not_contradict_it(name, kind, ok):
    assert eph.record_is_job(dict(name=name, job=kind), "task") is ok
    assert not eph.record_is_job(None, "task")


def test_incident_jobs_accept_a_plain_name_with_the_right_record():
    request = types.SimpleNamespace(item="it-1", repo="o/n", pr=4, head="a" * 40)
    review = dict(name=PLAIN, job="review", item="it-1", repo="o/n", pr=4, head="a" * 40)
    assert incident_review._bound(review, request, "crewmate")
    assert not incident_review._bound(dict(review, job="task"), request, "crewmate")
    task = dict(name=PLAIN, job="task", item="it-1", repo="o/n", pr=None, head=None)
    assert incident_task._bound(task, request)
    assert not incident_task._bound(dict(task, job="review"), request)


@pytest.mark.parametrize("name", [PLAIN, "eph-task-raptor-2"])
def test_a_final_publication_needs_a_task_record(name):
    head = "c" * 40
    rec = dict(name=name, job="task", repo="o/n", pr=4,
               publication=dict(head=head, repo="o/n", branch=f"wt/{name}", pr=4, verified=True, final=True),
               end_publication=dict(head=head, pr=4, state="published", final=True))
    assert publication_binding._final(rec, name, "o/n", 4, f"wt/{name}")
    assert not publication_binding._final(dict(rec, job="review"), name, "o/n", 4, f"wt/{name}")


# --- ledger readers -----------------------------------------------------------

def test_every_ledger_reader_finds_plain_records_and_skips_other_files(tmp_path):
    names = {PLAIN, "eph-task-raptor-190"}
    for name in names:
        job(tmp_path, name=name, state=eph.LIVE)
        (eph.ledger_dir(tmp_path) / f"{name}{eph.BINDING_SUFFIX}").write_text("{}")
    (eph.ledger_dir(tmp_path) / "pool.json").write_text("{}")
    assert eph.hot_names(tmp_path) == eph.ledger_names(tmp_path) == names
    assert {r["name"] for r in eph.records(tmp_path)} == names
    assert len(eph.haul_holds(tmp_path)[0]["it-1"]) == 2
    assert len(live_jobs._held(tmp_path, {})) >= 1
    from collections import Counter
    assert {n for n, row in reclaim_builds._records(tmp_path, Counter()) if row and row.get("name")} == names
    errors = Counter()
    found = job_economics.iter_ledger(eph.ledger_dir(tmp_path), start=NOW - 1, end=NOW + 1, errors=errors)
    assert {rec["name"] for rec, _ in found} == names


def test_an_unreadable_plain_record_is_reported_not_lost(tmp_path):
    eph.ledger_dir(tmp_path).mkdir(parents=True)
    eph._path(tmp_path, PLAIN).write_text("not a record")
    assert eph.unreadable_since(tmp_path, 0) == [f"{PLAIN}.json"]
    assert eph.haul_holds(tmp_path)[2] == [f"{PLAIN}.json"]
    with pytest.raises(live_jobs.Unknown):
        live_jobs._held(tmp_path, {})


def test_an_archived_plain_record_is_still_found(tmp_path):
    month = archive.archive_dir(tmp_path) / "2026-01"
    month.mkdir(parents=True)
    (month / f"{PLAIN}.json").write_text(json.dumps(dict(name=PLAIN, job="task", state=eph.DONE)))
    assert archive.archived_names(tmp_path) == {PLAIN}
    assert PLAIN in eph.ledger_names(tmp_path)


def test_a_plain_worktree_belongs_to_the_job_ledger(tmp_path):
    trees = tmp_path / "worktrees" / "repo-wt"
    for name in (PLAIN, "eph-task-raptor-2", "crewmate"):
        (trees / name).mkdir(parents=True)
    kinds = {path.name: kind for path, kind in fleet_storage.inventory(tmp_path)}
    assert kinds == {PLAIN: "eph-worktree", "eph-task-raptor-2": "eph-worktree", "crewmate": "crew-worktree"}


# --- what people read ---------------------------------------------------------

def test_a_plain_sender_shows_its_kind_and_keeps_the_sender_marker(monkeypatch):
    monkeypatch.setenv("SHANTY_AGENT", PLAIN)
    monkeypatch.setenv("QUIPU_AGENT_CLASS", "eph-review")
    assert attribution.attribute("done", PLAIN) == f"[from {PLAIN}] (review job) done"
    assert attribution.attribute("done", "crewmate") == "[from crewmate] done"
    monkeypatch.setenv("SHANTY_AGENT", "crewmate")
    assert attribution.attribute("done", PLAIN) == f"[from {PLAIN}] done"
    monkeypatch.setenv("SHANTY_AGENT", OLD[0])
    assert attribution.attribute("done", OLD[0]) == f"[from {OLD[0]}] done"


def test_result_lines_show_the_kind_as_its_own_word(tmp_path):
    result = dict(verdict="approve", cause="report", summary="looks right")
    rec = job(tmp_path, kind="review", name=PLAIN, state=eph.DONE, ended_at=NOW, result=result)
    line, = eph.render([rec], NOW)
    assert re.sub(" +", " ", line).startswith(f"{PLAIN} review it-1 · ended approve (report)")


@pytest.fixture
def server(tmp_path):
    if not shutil.which("tmux"):
        pytest.skip("tmux is not installed")
    socket = f"st-test-names-{os.getpid()}"
    yield socket
    subprocess.run(["tmux", "-L", socket, "kill-server"], capture_output=True)


@pytest.mark.parametrize("kind", ["review", "task", None])
def test_the_window_shows_the_kind_and_routing_stays_the_same(tmp_path, server, kind):
    root = tmp_path / "root"
    if kind:
        job(root, kind=kind, name=PLAIN)
    panes = tmux.Tmux(socket=server, root=root)
    panes._bound_memory = lambda name: None
    session = f"st-{PLAIN}"

    def show(target, what):
        return subprocess.run(["tmux", "-L", server, "display-message", "-p", "-t", target, what],
                              capture_output=True, text=True, check=True).stdout.strip()

    assert panes.new_session(session) == session
    # Another job and a crew member whose names begin alike.
    for other in ("st-raptor-3f9a1d", "st-raptor"):
        panes.new_session(other)
    title = f"{PLAIN} {kind or 'UNKNOWN'} job"
    assert show(session, "#{session_name}|#{window_name}") == f"{session}|{title}"
    # The program in the pane cannot rename it.
    subprocess.run(["tmux", "-L", server, "send-keys", "-t", session,
                    "printf '\\033kother\\033\\\\'; echo rea''dy", "Enter"], check=True)
    for _ in range(100):
        if "ready" in panes.capture(session):
            break
        time.sleep(0.05)
    assert "ready" in panes.capture(session)
    assert show(session, "#{window_name}") == title
    # The session name still finds this session, and only this one.
    assert panes.exists(session) and panes.owns(session)
    assert panes.session_name(session) == session
    assert set(panes.sessions()) == {session, "st-raptor-3f9a1d", "st-raptor"}
    assert show("st-raptor", "#{window_name}") != title
    panes.respawn(session)
    assert show(session, "#{window_name}") == title
    panes.kill_session(session)
    assert not panes.exists(session) and panes.exists("st-raptor-3f9a1d") and panes.exists("st-raptor")
