"""Main-red attribution survives drain retries and interrupted tracker writes."""
import json

import pytest

from shantytown import cli, main_red_items as mint, pr_events as pe
from shantytown.files import FilesTracker
from test_ephemeral import _st, store  # noqa: F401
from test_pr_events import _main_red, _write, no_discovery, _publication_binding  # noqa: F401


@pytest.fixture
def board(store, monkeypatch):
    root, _, _ = store
    tracker = FilesTracker(root / 'items')
    monkeypatch.setattr(cli, '_tracker', lambda a: tracker)
    monkeypatch.setattr(cli, '_drain_main_red_stale', lambda ev: '')
    return tracker


def test_itemless_release_red_mints_and_replays_to_spawn(store, board, tmp_path, monkeypatch, capsys):
    root, _, launched = store
    path = _write(tmp_path / 'red.jsonl', _main_red(item=None))
    real = cli._cmd_spawn
    monkeypatch.setattr(cli, '_cmd_spawn', lambda a: real(a) if a.drain_events else cli.CANNOT_TELL)
    assert _st(root, '--drain-events', str(path)) == cli.CANNOT_TELL
    row, = list(board.root.glob('*.json'))
    value = json.loads(row.read_text())
    assert value['title'] == 'main red: o/n@aaaaaaa failing Tests'
    assert value['parent'] == 'aegis-dja' and not value.get('assignee')
    body = json.loads(value['description'].split('\nidempotency-key:')[0])
    assert set(body) == {'repo', 'branch', 'head', 'failing', 'red_at', 'observed_at', 'event_id'}
    monkeypatch.setattr(cli, '_cmd_spawn', real)
    assert _st(root, '--drain-events', str(path)) == cli.OK
    assert len(launched) == 1
    assert len(list(board.root.glob('*.json'))) == 1
    assert 'mint-reused 1' in capsys.readouterr().out
    assert _st(root, '--drain-events', str(path)) == cli.OK
    assert len(launched) == 1


def test_crash_between_create_and_record_recovers_item(store, board, monkeypatch):
    root, _, _ = store
    ev = pe.parse(json.dumps(_main_red(item=None)))
    real = mint.write_json_atomic
    calls = []
    def crash(path, state):
        calls.append(1)
        if len(calls) == 2:
            raise OSError('crash after board commit')
        real(path, state)
    monkeypatch.setattr(mint, 'write_json_atomic', crash)
    with pytest.raises(OSError):
        mint.mint(root, ev, board, 0)
    monkeypatch.setattr(mint, 'write_json_atomic', real)
    item, disposition = mint.mint(root, ev, board, 0)
    assert disposition == 'reused' and item == 'st-1'
    assert len(list(board.root.glob('*.json'))) == 1


def test_cap_durable_per_repo_and_day(store, board):
    root, _, _ = store
    for i in range(3):
        assert mint.mint(root, _main_red(head=f'{i:040x}'), board, 0)[1] == 'minted'
    assert mint.mint(root, _main_red(head='f'*40), board, 0) == (None, 'capped')
    assert mint.mint(root, _main_red(head='0'*40), board, 0)[1] == 'reused'
    assert mint.mint(root, _main_red(repo='other/repo'), board, 0)[1] == 'minted'
    assert mint.mint(root, _main_red(head='f'*40), board, 86400)[1] == 'minted'


def test_capped_drain_counts_and_pending(store, board, tmp_path, capsys):
    root, _, _ = store
    for i in range(3):
        mint.mint(root, _main_red(head=f'{i:040x}'), board, cli.time.time())
    path = _write(tmp_path / 'red.jsonl', _main_red(item=None))
    assert _st(root, '--drain-events', str(path)) == cli.CANNOT_TELL
    captured = capsys.readouterr()
    out = captured.out + captured.err
    assert 'main-red mint cap 3/o/n/day reached' in out and 'mint-capped 1' in out
    assert len(list(board.root.glob('*.json'))) == 3


def test_dry_run_mints_nothing(store, board, tmp_path, capsys):
    root, _, launched = store
    path = _write(tmp_path / 'red.jsonl', _main_red(item=None))
    assert _st(root, '--drain-events', str(path), '--dry-run') == cli.OK
    assert 'would mint main red: o/n@aaaaaaa failing Tests' in capsys.readouterr().out
    assert not board.root.exists() and not launched
    assert not pe.ledger_path(root).with_name('main-red-mints.json').exists()


def test_uncertain_create_never_retries_without_keyed_match(store, board, monkeypatch):
    root, _, _ = store
    calls = []
    def fail(*args, **kwargs):
        calls.append(1)
        raise RuntimeError('uncertain write')
    monkeypatch.setattr(board, 'create', fail)
    for _ in range(2):
        with pytest.raises(RuntimeError):
            mint.mint(root, _main_red(), board, 0)
    assert len(calls) == 1


def test_seeds_keyed_recovery_is_scoped_and_refuses_partial(monkeypatch):
    from subprocess import CompletedProcess
    tracker = mint.SdTracker(quipu='http://example.invalid', prefix='test')
    calls = []
    def answer(*args):
        calls.append(args)
        return CompletedProcess(args, 0, json.dumps({'issues': [
            {'id': 'test-1', 'description': 'event\nidempotency-key: key'}], 'has_more': False}), '')
    monkeypatch.setattr(tracker, '_bd', answer)
    assert mint._find(tracker, 'key') == 'test-1'
    assert calls == [('search', 'main red:', '--desc-contains=idempotency-key: key',
                      '--all', '--deferred', '--limit=2', '--json')]
    for payload in ({'issues': [], 'has_more': False, 'truncated': True},
                    {'issues': [], 'has_more': True}, {'issues': [{}, {}], 'has_more': False},
                    [{'id': 'test-1', 'description': 'idempotency-key: key'}]):
        monkeypatch.setattr(tracker, '_bd', lambda *args:
                            CompletedProcess(args, 0, json.dumps(payload), ''))
        with pytest.raises(RuntimeError):
            mint._find(tracker, 'key')


def test_seeds_empty_page_is_no_match(monkeypatch):
    from subprocess import CompletedProcess
    tracker = mint.SdTracker(quipu='http://example.invalid', prefix='test')
    monkeypatch.setattr(tracker, '_bd', lambda *args: CompletedProcess(args, 0, json.dumps(
        {'issues': [], 'has_more': False, 'total': 0}), ''))
    assert mint._find(tracker, 'key') is None


def test_stale_itemless_red_mints_nothing(store, board, tmp_path, monkeypatch, capsys):
    root, _, launched = store
    monkeypatch.setattr(cli, '_drain_main_red_stale', lambda ev: 'default branch/head superseded')
    path = _write(tmp_path / 'red.jsonl', _main_red(item=None))
    assert _st(root, '--drain-events', str(path)) == cli.OK
    assert 'no mint' in capsys.readouterr().out
    assert not board.root.exists() and not launched
    assert not pe.ledger_path(root).with_name('main-red-mints.json').exists()
