"""Offline last-job handoffs through the file inbox."""
from concurrent.futures import ThreadPoolExecutor
import json
from types import SimpleNamespace

import pytest

from shantytown import cli, disk, ephemeral as eph, halt, host_admission, pool_refill
from shantytown import dream_drain, quiet_time, ready_capacity
from shantytown.inbox import FilesInbox
from shantytown.attribution import attribute, ST_JOB_RESULT


@pytest.fixture
def pool(tmp_path, monkeypatch):
    (tmp_path / "crew").mkdir()
    (tmp_path / "crew/boss.json").write_text('{"role":"administrator","pane":"st-boss"}')
    (tmp_path / "shantytown.toml").write_text(
        "[ephemeral]\nmax_agents = 3\nunattended = false\n")
    monkeypatch.setenv("SHANTY_BACKEND", "files")
    monkeypatch.setattr(disk, "read", lambda *_: SimpleNamespace(refusal=lambda: ""))
    monkeypatch.setattr(host_admission, "read", lambda *_: SimpleNamespace(refusal=""))
    wakes = []
    monkeypatch.setattr(cli, "_panes", lambda _: SimpleNamespace(
        exists=lambda _: True, send=lambda pane, body: wakes.append((pane, body))))
    return tmp_path, FilesInbox(tmp_path / "inbox"), wakes


def job(root, number, admin="boss"):
    name = f"eph-task-{number:06d}"
    eph.write(root, dict(name=name, state=eph.LIVE, job="task", administrator=admin,
                         harness="codex", item=f"example-{number}", workspace=None))
    return name


def end(root, name):
    return eph.teardown(root, name, kill_session=lambda _: None)


def test_concurrent_release_restart_and_next_period(pool):
    root, box, wakes = pool
    names = [job(root, n) for n in (1, 2)]
    with ThreadPoolExecutor(max_workers=2) as workers:
        results = list(workers.map(lambda name: end(root, name), names))
    msg, = box.unread("boss")
    assert "0 live, 0 queued, 3 free slots" in msg.body
    assert wakes == [("st-boss", attribute(msg.body, ST_JOB_RESULT))]
    for rec in results:
        end(root, rec["name"])
    end(root, job(root, 3))
    assert FilesInbox(root / "inbox").unread("boss") == [msg]
    assert len(wakes) == 1
    box.mark_read("boss", [msg.id])
    end(root, job(root, 4))
    assert len(wakes) == 2 and box.unread("boss")[0].id != msg.id


@pytest.mark.parametrize("hold", ["halt", "gaming", "draining", "paused", "governor",
                                  "ticket", "marker", "launch", "owner", "corrupt"])
def test_no_refill(pool, monkeypatch, hold):
    root, box, wakes = pool
    name = job(root, 1)
    if hold == "halt":
        halt.set_halt(root, by="boss", reason="maintenance")
    elif hold == "gaming":
        monkeypatch.setattr(quiet_time, "read", lambda _: SimpleNamespace(held=True))
    elif hold in ("draining", "paused"):
        eph.pool_path(root).write_text(json.dumps({hold: True}))
    elif hold == "governor":
        monkeypatch.setattr(pool_refill, "_admitted", lambda *_: False)
    elif hold == "ticket":
        eph.queue_dir(root).mkdir(exist_ok=True)
        (eph.queue_dir(root) / (eph.TICKET_PREFIX + "1.json")).write_text("{}")
    elif hold == "marker":
        ready_capacity.directory(root).mkdir(parents=True)
        (ready_capacity.directory(root) / "offer.json").write_text("{}")
    elif hold == "launch":
        eph.write(root, dict(name=job(root, 2), state=eph.LAUNCHING))
    elif hold == "owner":
        (root / "crew/boss.json").write_text('{"role":"worker"}')
    else:
        (eph.ledger_dir(root) / "eph-task-000002.json").write_text("{")
    assert end(root, name)["state"] == eph.DONE
    assert not box.unread("boss") and not wakes


def test_uncertain_send_is_never_repeated(pool, monkeypatch, capsys):
    root, box, wakes = pool
    attempts = []

    def refuse(*args, **kwargs):
        attempts.append(args)
        raise TimeoutError

    monkeypatch.setattr(FilesInbox, "deliver_once", refuse)
    name = job(root, 1)
    assert end(root, name)["state"] == eph.DONE
    assert "unconfirmed" in capsys.readouterr().err
    end(root, name)
    end(root, job(root, 2))
    assert len(attempts) == 1 and not wakes


@pytest.mark.parametrize("change", ["launch", "ticket", "halt", "gaming", "unknown", "weekly"])
def test_recheck_when_capacity_changes_during_admission(pool, monkeypatch, change):
    root, box, wakes = pool

    def change_pool(*_):
        with eph.lock(root):
            if change == "launch":
                job(root, 2)
            elif change == "ticket":
                eph.queue_dir(root).mkdir(exist_ok=True)
                (eph.queue_dir(root) / (eph.TICKET_PREFIX + "2.json")).write_text("{}")
            elif change == "weekly":
                monkeypatch.setattr(dream_drain, "active", lambda _: (None, {"codex": True}))
            elif change in ("gaming", "unknown"):
                monkeypatch.setattr(quiet_time, "read", lambda _: SimpleNamespace(
                    held=change == "gaming", launch_unknown=change == "unknown"))
            else:
                halt.set_halt(root, by="boss", reason="maintenance")
        return True

    monkeypatch.setattr(pool_refill, "_admitted", change_pool)
    end(root, job(root, 1))
    assert not list(eph.ledger_dir(root).glob("pool-refill*.json"))
    assert not box.unread("boss") and not wakes


def test_local_governor_refuses_without_fleet_census(pool, monkeypatch):
    root, _, _ = pool
    cfg = SimpleNamespace(governor=SimpleNamespace(active=True), host_name="local")
    monkeypatch.setattr(cli, "_local_governors", lambda _: (cfg, {}))
    probes = []

    def evaluate(*, persist):
        probes.append(persist)
        return SimpleNamespace(signal_lost=False, frozen=False, drains=True)

    monkeypatch.setattr(cli, "_governor_for",
                        lambda *_: ("codex", SimpleNamespace(evaluate=evaluate), None))
    assert not pool_refill._admitted(SimpleNamespace(root=root), cfg, "boss", "codex")
    assert probes == [False]


def test_demoted_local_card_gets_no_wake_without_graph_roster(pool, monkeypatch):
    root, box, wakes = pool
    monkeypatch.setenv("SHANTY_REGISTRY", "quipu")
    monkeypatch.setattr(cli.QuipuRegistry, "all", lambda *_: pytest.fail("roster read"))
    original = FilesInbox.deliver_once

    def deliver(*args, **kwargs):
        msg = original(*args, **kwargs)
        (root / "crew/boss.json").write_text('{"role":"worker","pane":"other"}')
        return msg

    monkeypatch.setattr(FilesInbox, "deliver_once", deliver)
    end(root, job(root, 1))
    assert len(box.unread("boss")) == 1
    assert not wakes


@pytest.mark.parametrize("stage", ["lookup", "delivery", "pane"])
@pytest.mark.parametrize("change", ["rotation", "retirement", "freeze", "missing"])
def test_revalidate_refill_route(pool, monkeypatch, stage, change):
    root, box, wakes = pool
    end(root, job(root, 1))
    previous, = box.unread("boss")
    box.mark_read("boss", [previous.id])
    wakes.clear()
    path = eph.ledger_dir(root) / "pool-refill-files-boss.json"
    card = root / "crew/boss.json"
    frozen = False

    def change_route():
        nonlocal frozen
        if change == "freeze":
            frozen = True
        elif change == "missing":
            card.unlink()
        else:
            data = json.loads(card.read_text())
            if change == "rotation":
                data["pane"] = "replacement"
            else:
                data["retired"] = True
            card.write_text(json.dumps(data))

    def admit(*_):
        if eph.lock_held(root):
            pytest.fail("governor evaluated under ledger lock")
        return not frozen

    monkeypatch.setattr(pool_refill, "_admitted", admit)
    if stage == "pane":
        panes = cli._panes(None)
        panes.exists = lambda _: change_route() or True
        monkeypatch.setattr(cli, "_panes", lambda _: panes)
    else:
        method = "get_message" if stage == "lookup" else "deliver_once"
        original = getattr(FilesInbox, method)

        def intercept(*args, **kwargs):
            result = original(*args, **kwargs)
            change_route()
            return result

        monkeypatch.setattr(FilesInbox, method, intercept)

    end(root, job(root, 2))
    assert not wakes
    receipt = json.loads(path.read_text())["receipt"]
    if stage == "lookup":
        assert receipt == previous.id and not box.unread("boss")
    else:
        delivered, = box.unread("boss")
        assert receipt == delivered.id


@pytest.mark.parametrize("read", [True, False])
def test_successor_has_independent_receipt(pool, read):
    root, box, wakes = pool
    first = root / "crew/boss.json"
    second = root / "crew/next.json"
    end(root, job(root, 1))
    msg, = box.unread("boss")
    if read:
        box.mark_read("boss", [msg.id])
    first.unlink()
    second.write_text('{"role":"administrator","pane":"st-next"}')
    end(root, job(root, 2, "next"))
    end(root, job(root, 3, "next"))
    assert len(box.unread("next")) == 1
    assert [pane for pane, _ in wakes] == ["st-boss", "st-next"]
    second.unlink()
    first.write_text('{"role":"administrator","pane":"st-boss"}')
    end(root, job(root, 4))
    assert len(wakes) == (3 if read else 2)


@pytest.mark.parametrize("first,second", [("files", "forgejo"), ("forgejo", "files")])
def test_file_aliases_share_one_request(pool, monkeypatch, first, second):
    root, box, wakes = pool
    monkeypatch.setenv("SHANTY_BACKEND", first)
    end(root, job(root, 1))
    msg, = box.unread("boss")
    monkeypatch.setenv("SHANTY_BACKEND", second)
    end(root, job(root, 2))
    assert box.unread("boss") == [msg]
    assert len(wakes) == 1
    box.mark_read("boss", [msg.id])
    end(root, job(root, 3))
    assert len(box.unread("boss")) == 1 and len(wakes) == 2


@pytest.mark.parametrize("confirmed", [True, False])
def test_legacy_forgejo_claim_still_blocks_files(pool, confirmed):
    root, box, wakes = pool
    name = job(root, 1)
    claim = dict(key="pool-refill:old", admin="boss", backend="forgejo")
    if confirmed:
        claim["receipt"] = box.deliver_once("boss", "old", claim["key"]).id
    path = eph.ledger_dir(root) / "pool-refill-forgejo-boss.json"
    path.write_text(json.dumps(claim))
    end(root, name)
    assert json.loads(path.read_text()) == claim
    assert len(box.unread("boss")) == int(confirmed) and not wakes


def test_inbox_construction_pins_backend(pool, monkeypatch):
    root, box, wakes = pool
    make = cli._inbox

    def rotate(args, default):
        monkeypatch.setenv("SHANTY_BACKEND", "br")
        return make(args, default)

    monkeypatch.setattr(cli, "_inbox", rotate)
    end(root, job(root, 1))
    assert len(box.unread("boss")) == len(wakes) == 1


@pytest.mark.parametrize("legacy", [None, "seed", "message-graph", "unconfirmed"])
def test_backend_rotation_preserves_pending_receipts(pool, monkeypatch, legacy):
    from shantytown.sd import SdTracker

    root, box, wakes = pool

    sent = []

    def create(self, title, *, delivery_key, assignee, **fields):
        sent.append(SimpleNamespace(id="seed-1", title=title, assignee=assignee, status="open"))
        return sent[-1]

    def receipts(self, me, ids):
        assert me == "boss" and ids == ["seed-1"]
        return SimpleNamespace(exact=lambda: sent)

    monkeypatch.setattr(SdTracker, "create_inbox_message", create)
    monkeypatch.setattr(SdTracker, "inbox_receipts", receipts)
    windows = []

    def send(self, to, body, **kwargs):
        windows.append(dict(id="msg-1", to=to, text=body))
        return SimpleNamespace(exact=lambda: windows[-1])

    monkeypatch.setattr(SdTracker, "send_message", send)
    monkeypatch.setattr(SdTracker, "get_message",
                        lambda self, key: SimpleNamespace(exact=lambda: windows[0]))
    config = root / "shantytown.toml"
    original = config.read_text()
    ledger = eph.ledger_dir(root)
    old_path = ledger / "pool-refill-seeds-boss.json"
    for number, backend in enumerate(("files", "seeds", "forgejo", "seeds", "seeds", "seeds"), 1):
        store = "message-graph" if number in (4, 6) else "seed"
        config.write_text(original + f'[inbox]\nstore = "{store}"\n')
        monkeypatch.setenv("SHANTY_BACKEND", backend)
        end(root, job(root, number))
        if number == 1 and legacy == "unconfirmed":
            old_path.write_text(json.dumps(dict(admin="boss", backend="seeds", key="old")))
        if (number == 2 and legacy == "seed") or (number == 4 and legacy == "message-graph"):
            # Simulate restart with a receipt written before the stores split.
            path = ledger / f"pool-refill-{store}-boss.json"
            row = json.loads(path.read_text())
            old_path.write_text(json.dumps(dict(row, backend="seeds")))
            path.unlink()
    assert len(box.unread("boss")) == 1
    assert len(sent) == len(windows) == int(legacy != "unconfirmed")
    assert len(wakes) == (1 if legacy == "unconfirmed" else 3)


@pytest.mark.parametrize("backend", ["beads", "br", None])
def test_unsupported_tracker_never_claims(pool, monkeypatch, capsys, backend):
    from shantytown.br import BrTracker
    from shantytown.inbox import TrackerInbox

    root, box, wakes = pool
    if backend:
        monkeypatch.setenv("SHANTY_BACKEND", backend)
    else:
        monkeypatch.delenv("SHANTY_BACKEND")
    raw = cli._inbox(SimpleNamespace(root=root), default="beads").raw
    assert isinstance(raw, TrackerInbox) and type(raw._tracker) is BrTracker
    monkeypatch.setattr(BrTracker, "create", lambda *_a, **_kw: pytest.fail("unkeyed write"))
    end(root, job(root, 1))
    assert not list(eph.ledger_dir(root).glob("pool-refill*.json"))
    assert f"{backend or 'beads'} unsupported" in capsys.readouterr().err
    assert not box.unread("boss") and not wakes


@pytest.mark.parametrize("stage", ["claim", "delivery", "pane"])
@pytest.mark.parametrize("hold", ["quiet", "weekly", "unknown", "error", "paused"])
def test_late_hold(pool, monkeypatch, stage, hold):
    root, box, wakes = pool
    path = eph.ledger_dir(root) / "pool-refill-files-boss.json"
    write = pool_refill.write_json_atomic
    deliver = FilesInbox.deliver_once

    def flip():
        if hold == "paused":
            eph.pool_path(root).write_text('{"paused":true}')
        elif hold == "weekly":
            patch.setattr(dream_drain, "active", lambda _: (None, {"codex": True}))
        else:
            def read(_):
                if hold == "error":
                    raise OSError
                return SimpleNamespace(held=hold == "quiet", launch_unknown=hold == "unknown")
            patch.setattr(quiet_time, "read", read)

    def reserve(target, row):
        write(target, row)
        if target == path and "receipt" not in row:
            flip()

    def send(*args, **kwargs):
        msg = deliver(*args, **kwargs)
        flip()
        return msg

    with monkeypatch.context() as patch:
        if stage == "claim":
            patch.setattr(pool_refill, "write_json_atomic", reserve)
        elif stage == "delivery":
            patch.setattr(FilesInbox, "deliver_once", send)
        else:
            panes = cli._panes(None)
            panes.exists = lambda _: flip() or True
            patch.setattr(cli, "_panes", lambda _: panes)
        end(root, job(root, 1))
    assert not wakes
    if stage == "claim":
        assert not path.exists() and not box.unread("boss")
    else:
        msg, = box.unread("boss")
        assert json.loads(path.read_text())["receipt"] == msg.id
    eph.pool_path(root).unlink(missing_ok=True)
    end(root, job(root, 2))
    assert len(box.unread("boss")) == 1
    assert len(wakes) == 1


def test_cancelled_claim_restores_read_receipt(pool, monkeypatch):
    root, box, wakes = pool
    end(root, job(root, 1))
    msg, = box.unread("boss")
    box.mark_read("boss", [msg.id])
    path = eph.ledger_dir(root) / "pool-refill-files-boss.json"
    previous = json.loads(path.read_text())
    write = pool_refill.write_json_atomic

    def reserve(target, row):
        write(target, row)
        if "receipt" not in row:
            halt.set_halt(root, by="boss", reason="maintenance")

    monkeypatch.setattr(pool_refill, "write_json_atomic", reserve)
    end(root, job(root, 2))
    assert json.loads(path.read_text()) == previous
    assert not box.unread("boss") and len(wakes) == 1


def test_advance_notice_does_not_repeat_last_release_wake(pool):
    from shantytown import config, notice_bundle

    root, box, wakes = pool
    with (root / "shantytown.toml").open("a") as settings:
        settings.write('[notice_bundle]\nagents = ["boss"]\ncount = 1\n')
    cfg = config.load(root)
    name = job(root, 1)
    notice_bundle.pool_refill(root, cfg)
    assert not wakes and not box.unread("boss")
    end(root, name)
    notice_bundle.pool_refill(root, cfg)
    end(root, name)
    msg, = box.unread("boss")
    (pane, body), = wakes
    assert pane == "st-boss" and body.startswith(attribute(msg.body, ST_JOB_RESULT) + " [notice ")


def test_lost_receipt_recovers_on_concurrent_release(pool, monkeypatch, capsys):
    root, box, wakes = pool
    deliver = FilesInbox.deliver_once
    attempts = []

    def lose_reply(*args, **kwargs):
        attempts.append(deliver(*args, **kwargs))
        raise TimeoutError("private diagnostic")

    monkeypatch.setattr(FilesInbox, "deliver_once", lose_reply)
    assert end(root, job(root, 1))["state"] == eph.DONE
    assert "private diagnostic" not in capsys.readouterr().err
    msg, = box.unread("boss")
    assert not wakes
    names = [job(root, n) for n in (2, 3)]
    with ThreadPoolExecutor(max_workers=2) as workers:
        results = list(workers.map(lambda name: end(root, name), names))
    assert all(rec["state"] == eph.DONE for rec in results)
    end(root, job(root, 4))
    assert attempts == box.unread("boss") == [msg]
    assert wakes == [("st-boss", attribute(msg.body, ST_JOB_RESULT))]
    path = eph.ledger_dir(root) / "pool-refill-files-boss.json"
    assert json.loads(path.read_text())["receipt"] == msg.id


def test_missing_pane_recovers_once(pool, monkeypatch):
    root, box, wakes = pool
    with monkeypatch.context() as patch:
        patch.setattr(cli, "_panes", lambda _: SimpleNamespace(exists=lambda _: False))
        end(root, job(root, 1))
    msg, = box.unread("boss")
    end(root, job(root, 2))
    end(root, job(root, 3))
    assert box.unread("boss") == [msg]
    assert wakes == [("st-boss", attribute(msg.body, ST_JOB_RESULT))]


@pytest.mark.parametrize("queued", [True, False])
def test_unconfirmed_pane_keeps_custody(pool, monkeypatch, queued, capsys):
    from shantytown.tmux import PaneSubmissionUnverified

    root, box, wakes = pool

    def send(pane, body):
        wakes.append((pane, body))
        if queued:
            raise PaneSubmissionUnverified("private queued input")
        raise OSError("private interruption")

    monkeypatch.setattr(cli, "_panes", lambda _: SimpleNamespace(exists=lambda _: True, send=send))
    assert end(root, job(root, 1))["state"] == eph.DONE
    end(root, job(root, 2))
    msg, = box.unread("boss")
    assert wakes == [("st-boss", attribute(msg.body, ST_JOB_RESULT))]
    assert "private" not in capsys.readouterr().err
    path = eph.ledger_dir(root) / "pool-refill-files-boss.json"
    assert json.loads(path.read_text())["wake"] == "unconfirmed"


@pytest.mark.parametrize("change", ["none", "body", "sender", "read", "legacy"])
def test_interrupted_receipt_write(pool, monkeypatch, change, capsys):
    root, box, wakes = pool
    path = eph.ledger_dir(root) / "pool-refill-files-boss.json"
    write = pool_refill.write_json_atomic

    def interrupt(target, row):
        if "receipt" in row:
            raise OSError("private write error")
        write(target, row)

    with monkeypatch.context() as patch:
        patch.setattr(pool_refill, "write_json_atomic", interrupt)
        assert end(root, job(root, 1))["state"] == eph.DONE
    msg, = box.unread("boss")
    claim = json.loads(path.read_text())
    assert "receipt" not in claim and not wakes
    if change == "legacy":
        path.write_text(json.dumps({k: claim[k] for k in ("key", "admin", "backend")}))
    if change in ("body", "sender"):
        stored = box._path(msg.id)
        data = json.loads(stored.read_text())
        data["frm" if change == "sender" else "body"] = "private mismatch"
        stored.write_text(json.dumps(data))
    if change == "read":
        box.mark_read("boss", [msg.id])
    end(root, job(root, 2))
    assert "private" not in capsys.readouterr().err
    if change in ("body", "sender"):
        assert json.loads(path.read_text()) == claim and not wakes
    else:
        current, = box.unread("boss")
        assert (current.id != msg.id) == (change == "read")
        assert json.loads(path.read_text())["receipt"] == current.id
        assert wakes == [("st-boss", attribute(current.body, ST_JOB_RESULT))]


@pytest.mark.parametrize("route", ["seed", "message-graph"])
def test_remote_lost_reply_uses_original_marker(pool, monkeypatch, route):
    from shantytown.sd import SdTracker

    root, _, wakes = pool
    monkeypatch.setenv("SHANTY_BACKEND", "seeds")
    with (root / "shantytown.toml").open("a") as settings:
        settings.write(f'[inbox]\nstore = "{route}"\n')
    rows = []

    def create(self, title, **kwargs):
        rows.append(SimpleNamespace(id="seed-1", assignee="boss", title=title, status="open"))
        raise TimeoutError

    def send(self, to, body, **kwargs):
        rows.append(dict(id="msg-1", to=to, text=body, **kwargs))
        raise TimeoutError

    def lookup(self, me, *args, **kwargs):
        assert me == "boss"
        return SimpleNamespace(exact=lambda: rows)

    monkeypatch.setattr(SdTracker, "create_inbox_message", create)
    monkeypatch.setattr(SdTracker, "send_message", send)
    monkeypatch.setattr(SdTracker, "inbox_delivery", lookup)
    monkeypatch.setattr(SdTracker, "list_messages", lookup)
    end(root, job(root, 1))
    assert len(rows) == 1 and not wakes
    end(root, job(root, 2))
    assert len(rows) == len(wakes) == 1
    path = eph.ledger_dir(root) / f"pool-refill-{route}-boss.json"
    assert json.loads(path.read_text())["wake"] == "sent"


@pytest.mark.parametrize("first", ["release", "sweep", "inflight"])
def test_one_idle_wake_per_refill_episode(pool, monkeypatch, first):
    from shantytown import config, notice_bundle as notices

    root, box, wakes = pool
    with (root / "shantytown.toml").open("a") as stream:
        stream.write('[notice_bundle]\nagents = ["boss"]\ncount = 1\n')
    cfg = config.load(root)

    def sweep():
        notices.pool_refill(root, cfg)
        notices.sweep(root, cfg.notice_bundle, (None, None, send))

    def send(to, body):
        wakes.append((to, body))
        return True

    name = job(root, 1)
    sweep()
    assert len(wakes) == 1 and "1/3 slots" in wakes.pop()[1]
    if first == "sweep":
        request = pool_refill.request

        def sweep_first(root, rec):
            sweep()
            request(root, rec)

        monkeypatch.setattr(pool_refill, "request", sweep_first)
    if first == "inflight":
        def during_send(to, body):
            sweep()
            send(to, body)

        monkeypatch.setattr(cli, "_panes", lambda _: SimpleNamespace(
            exists=lambda _: True, send=during_send))
    end(root, name)
    sweep()
    assert len(box.unread("boss")) == 1
    assert len(wakes) == 1, wakes


@pytest.mark.parametrize("outcome", [False, None, True])
def test_idle_claim_receipt_and_independent_failure(pool, monkeypatch, outcome):
    from contextlib import closing
    from shantytown import config, notice_bundle as notices
    from shantytown.tmux import PaneSubmissionUnverified

    root, box, wakes = pool
    with (root / "shantytown.toml").open("a") as stream:
        stream.write('[notice_bundle]\nagents = ["boss"]\ncount = 1\n')
    cfg = config.load(root)

    def attempt(to, body):
        wakes.append(body)
        if outcome is None:
            raise PaneSubmissionUnverified("submission uncertain")

    monkeypatch.setattr(cli, "_panes", lambda _: SimpleNamespace(
        exists=lambda _: outcome is not False, send=attempt))
    name = job(root, 1)
    notices.pool_refill(root, cfg)
    with closing(notices.connect(root)) as db, db:
        db.execute("""INSERT INTO notices (id,recipient,kind,heading,line,created,urgent)
                      VALUES ('failure','boss','result','Needs a decision','job failed',1,1)""")
    end(root, name)
    msg, = box.unread("boss")
    with closing(notices.connect(root)) as db:
        row, = db.execute("SELECT * FROM notices WHERE kind='refill'")
        assert row["state"] == {False: "pending", None: "UNKNOWN", True: "sent"}[outcome]
        if outcome is not False:
            assert row["line"] == msg.body
        assert db.execute("SELECT state FROM notices WHERE id='failure'").fetchone()[0] == "pending"
    notices.pool_refill(root, cfg)
    notices.sweep(root, cfg.notice_bundle, (None, None, lambda _, body: wakes.append(body) or True))
    assert len(wakes) == 2
    assert sum("job failed" in body for body in wakes) == 1
    assert box.unread("boss") == [msg]


def test_idle_wake_keeps_the_planner_request(pool):
    from contextlib import closing
    from shantytown import config, notice_bundle as notices

    root, box, wakes = pool
    (root / "crew/plan.json").write_text('{"role":"lead","pane":"st-plan"}')
    with (root / "shantytown.toml").open("a") as stream:
        stream.write('[notice_bundle]\nagents = ["boss", "plan"]\n'
                     '[triage]\nrecipient_role = "lead"\n')
    name = job(root, 1)
    notices.pool_refill(root, config.load(root))

    def planned():
        with closing(notices.connect(root)) as db:
            return [tuple(row) for row in db.execute(
                "SELECT id, line, state FROM notices WHERE recipient='plan'")]

    before = planned()
    assert len(before) == 1 and before[0][2] == "pending"
    end(root, name)
    assert planned() == before
    assert len(box.unread("boss")) == len(wakes) == 1


@pytest.mark.parametrize("seen", [True, False])
def test_prompt_receipt_settles_an_unconfirmed_idle_wake(pool, monkeypatch, seen):
    from contextlib import closing
    import io
    from shantytown import config, notice_bundle as notices
    from shantytown.tmux import PaneSubmissionUnverified

    root, box, wakes = pool
    with (root / "shantytown.toml").open("a") as stream:
        stream.write('[notice_bundle]\nagents = ["boss"]\n')

    def send(pane, body):
        wakes.append(body)
        raise PaneSubmissionUnverified("submission uncertain")

    monkeypatch.setattr(cli, "_panes", lambda _: SimpleNamespace(exists=lambda _: True, send=send))
    end(root, job(root, 1))
    body, = wakes
    shown = []

    def turn(prompt):
        event = dict(hook_event_name="UserPromptSubmit", session_id="s1", prompt=prompt)
        notices.on_turn(root, "boss", lambda _, text: shown.append(text) or True,
                        receipt=notices.prompt_receipt(io.StringIO(json.dumps(event))))

    turn(body if seen else "unrelated")
    with closing(notices.connect(root)) as db, db:
        db.execute("UPDATE notices SET attempted=attempted-600")
    turn("later")
    assert len(wakes) == 1 and len(box.unread("boss")) == 1
    assert len(shown) == int(not seen)
