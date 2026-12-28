"""Offline last-job handoffs through the file inbox."""
from concurrent.futures import ThreadPoolExecutor
import json
from types import SimpleNamespace

import pytest

from shantytown import cli, disk, ephemeral as eph, halt, host_admission, pool_refill
from shantytown import quiet_time, ready_capacity
from shantytown.inbox import FilesInbox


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


def job(root, number):
    name = f"eph-task-{number:06d}"
    eph.write(root, dict(name=name, state=eph.LIVE, job="task", administrator="boss",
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
    assert len(wakes) == 1 and wakes[0][0] == "st-boss"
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


@pytest.mark.parametrize("change", ["launch", "ticket", "halt"])
def test_recheck_when_capacity_changes_during_admission(pool, monkeypatch, change):
    root, box, wakes = pool

    def change_pool(*_):
        with eph.lock(root):
            if change == "launch":
                job(root, 2)
            elif change == "ticket":
                eph.queue_dir(root).mkdir(exist_ok=True)
                (eph.queue_dir(root) / (eph.TICKET_PREFIX + "2.json")).write_text("{}")
            else:
                halt.set_halt(root, by="boss", reason="maintenance")
        return True

    monkeypatch.setattr(pool_refill, "_admitted", change_pool)
    end(root, job(root, 1))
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
