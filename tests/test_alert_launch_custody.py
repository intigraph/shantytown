"""An alert launch acts only on the job record it reserved.

Every ledger write of a launch found its record by name, so a record replaced
during a slow outside read was changed, or its pane stopped, for another job.
Each test swaps the record at one such read and compares the swapped file byte
for byte afterwards. Nothing here reaches a real pane, daemon or alert."""
import json
import os

import pytest

from shantytown import cli
from shantytown import ephemeral as eph
from shantytown import investigate_alert

from test_ephemeral import codex_store, store  # noqa: F401
from test_pr_events import (_alert_runtime, _queued_alert_spawn, _retry_alert,
                            offline_source_checkout, no_discovery)  # noqa: F401


def _missing(path, job):
    path.unlink()


def _raw(body):
    return lambda path, job: path.write_bytes(body)


def _rebound(**change):
    return lambda path, job: path.write_text(json.dumps(job | change))


def _linked(path, job):
    other = path.with_name("elsewhere")
    other.write_text(json.dumps(job))
    path.unlink()
    path.symlink_to(other)


def _shared(path, job):
    path.chmod(0o666)


def _stripped(path, job):
    path.write_text(json.dumps({k: v for k, v in job.items() if k != "alert_event"}))


SWAPS = {
    "missing": _missing,
    "malformed": _raw(b"{"),
    "empty": _raw(b""),
    "not-an-object": _raw(b"[]"),
    "nested-too-deep": _raw(b"[" * 200_000),
    "unreadable": _linked,
    "writable-by-others": _shared,
    "board": _rebound(alert_graph="other-board"),
    "claim": _rebound(ticket_claim="other-claim"),
    "ticket": _rebound(ticket="q-other"),
    "launcher": _rebound(launcher="0" * 32),
    "name": _rebound(name="eph-triage-other-1"),
    "ended": _rebound(state=eph.DONE),
    "live": _rebound(state=eph.LIVE),
    "stripped": _stripped,
}


def _bytes(path):
    """What is at the path, so that a replaced link or mode shows as well."""
    try:
        meta = path.lstat()
    except FileNotFoundError:
        return None
    return meta.st_ino, meta.st_mode, path.read_bytes()


class World:
    """One queued alert, a fake runtime, and a record of every effect by name."""

    def __init__(self, codex_store, monkeypatch):
        from shantytown import codex_daemon, job_scope, panemem
        self.root, self.panes, self.launched, self.cfg, _ = codex_store
        self.monkeypatch = monkeypatch
        self.ns, self.event, _, _ = _queued_alert_spawn(codex_store, monkeypatch)
        _alert_runtime(codex_store, monkeypatch)
        self.effects, self.swapped, self.original = [], None, None
        self.armed = False
        monkeypatch.setattr(codex_daemon, "stop_owned",
                            lambda name: self.effects.append(("stop", name)) or [])
        kill = self.panes.kill_session
        monkeypatch.setattr(self.panes, "kill_session", lambda session: (
            self.effects.append(("kill", session)), kill(session))[1])
        monkeypatch.setattr(self.panes, "pane_pid", lambda session: os.getpid(), raising=False)
        monkeypatch.setattr(job_scope, "observe", lambda pid: {"scope": "fixture"})
        monkeypatch.setattr(panemem, "weigh_job", lambda *args: pytest.fail("no weight configured"))

    @property
    def path(self):
        found = [p for p in (self.root / "ephemeral").glob("eph-*.json")]
        assert len(found) == 1, found
        return found[0]

    def swap(self, kind):
        """Another writer replaces the record, once."""
        if self.swapped is not None:
            return
        self.at = self.path
        self.original = self.at.read_bytes()
        SWAPS[kind](self.at, json.loads(self.original))
        self.swapped = (_bytes(self.at),)

    def after(self, target, name, kind, *, when=lambda *args, **kwargs: True):
        """Swap the record while `target.name` answers: the answer is stale on return."""
        real = getattr(target, name)

        def wrapped(*args, **kwargs):
            result = real(*args, **kwargs)
            if when(*args, **kwargs):
                self.swap(kind)
            return result
        self.monkeypatch.setattr(target, name, wrapped)

    def spawn(self):
        return cli._cmd_spawn(self.ns)

    def untouched(self):
        assert self.swapped is not None, "the swap never ran"
        assert _bytes(self.at) == self.swapped[0]
        assert not self.effects

    def fence(self):
        found, = (self.root / "alert-intents").glob("*.job.json")
        return found.read_bytes()

    def no_replay(self):
        """Put the right record back and make the alert eligible again."""
        fence, job = self.fence(), json.loads(self.original)
        if self.at.is_symlink():
            self.at.unlink()
        self.at.write_bytes(self.original)
        self.at.chmod(0o600)
        starts = list(self.launched)
        cli._spawn_end(self.ns, job["name"], "failed", "recovered", "launch refused",
                       detached=False, drain=False)
        _retry_alert(self.root, self.ns, job)
        assert self.launched == starts and self.fence() == fence
        investigate_alert.check_job(self.root, job)


@pytest.fixture
def world(codex_store, monkeypatch):  # noqa: F811
    return World(codex_store, monkeypatch)


@pytest.mark.parametrize("kind", SWAPS)
def test_record_swapped_while_codex_settings_resolve(world, kind):
    """The trust write reloaded the record by name and changed the replacement."""
    runtime = cli._runtime(world.ns, world.panes)
    before = world.cfg.read_text()
    world.after(runtime, "settings_path", kind)
    assert world.spawn() == cli.REFUSED
    world.untouched()
    assert not world.launched and world.cfg.read_text() == before
    assert not world.panes.sessions()
    world.no_replay()


@pytest.mark.parametrize("kind", SWAPS)
def test_record_swapped_while_the_pane_process_is_read(world, kind):
    world.after(world.panes, "pane_pid", kind)
    assert world.spawn() == cli.REFUSED
    world.untouched()
    # The pane may belong to either record now. It stays, with nothing in it.
    assert not world.launched and len(world.panes.sessions()) == 1 and not world.panes.sent
    world.no_replay()


@pytest.mark.parametrize("kind", SWAPS)
def test_record_swapped_during_the_last_owner_read(world, kind):
    read = world.ns._alert_reader

    def current(item):
        result = read(item)
        if world.panes.sessions():
            world.swap(kind)
        return result
    world.ns._alert_reader = current
    assert world.spawn() == cli.REFUSED
    world.untouched()
    assert not world.launched and len(world.panes.sessions()) == 1
    world.ns._alert_reader = read
    world.no_replay()


@pytest.mark.parametrize("step", ["workspace", "role-settings", "provision", "scope", "launch-lock"])
@pytest.mark.parametrize("kind", ["missing", "malformed", "board", "claim"])
def test_record_swapped_at_another_step(world, step, kind):
    target, name = {
        "workspace": (eph, "write_attended_settings"),
        "role-settings": (cli, "_ensure_job_role_settings"),
        "provision": (cli, "provision_ws"),
        "scope": (cli, "_record_job_scope"),
        "launch-lock": (cli, "_held_admission"),
    }[step]
    world.after(target, name, kind)
    assert world.spawn() == cli.REFUSED
    world.untouched()
    assert not world.launched
    world.no_replay()


@pytest.mark.parametrize("kind", ["missing", "malformed", "board", "claim", "launcher"])
def test_record_swapped_after_a_refused_launch_returns(world, kind):
    """The cleanup of a refusal stopped the daemon and the pane by name."""
    monkeypatch, real = world.monkeypatch, cli._launch
    monkeypatch.setattr(cli, "_weigh_job", lambda *args: (_ for _ in ()).throw(
        eph.Refused("setup refused")))

    def launch(a, *args, **kwargs):
        try:
            return real(a, *args, **kwargs)
        except eph.Refused as error:
            return cli._launch_refused(a, error)
        finally:
            world.swap(kind)
    monkeypatch.setattr(cli, "_launch", launch)
    assert world.spawn() == cli.REFUSED
    world.untouched()
    assert not world.launched
    world.no_replay()


@pytest.mark.parametrize("kind", ["missing", "malformed", "board", "claim"])
def test_record_swapped_during_the_cleanup(world, kind):
    """Before the kill, and after the result is on the record."""
    world.monkeypatch.setattr(cli, "_record_job_scope", lambda *args: (_ for _ in ()).throw(
        eph.Refused("setup refused")))
    world.after(cli, "_spawn_keep_pane", kind)
    world.spawn()
    world.untouched()
    assert not world.launched and len(world.panes.sessions()) == 1


@pytest.mark.parametrize("point", ["start", "hooks", "delivery"])
@pytest.mark.parametrize("kind", ["missing", "malformed", "board", "claim"])
def test_a_swap_after_the_start_is_ambiguous_not_refused(world, point, kind):
    """The job may be running, so the answer is "could not tell" and no receipt
    goes to the replacement. The prompt goes out only while the record is ours."""
    runtime = cli._runtime(world.ns, world.panes)
    target, name = {"start": (runtime, "start"), "hooks": (cli, "_verify_live_hooks"),
                    "delivery": (cli, "_deliver_startup_inbox")}[point]
    sent = []
    deliver = cli._deliver_startup_inbox
    world.monkeypatch.setattr(cli, "_deliver_startup_inbox",
                              lambda *args: sent.append(args[1].name) or deliver(*args))
    world.after(target, name, kind)
    assert world.spawn() == cli.CANNOT_TELL
    world.untouched()
    assert len(world.launched) == 1 and len(sent) == (point == "delivery")
    world.no_replay()


@pytest.mark.parametrize("kind", ["board", "stripped"])
def test_a_crash_is_not_recorded_on_a_replacement(world, kind):
    runtime = cli._runtime(world.ns, world.panes)

    def start(card, session):
        world.launched.append(card)
        world.swap(kind)
        raise OSError("start outcome unknown")
    world.monkeypatch.setattr(runtime, "start", start)
    with pytest.raises(OSError, match="start outcome unknown"):
        world.spawn()
    cli._spawn_after_crash(world.ns, world.ns._ticket, "launch crashed: OSError", updated=False)
    world.untouched()
    assert len(world.launched) == 1


@pytest.mark.parametrize("delivered", [False, True])
@pytest.mark.parametrize("state", [eph.LAUNCHING, eph.ENDING])
def test_a_later_pass_leaves_an_unproved_alert_record_alone(world, state, delivered):
    """The launcher is gone. Recovery and the reaper act by name as well."""
    world.after(world.panes, "pane_pid", "board")
    assert world.spawn() == cli.REFUSED
    job = json.loads(world.at.read_bytes()) | {"state": state}
    if delivered:
        job["delivery"] = {"state": "verified", "at": 1}
    world.at.write_text(json.dumps(job))
    world.swapped = (_bytes(world.at),)
    for line in cli._spawn_recover_launches(world.ns):
        assert "not settled yet" in line
    with pytest.raises(eph.Refused):
        cli._spawn_end(world.ns, job["name"], "failed", "stalled", "launch stalled",
                       detached=False, drain=False)
    with pytest.raises(eph.Refused):
        eph.teardown(world.root, job["name"], kill_session=world.panes.kill_session,
                     session_exists=world.panes.exists)
    world.untouched()
    assert world.panes.exists(f"st-{job['name']}")
    assert (world.root / "crew" / f"{job['name']}.json").exists()


def test_an_ending_keeps_its_evidence_until_the_pane_is_gone(world):
    """A failed kill was swallowed, and the record ended as if it had worked."""
    world.monkeypatch.setattr(cli, "_record_job_scope", lambda *args: (_ for _ in ()).throw(
        eph.Refused("setup refused")))
    killed = world.panes.kill_session

    def stuck(session):
        raise RuntimeError("tmux did not answer")
    world.monkeypatch.setattr(world.panes, "kill_session", stuck)
    world.spawn()
    job = json.loads(world.path.read_bytes())
    assert job["state"] == eph.ENDING and job["result"]["verdict"] == "failed"
    assert os.path.isdir(job["workspace"]) and "torn_down_at" not in job
    assert [r["name"] for r in eph.live(world.root)] == [job["name"]]      # the slot
    world.monkeypatch.setattr(world.panes, "kill_session", killed)
    cli._spawn_end(world.ns, job["name"], None, "", "", detached=False, drain=False)
    assert json.loads(world.path.read_bytes())["state"] == eph.DONE


def test_the_reservation_is_not_spent_on_a_replaced_record(world):
    """The record was replaced while the governor answered, before the fence."""
    world.after(cli, "_spawn_governor_refusal", "board")
    assert world.spawn() == cli.REFUSED
    world.untouched()
    assert not world.launched and not list((world.root / "alert-intents").glob("*.job.json"))


def test_valid_alert_starts_once_with_every_receipt(world):
    starts = []
    runtime = cli._runtime(world.ns, world.panes)
    start = runtime.start

    def started(card, session):
        starts.append(json.loads(world.path.read_bytes())["state"])
        start(card, session)
    world.monkeypatch.setattr(runtime, "start", started)
    assert world.spawn() == cli.OK
    job = json.loads(world.path.read_bytes())
    assert starts == [eph.LAUNCHING] and len(world.launched) == 1 and not world.effects
    assert job["state"] == eph.LIVE and job["delivery"]["state"] == "verified"
    assert job["codex_trust_config"] and job["session_process"]["pid"] == os.getpid()
    assert job["process_scope"] == {"scope": "fixture"}
    investigate_alert.check_job(world.root, job)
    # Nothing of the launch is left behind for the next caller in this process.
    with eph.lock(world.root):
        eph.write(world.root, job | {"alert_graph": "later-writer"})
    assert eph.read(world.root, job["name"])["alert_graph"] == "later-writer"


def test_a_job_that_reports_before_the_launcher_returns_is_kept(world):
    """A running job moves its own record on. That is not a replacement."""
    deliver = cli._deliver_startup_inbox

    def fast(a, card, panes, session):
        result = deliver(a, card, panes, session)
        job = json.loads(world.path.read_bytes())
        world.path.write_text(json.dumps(job | {"state": eph.ENDING, "turns": 1, "result": {
            "verdict": "done", "summary": "x", "cause": "report", "at": 1}}))
        return result
    world.monkeypatch.setattr(cli, "_deliver_startup_inbox", fast)
    assert world.spawn() == cli.OK
    job = json.loads(world.path.read_bytes())
    assert job["state"] == eph.ENDING and job["result"]["verdict"] == "done" and not world.effects


def test_an_owned_refusal_still_cleans_up_its_own_launch(world):
    world.monkeypatch.setattr(cli, "_record_job_scope", lambda *args: (_ for _ in ()).throw(
        eph.Refused("setup refused")))
    assert world.spawn() == cli.REFUSED
    job = json.loads(world.path.read_bytes())
    assert job["state"] == eph.DONE and job["result"]["verdict"] == "failed"
    assert not world.launched and not world.panes.sessions()
    assert ("kill", f"st-{job['name']}") in world.effects
    world.original, world.at = world.path.read_bytes(), world.path
    _retry_alert(world.root, world.ns, job)
    assert not world.launched


@pytest.fixture
def held(world):
    """Custody of a started job, outside the spawn that made it."""
    from shantytown import launch_custody
    assert world.spawn() == cli.OK
    job = json.loads(world.path.read_bytes())
    with launch_custody.hold(world.root, job) as custody:
        custody.reserved = True
        yield world, job, custody


def test_the_check_and_the_write_share_one_lock(held, monkeypatch):
    world, job, custody = held
    seen = []
    for name in ("_read_record", "_write_record"):
        real = getattr(eph, name)
        monkeypatch.setattr(eph, name, lambda *args, _real=real, _name=name, **kw: (
            seen.append((_name, eph.lock_held(world.root))), _real(*args, **kw))[1])
    eph.write(world.root, job | {"turns": 1})
    assert seen[0] == ("_read_record", True) and seen[-1] == ("_write_record", True)
    assert all(locked for _, locked in seen) and not custody.lost
    assert eph.read(world.root, job["name"])["turns"] == 1


def test_a_write_that_changes_the_binding_is_refused_for_good(held):
    world, job, custody = held
    before = world.path.read_bytes()
    with pytest.raises(eph.CustodyRefused, match="would change"):
        eph.write(world.root, job | {"ticket_claim": "other"})
    with pytest.raises(eph.CustodyRefused):
        eph.write(world.root, job)
    with pytest.raises(eph.CustodyRefused):
        eph.read(world.root, job["name"])
    assert world.path.read_bytes() == before and custody.lost


def test_custody_covers_one_job_only(held):
    world, job, custody = held
    other = dict(job, name="eph-triage-other-1", alert_graph="other")
    eph.write(world.root, other)
    assert eph.read(world.root, other["name"]) == other and not custody.lost
