"""A refused Forgejo landing reaches the board once, and never lands again."""
import json
from subprocess import CompletedProcess

import pytest

from shantytown import cli, forge_lifecycle as lifecycle, landing_handoff as handoff, pr_events as pe
from shantytown.files import FilesTracker
from shantytown.sd import SdTracker
from test_ephemeral import _st, store  # noqa: F401
from test_forge_lifecycle import SHA, ci_green_event, event, holds, pull  # noqa: F401
from test_pr_events import no_discovery  # noqa: F401

NEXT = 'b' * 40


def wire(head=SHA, **changes):
    value = dict(ci_green_event(), head=head, **changes)
    value['event_id'] = pe.event_id('forgejo:' + value['repo'], value['pr'], head, value['job'])
    return value


class World:
    def __init__(self, root, stream, tracker):
        self.root, self.stream, self.board = root, stream, tracker
        self.landings, self.info = [], dict(pull(), html_url='https://forge.example/owner/repo/pulls/7')

    def write(self, *events):
        self.stream.write_text(''.join(json.dumps(e) + '\n' for e in events))

    def drain(self, *extra):
        return _st(self.root, '--drain-events', str(self.stream), *extra)

    def items(self):
        return [json.loads(p.read_text()) for p in sorted(self.board.root.glob('*.json'))]

    def outcomes(self):
        return [r['outcome'] for r in pe._ledger(self.root)]


@pytest.fixture
def world(store, monkeypatch, tmp_path):
    root, _, launched = store
    w = World(root, tmp_path / 'events.jsonl', FilesTracker(root / 'items'))
    w.launched = launched

    def land(repo, pr, head, **kw):
        w.landings.append(head)
        raise lifecycle.LandingSettled(pe.LANDING_REFUSED, 'tier 3 (record rec-1) needs an '
                                       'independent review; no automatic landing, no retry')

    def api(rec):
        def read(path):
            if isinstance(w.info, Exception):
                raise w.info
            return w.info
        return read
    monkeypatch.setattr(lifecycle, 'land_ci_green', land)
    monkeypatch.setattr(lifecycle, 'land', lambda *a, **k: pytest.fail('second landing path'))
    monkeypatch.setattr(cli, '_tracker', lambda a: w.board)
    monkeypatch.setattr(cli, '_lifecycle_api', api)
    w.write(wire())
    return w


def settle_refusal(w, ev=None, **kw):
    """A refusal an older drain recorded, which left nothing on the board."""
    pe.settle(w.root, pe.parse(json.dumps(ev or wire())), pe.LANDING_REFUSED, 1.0, 'tier 3; no retry', **kw)


def test_refusal_makes_one_owned_decision_in_the_same_drain_and_replays_to_nothing(world):
    assert world.drain() == cli.CANNOT_TELL
    item, = world.items()
    assert item['title'] == f'Landing decision: owner/repo#7 at {SHA[:12]}'
    assert item['assignee'] == 'boss' and item['labels'] == ['landing-decision']
    body = item['description']
    for part in ('Reason: tier 3 (record rec-1) needs an independent review', 'Owner: boss',
                 'PR: https://forge.example/owner/repo/pulls/7', f'Head: {SHA}', 'Work item: item-1',
                 'Evidence: PR-event ledger row ' + pe.parse(json.dumps(wire()))['event_id'],
                 'OPTIONS:', 'approves nothing'):
        assert part in body
    for _ in range(2):
        assert world.drain() == cli.OK
    assert len(world.items()) == 1
    assert world.landings == [SHA] and not world.launched   # no retry, no job


def test_refusal_from_an_older_drain_is_handed_off_without_a_landing(world):
    settle_refusal(world)
    assert world.drain() == cli.OK
    assert world.drain() == cli.OK
    assert len(world.items()) == 1 and world.landings == []


def test_two_refused_events_at_one_head_are_one_decision(world):
    auto = dict(wire(job='auto-merge'), reason='review-satisfied')
    settle_refusal(world)
    settle_refusal(world, auto)
    world.write(wire(), auto)
    assert world.drain() == cli.OK
    assert len(world.items()) == 1


def test_a_new_head_is_a_new_decision(world):
    world.drain()
    world.info = dict(world.info, head=dict(world.info['head'], sha=NEXT))
    world.write(wire(), wire(NEXT))
    assert world.drain() == cli.CANNOT_TELL
    assert [i['title'][-12:] for i in world.items()] == [SHA[:12], NEXT[:12]]


@pytest.mark.parametrize('status', ['open', 'closed'])
def test_an_ask_filed_by_hand_for_this_head_is_reused(world, status):
    world.board.create('ASK operator: human landing for owner/repo #7', labels='needs-operator',
                       status=status, description=f'owner/repo/pulls/7 head {SHA}')
    settle_refusal(world)
    assert world.drain() == cli.OK
    assert len(world.items()) == 1
    assert pe._ledger(world.root)[-1]['detail'] == 'st-1'


@pytest.mark.parametrize('title,body', [
    ('ASK operator: land owner/repo #7', f'head {NEXT}'),              # another head
    ('ASK operator: land owner/repo #71', f'head {SHA}'),              # another PR
    ('ASK operator: land other/repo #7', f'head {SHA}'),               # another repository
    ('ASK operator: land', f'https://github.com/owner/repo/pull/7 {SHA}'),   # another forge
    ('Fix owner/repo #7', f'head {SHA}'),                              # work, not an ask
])
def test_an_unrelated_item_does_not_hide_a_refusal(world, title, body):
    world.board.create(title, description=body)
    settle_refusal(world)
    assert world.drain() == cli.OK
    assert len(world.items()) == 2


def test_a_board_fault_is_reported_and_only_the_handoff_is_retried(world, monkeypatch, capsys):
    real = FilesTracker.create
    monkeypatch.setattr(FilesTracker, 'create', lambda *a, **k: (_ for _ in ()).throw(OSError('board down')))
    assert world.drain() == cli.CANNOT_TELL
    assert world.drain() == cli.CANNOT_TELL
    assert 'refused landings without a visible decision: 1' in capsys.readouterr().err
    assert handoff.HANDED_OFF not in world.outcomes() and not world.items()
    monkeypatch.setattr(FilesTracker, 'create', real)
    assert world.drain() == cli.OK
    assert len(world.items()) == 1 and world.landings == [SHA]


def test_a_crash_between_the_item_and_its_ledger_row_adds_no_second_item(world, monkeypatch):
    settle_refusal(world)
    real = pe.settle
    def crash(root, ev, outcome, *a, **k):
        if outcome == handoff.HANDED_OFF:
            raise OSError('crash')
        return real(root, ev, outcome, *a, **k)
    monkeypatch.setattr(pe, 'settle', crash)
    assert world.drain() == cli.CANNOT_TELL
    monkeypatch.setattr(pe, 'settle', real)
    assert world.drain() == cli.OK
    assert len(world.items()) == 1


@pytest.mark.parametrize('case', ['unreadable', 'malformed', 'merged', 'closed', 'moved'])
def test_the_pr_is_re_read_before_anyone_is_asked(world, case):
    settle_refusal(world)
    fault = case in ('unreadable', 'malformed')
    world.info = {'unreadable': RuntimeError('forge down'), 'malformed': {},
                  'merged': dict(world.info, state='closed', merged=True),
                  'closed': dict(world.info, state='closed'),
                  'moved': dict(world.info, head=dict(world.info['head'], sha=NEXT))}[case]
    assert world.drain() == (cli.CANNOT_TELL if fault else cli.OK)
    assert not world.items()
    assert (handoff.MOOT in world.outcomes()) == (case == 'merged')


def test_dry_run_writes_nothing(world, capsys):
    settle_refusal(world)
    before = world.outcomes()
    assert world.drain('--dry-run') == cli.OK
    assert 'would hand off refused landing owner/repo#7' in capsys.readouterr().out
    assert not world.items() and world.outcomes() == before


def test_a_refusal_with_a_triage_job_or_an_unknown_outcome_is_not_a_human_refusal(tmp_path):
    ev = pe.parse(json.dumps(wire()))
    heads = {pe.scope(ev): SHA}
    pe.settle(tmp_path, ev, pe.LANDING_REFUSED, 1.0, 'HTTP 405', triage=True)
    assert handoff.pending(tmp_path, heads) == []
    pe.settle(tmp_path, ev, pe.LANDING_UNKNOWN, 2.0, 'reply lost')
    assert handoff.pending(tmp_path, heads) == []
    pe.settle(tmp_path, ev, pe.LANDING_REFUSED, 3.0, 'tier 3')
    assert len(handoff.pending(tmp_path, heads)) == 1
    assert handoff.pending(tmp_path, {pe.scope(ev): NEXT}) == []


class Seeds:
    """The two sd verbs the handoff uses, with sd's keyed create."""

    def __init__(self, asks=(), page=None):
        self.asks, self.page, self.calls, self.made = list(asks), page, [], {}
        self.lose_reply = False

    def __call__(self, _tracker, *args):
        self.calls.append(args)
        if args[0] == 'list':
            assert args[1:4] == ('--type', 'ask', '--all')      # sd omits asks otherwise
            page = self.page if self.page is not None else dict(issues=self.asks, has_more=False)
            return CompletedProcess(args, 0, json.dumps(page), '')
        assert args[0] == 'create'
        flags = dict(f[2:].split('=', 1) for f in args if f.startswith('--') and '=' in f)
        run = flags['workflow-run'], flags['step'], flags['visit']
        self.made.setdefault(run, dict(id=f'x-{len(self.made) + 1}', description=flags['description']))
        if self.lose_reply:
            return CompletedProcess(args, 8, '', 'indeterminate')
        return CompletedProcess(args, 0, json.dumps(self.made[run]), '')


@pytest.fixture
def seeds(monkeypatch):
    def make(**kw):
        fake = Seeds(**kw)
        monkeypatch.setattr(SdTracker, '_bd', lambda self, *args: fake(self, *args))
        monkeypatch.setattr(SdTracker, 'get', lambda self, ident: next(
            handoff_item(row) for row in fake.made.values() if row['id'] == ident))
        return fake, SdTracker(quipu='http://example.invalid', prefix='x')

    def handoff_item(row):
        from shantytown.protocols import WorkItem
        return WorkItem(id=row['id'], title='t', status='open', assignee='boss', description=row['description'])
    return make


def refusal():
    return dict(pe.parse(json.dumps(wire())), outcome=pe.LANDING_REFUSED, detail='tier 3', at=1.0)


def give(root, tracker):
    return handoff.hand_off(root, refusal(), tracker=tracker, owner='boss', now=2.0)


def test_seeds_lost_reply_replays_to_the_same_item(tmp_path, seeds):
    fake, tracker = seeds()
    fake.lose_reply = True
    with pytest.raises(Exception):
        give(tmp_path, tracker)
    assert not pe._ledger(tmp_path)
    fake.lose_reply = False
    assert give(tmp_path, tracker) == ('x-1', 'created')
    assert len(fake.made) == 1
    assert '--assignee=boss' in fake.calls[-1] and '--labels=landing-decision' in fake.calls[-1]


def test_seeds_reuses_an_existing_ask_without_a_create(tmp_path, seeds):
    fake, tracker = seeds(asks=[dict(id='x-9', title='ASK operator: owner/repo #7', issue_type='ask',
                                     description=f'head {SHA[:12]}', labels=[])])
    assert give(tmp_path, tracker) == ('x-9', 'existing')
    assert not fake.made


@pytest.mark.parametrize('page', [dict(issues=[], has_more=True), dict(issues=[]), dict(has_more=False), [1]])
def test_seeds_incomplete_ask_read_creates_nothing(tmp_path, seeds, page):
    fake, tracker = seeds(page=page)
    with pytest.raises(RuntimeError, match='existing ask read'):
        give(tmp_path, tracker)
    assert not fake.made and not pe._ledger(tmp_path)


def test_an_unsupported_tracker_is_refused(tmp_path):
    with pytest.raises(RuntimeError, match='unsupported'):
        give(tmp_path, object())
