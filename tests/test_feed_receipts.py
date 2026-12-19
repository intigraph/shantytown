import json

import pytest

from shantytown.feed_audit import (FeedAudit, START_UNACKNOWLEDGED,
                                    codex_turn_starts)


def _codex_event(path, payload):
    with path.open("a") as f:
        f.write(json.dumps({"type": "event_msg", "payload": payload}) + "\n")


def test_matching_codex_turn_is_the_receipt(tmp_path):
    sessions = tmp_path / "sessions"
    sessions.mkdir()
    rollout = sessions / "rollout.jsonl"
    _codex_event(rollout, {"type": "task_started", "turn_id": "turn-1"})
    _codex_event(rollout, {"type": "item_completed", "turn_id": "turn-1",
                          "item": {"type": "UserMessage", "content": [
                              {"text": "work\n[st serve:s1 worker:muldoon]"}]}})
    assert codex_turn_starts(sessions) == {("s1", "muldoon")}


def test_marker_without_task_started_and_wrong_worker_do_not_ack(tmp_path):
    sessions = tmp_path / "sessions"
    sessions.mkdir()
    rollout = sessions / "rollout.jsonl"
    _codex_event(rollout, {"type": "item_completed", "turn_id": "missing",
                          "item": {"type": "UserMessage", "content": [
                              {"text": "[st serve:s1 worker:muldoon]"}]}})
    assert codex_turn_starts(sessions) == set()


def test_no_receipt_becomes_start_unacknowledged(tmp_path, monkeypatch):
    audit = FeedAudit(tmp_path, window_id="w")
    monkeypatch.setattr("shantytown.feed_audit.time.time", lambda: 10.0)
    audit.record("w", leg="delivery", worker="muldoon", item="aegis-x",
                 serve_id="s1", state="input_sent", acted_on=True)
    assert audit.reconcile_turn_starts(set(), now=41.0, timeout_s=30) == ["s1"]
    rows = [json.loads(x) for x in audit.path.read_text().splitlines()]
    assert rows[-1]["state"] == START_UNACKNOWLEDGED
    assert rows[-1]["acted_on"] is False and rows[-1]["refused"] is True


def test_late_receipt_cannot_revive_terminal_serve(tmp_path, monkeypatch):
    audit = FeedAudit(tmp_path, window_id="w")
    monkeypatch.setattr("shantytown.feed_audit.time.time", lambda: 10.0)
    audit.record("w", leg="delivery", worker="muldoon", item="aegis-x",
                 serve_id="s1", state="input_sent", acted_on=True)
    audit.reconcile_turn_starts(set(), now=41.0, timeout_s=30)
    audit.reconcile_turn_starts({("s1", "muldoon")}, now=42.0, timeout_s=30)
    rows = [json.loads(x) for x in audit.path.read_text().splitlines()]
    assert rows[-1]["state"] == "late_turn_started"
    assert rows[-1]["refused"] is True


def test_matching_receipt_advances_exactly_once(tmp_path, monkeypatch):
    audit = FeedAudit(tmp_path, window_id="w")
    monkeypatch.setattr("shantytown.feed_audit.time.time", lambda: 10.0)
    audit.record("w", leg="delivery", worker="muldoon", item="aegis-x",
                 serve_id="s1", state="input_sent", acted_on=True)
    receipt = {("s1", "muldoon")}
    audit.reconcile_turn_starts(receipt, now=11.0)
    audit.reconcile_turn_starts(receipt, now=12.0)
    rows = [json.loads(x) for x in audit.path.read_text().splitlines()]
    assert [r["state"] for r in rows].count("turn_started") == 1


def test_recovery_links_once_pages_once_and_rearms_on_turn(tmp_path):
    audit = FeedAudit(tmp_path)
    pages = []
    def page(message):
        pages.append(message)
        return 'admin'
    def failed(sid, retry_of=''):
        audit.record('w', leg='delivery', worker='worker', item='work',
                     serve_id=sid, state='input_sent', retry_of=retry_of)
        audit.record('w', leg='receipt', worker='worker', item='work',
                     serve_id=sid, state=START_UNACKNOWLEDGED, retry_of=retry_of)
    failed('s1')
    assert audit.recoveries('w', page=page)['worker']['serve_id'] == 's1'
    assert not pages
    audit.record('w', leg='delivery', worker='worker', item='work',
                 serve_id='s2', state='input_sent', retry_of='s1')
    assert audit.recoveries('w', page=page) == {}
    audit.record('w', leg='receipt', worker='worker', item='work',
                 serve_id='s2', state=START_UNACKNOWLEDGED, retry_of='s1')
    assert audit.recoveries('w', page=page)['worker']['serve_id'] == 's2'
    audit.recoveries('w', page=page)
    assert len(pages) == 1
    assert all(value in pages[0] for value in ['worker', 'work', '2 serves', 's2'])
    assert 'st_feed_start_unacknowledged_total{worker="worker"} 2' in audit.metrics()
    audit.reconcile_turn_starts({('s2', 'worker')})
    assert audit.recoveries('w', page=page) == {}
    failed('s3')
    failed('s4')
    audit.recoveries('w', page=page)
    assert len(pages) == 2


def test_ephemeral_failures_never_recovered_or_paged(tmp_path):
    audit = FeedAudit(tmp_path)
    for sid in ['s1', 's2']:
        audit.record('w', leg='receipt', worker='eph-task-abcdef', item='work',
                     serve_id=sid, state=START_UNACKNOWLEDGED)
    def page(_):
        raise AssertionError('ephemeral page')
    assert audit.recoveries('w', page=page) == {}


def test_stopped_workers_do_not_timeout_recover_page_or_export(tmp_path):
    from shantytown.stopped import FilesStops
    audit = FeedAudit(tmp_path)
    audit.record('w', leg='delivery', worker='worker', item='work',
                 serve_id='sent', state='input_sent')
    for sid in ('old-1', 'old-2'):
        audit.record('w', leg='receipt', worker='worker', item='work',
                     serve_id=sid, state=START_UNACKNOWLEDGED)
    FilesStops(tmp_path / 'stopped').record('worker', 1)
    before = audit.rows()
    assert audit.reconcile_turn_starts(set(), now=10**12) == []
    assert audit.recoveries('w', page=lambda _: pytest.fail('stopped page')) == {}
    assert audit.metrics() == ''
    assert audit.rows() == before


def test_restart_discards_old_failures_and_old_input(tmp_path, monkeypatch):
    import os
    audit = FeedAudit(tmp_path)
    clock = [10.0]
    monkeypatch.setattr('shantytown.feed_audit.time.time', lambda: clock[0])
    for sid in ('old-1', 'old-2'):
        audit.record('w', leg='receipt', worker='worker', item='work',
                     serve_id=sid, state=START_UNACKNOWLEDGED)
    audit.record('w', leg='delivery', worker='worker', item='work',
                 serve_id='old-input', state='input_sent')
    stamp = tmp_path / 'launched/worker.json'
    stamp.parent.mkdir()
    stamp.write_text('{}')
    os.utime(stamp, (20, 20))
    assert audit.reconcile_turn_starts(set(), now=100) == []
    pages = []
    assert audit.recoveries('w', page=pages.append) == {}
    clock[0] = 30
    audit.record('w', leg='receipt', worker='worker', item='work',
                 serve_id='new-1', state=START_UNACKNOWLEDGED)
    assert audit.recoveries('w', page=pages.append)['worker']['serve_id'] == 'new-1'
    assert pages == []
    audit.record('w', leg='receipt', worker='worker', item='work',
                 serve_id='new-2', state=START_UNACKNOWLEDGED)
    audit.recoveries('w', page=pages.append)
    assert len(pages) == 1 and '2 serves' in pages[0]
    assert 'old-' not in pages[0]


def test_obsolete_items_do_not_count_and_page_is_compact(tmp_path):
    audit = FeedAudit(tmp_path)
    for i in range(300):
        audit.record('w', leg='receipt', worker='worker', item='closed',
                     serve_id=f'closed-{i}', state=START_UNACKNOWLEDGED)
    for i in range(37):
        audit.record('w', leg='receipt', worker='worker', item='owned',
                     serve_id=f'current-{i}', state=START_UNACKNOWLEDGED)
    pages = []
    result = audit.recoveries('w', page=pages.append,
                              item_current=lambda w, item: item == 'owned')
    assert result['worker']['item'] == 'owned'
    assert len(pages) == 1
    assert '37 serves since ' in pages[0]
    assert 'latest item owned (serve current-36)' in pages[0]
    assert 'current-0' not in pages[0] and 'closed-' not in pages[0]
    assert len(pages[0]) < 200 and '\n' not in pages[0]


def test_first_seen_after_deadline_is_not_an_on_time_start(tmp_path, monkeypatch):
    audit = FeedAudit(tmp_path)
    monkeypatch.setattr("shantytown.feed_audit.time.time", lambda: 10.0)
    audit.record("w", leg="delivery", worker="worker", item="work",
                 serve_id="s1", state="input_sent")
    audit.reconcile_turn_starts({("s1", "worker")}, now=41)
    assert [r["state"] for r in audit.rows()] == [
        "input_sent", START_UNACKNOWLEDGED, "late_turn_started"]


def test_receipts_are_scoped_to_launched_card(tmp_path, monkeypatch):
    from types import SimpleNamespace
    from shantytown.feed_audit import card_turn_starts
    from shantytown.launched import FilesLaunches
    monkeypatch.setenv('HOME', str(tmp_path / 'home'))
    card = SimpleNamespace(name='worker', role='worker')
    role = tmp_path / 'settings/codex/worker'
    agent = tmp_path / 'settings/codex/agent-worker'
    for home in (role, agent):
        (home / 'sessions').mkdir(parents=True)
        (home / 'config.toml').touch()
    FilesLaunches(tmp_path / 'launched').record(card.name, role / 'config.toml')
    rollout = agent / 'sessions/rollout.jsonl'
    _codex_event(rollout, dict(type='task_started', turn_id='turn'))
    _codex_event(rollout, dict(type='item_completed', turn_id='turn',
        item=dict(type='UserMessage', content=[dict(text='[st serve:s1 worker:worker] '
                                                         '[st serve:s2 worker:other]')])))
    assert card_turn_starts(tmp_path, [card]) == set()
    link = role / 'sessions/rollout.jsonl'
    link.symlink_to(rollout)
    assert card_turn_starts(tmp_path, [card]) == set()
    link.unlink()
    rollout.rename(link)
    assert card_turn_starts(tmp_path, [card]) == {('s1', 'worker')}
    card.name = '../worker'
    assert card_turn_starts(tmp_path, [card]) == set()


def test_remote_sessions_use_card_state_directory(tmp_path, monkeypatch):
    from types import SimpleNamespace
    from shantytown.feed_audit import card_sessions
    monkeypatch.setenv('XDG_STATE_HOME', str(tmp_path / 'state'))
    (tmp_path / 'shantytown.toml').write_text('[env]\nSHANTY_REMOTE_CONTROL="true"\n')
    card = SimpleNamespace(name='worker', role='worker')
    assert card_sessions(tmp_path, card) == tmp_path / 'state/shantytown/codex/worker/sessions'
