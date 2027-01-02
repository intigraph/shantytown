"""A removal of the hold label by st releases nothing, also when st dies right after it.

st asked for other holds and found none, a job with an open hold ended, st removed its
own review label and died. The history then showed a hold that was set and removed at
this head, and the next pass on any host armed the merge. st's repair of the label
could not help: the process that had to do it was gone, and without a crash another
host could look in the moment before it."""
import json
import time
from subprocess import CompletedProcess

import pytest

from shantytown import cli, ephemeral as eph, hold_comment, review_hold
from shantytown.answer import Answer
from shantytown.files import FilesTracker

from test_forge_lifecycle import SHA, holds  # noqa: F401
from test_ephemeral import store  # noqa: F401
from test_hold_release import (APPROVER, BY_HAND, DETAILS, RELEASED, SHOWN, WRITER, Pull, approved, complete, held, iso,
                               label, place, push, refusal)  # noqa: F401
from test_pr_auto_merge import HEAD
from test_required_review import drain, elsewhere, not_landed, source  # noqa: F401
from test_review_changes_binding import a_for, no_identity_service, signed  # noqa: F401
from test_review_release import DraftForge, author

OTHER_HEAD, EVENT = 'd' * 40, 900
ANNOUNCED = 'a notice from before the removal of the label'
ODD, UNREAD = 'the list of removal notices is ambiguous', 'the list of removal notices could not be read'


class Died(BaseException):
    """The process is gone: no handler for an ordinary error runs."""


class World:
    """One pull request, two hosts that share a tracker, and a review whose approve ends st's own label."""

    def __init__(self, tmp_path, monkeypatch, fake, draft):
        self.fake, self.draft, self.monkeypatch = fake, draft, monkeypatch
        self.hosts = {'own': tmp_path / 'one', 'other': tmp_path / 'two'}
        for root in self.hosts.values():
            root.mkdir()
        self.tracker = FilesTracker(self.hosts['own'] / 'items')
        self.item = self.tracker.create('the work item').id
        (self.hosts['other'] / 'items').symlink_to(self.hosts['own'] / 'items')
        self.root, self.shared, self.real = self.hosts['own'], [], fake.run
        monkeypatch.setattr(FilesTracker, 'pull_request_records', lambda *a: Answer.complete_read(
            list(self.shared), how='test'), raising=False)
        monkeypatch.setattr(cli, '_gh_json', lambda path: self.fake.gh(path))
        signed(monkeypatch, {'approved': True, 'blocking': []})
        self.job()
        if not draft:
            refusal(self)

    def job(self, kind='none', at=2.0):
        """The record of the job, on its own host and as the result that it shares."""
        if self.draft and kind == 'none':
            rec = author(self.root, item=self.item, harness='claude', result=dict(verdict='done', cause='report', at=at, summary='x'))
        else:
            rec = complete() if kind == 'none' else held(kind)
            rec = json.loads(json.dumps(rec).replace('owner/repo', 'o/n').replace(SHA, HEAD))
            rec.update(forge='github', item=self.item)
            rec['result']['at'] = at
        eph.write(self.root, rec)
        self.shared[:] = [dict(kind='run', author=WRITER, item=self.item, text=eph.report_text(rec), at=at)]

    def approve(self, head=HEAD):
        """The approve that was asked for: it ends st's own label, and then it lands."""
        rec = dict(name=APPROVER, job='review', repo='o/n', pr=7, head=head, forge='github')
        said = ''
        if not self.draft:
            notes, problem = cli._spawn_release_own_hold(
                a_for(self.root), rec, head, gh=lambda path: self.fake.gh(path), run=self.run)
            said = ' '.join([*notes, problem])
        return said + ' ' + self.pass_('own', head=head, approval=rec)

    def run(self, argv, **kw):
        return self.fake.run(argv, **kw)

    def pass_(self, host, head=HEAD, **over):
        """A landing pass of one host. What it says; `armed` shows what it did."""
        try:
            return str(cli._spawn_auto_merge(
                a_for(self.hosts[host]), 'o/n', 7, head, gh=lambda path: self.fake.gh(path), run=self.run,
                quipu=object(), review_reader=lambda *a, **k: [{'mode': 'non-author'}], **over))
        except eph.Refused as error:
            return str(error)

    def later(self, host):
        """The next pass, when only the recorded approve is left of the review."""
        approved(self.tracker, 'asked', self.monkeypatch, repo='o/n', head=HEAD, forge='github', item=self.item)
        return self.pass_(host)

    def at(self, method, before=lambda: None, after=lambda: None):
        """Do something directly before and after st's first write of this kind."""
        real, done = self.fake.run, []
        path = '/labels/hold' if method == 'DELETE' else '/comments'

        def run(argv, **kw):
            if method not in argv or not any(word.endswith(path) for word in argv) or done:
                return real(argv, **kw)
            done.append(argv)
            before()
            answer = real(argv, **kw)
            return after() or answer
        self.fake.run = run

    armed = property(lambda self: self.fake.node['autoMergeRequest'] is not None)
    held = property(lambda self: 'hold' in [row['name'] for row in self.fake.info['labels']])
    removals = property(lambda self: self.fake.label_writes.count(('remove', None)))
    notices = property(lambda self: [row['body'] for row in self.fake.issue_comments
                                     if row['body'].startswith(hold_comment.REMOVAL)])


class Draft(DraftForge):
    def labelled(self, number, login=None):
        return dict(super().labelled(number, login), created_at=iso(time.time() - 60))


def die():
    raise Died


@pytest.fixture
def world(tmp_path, monkeypatch):
    return World(tmp_path, monkeypatch, Pull(), False)


@pytest.fixture(params=['label', 'draft'])
def either(request, tmp_path, monkeypatch):
    """Both ways in which st removes the label itself: after a refusal, and of a held draft."""
    return World(tmp_path, monkeypatch, Draft() if request.param == 'draft' else Pull(), request.param == 'draft')


KINDS = ['order', 'window', None, 'decision', 'review']
CASES = [(kind, when) for kind in KINDS for when in ('before', 'after')] + [('none', 'never')]
HOSTS = pytest.mark.parametrize('host', ['own', 'other'])


@HOSTS
@pytest.mark.parametrize('kind,when', CASES)
def test_st_dies_right_after_the_removal(either, kind, when, host):
    def ends(at):
        return lambda: either.job(kind, at) if kind != 'none' else None
    either.at('DELETE', before=ends(2.0) if when == 'before' else lambda: None,
              after=lambda: (ends(time.time() + 5)() if when == 'after' else None, die()))
    with pytest.raises(Died):
        either.approve()
    assert not either.held and not either.armed and len(either.notices) == 1
    said = either.later(host)
    assert either.armed is (kind in ('review', 'none')), said
    if not either.armed:
        assert 'is not released' in said
        assert (BY_HAND if kind == 'decision' else 'set the hold label once at this head') in said
        assert (ANNOUNCED if when == 'before' else 'before the newest recorded hold') in said


def test_another_host_looks_before_the_label_is_back(either):
    seen = []

    def look():
        seen.append((either.held, either.later('other'), either.armed))
    either.at('DELETE', before=lambda: either.job('order'), after=look)
    said = either.approve()
    (label_then, told, armed), = seen
    assert not label_then and not armed and ANNOUNCED in told
    assert either.held and not either.armed and 'the hold label is on the PR again' in said


# The notice comes first, or the label stays.

def refuse_write(f):
    return lambda: CompletedProcess([], 1, '', 'HTTP 403')


def other_text(f):
    return lambda: f.issue_comments[-1].update(
        body=f.issue_comments[-1]['body'].replace(HEAD, OTHER_HEAD))


@pytest.mark.parametrize('after', [
    lambda f: lambda: f.issue_comments.pop() and refuse_write(f)(), lambda f: lambda: f.issue_comments.pop() and None,
    other_text, lambda f: lambda: f.issue_comments[-1].update(user=dict(login='someone-else'))],
    ids=['refused', 'not there', 'different', 'another author'])
def test_without_a_proved_notice_the_label_stays(either, after):
    either.at('POST', after=after(either.fake))
    said = either.approve()
    assert either.held and either.removals == 0 and not either.armed
    assert 'hold-removal-v1 comment missing or unverified' in said


def test_comments_that_cannot_be_read_keep_the_label(either):
    gh = either.fake.gh

    def broken():
        def read(path):
            if '/issues/7/comments?' in path:
                raise OSError('forge')
            return gh(path)
        either.fake.gh = read
    either.at('POST', after=broken)
    said = either.approve()
    assert either.held and either.removals == 0 and not either.armed and 'OSError' in said


def test_a_lost_reply_to_the_notice_is_settled_by_the_read_back(either):
    def lost():
        raise TimeoutError('reply lost')
    either.at('POST', after=lost)
    either.approve()
    assert either.armed and not either.held and len(either.notices) == 1


def test_st_dies_between_the_notice_and_the_removal(either):
    either.at('DELETE', before=die)
    with pytest.raises(Died):
        either.approve()
    (first,) = either.notices
    assert either.held and not either.armed and either.removals == 0
    either.approve()
    assert either.armed and not either.held and either.removals == 1 and either.notices == [first]


def test_a_repeat_after_a_crash_behind_the_removal(either):
    either.at('DELETE', after=die)
    with pytest.raises(Died):
        either.approve()
    either.approve()
    assert either.armed and either.removals == 1 and len(either.notices) == 1


def test_another_hold_gets_no_notice_so_its_removal_by_hand_still_releases(world):
    world.job('order')
    world.approve()
    assert world.held and not world.notices
    world.fake.info['labels'] = []
    world.fake.label_event('unlabeled', 'hold')
    world.later('own')
    assert world.armed


def test_the_notice_binds_one_labelling_and_names_nobody(world):
    world.approve()
    (body,) = world.notices
    values = json.loads(body.removeprefix(hold_comment.REMOVAL))
    assert {key: values[key] for key in ('forge', 'repo', 'pr', 'head', 'event')} == dict(
        forge='github', repo='o/n', pr=7, head=HEAD, event=EVENT)
    assert '\n' not in body and not any(word in body for word in (APPROVER, WRITER, world.fake.login, world.item))


# A label set again is a new labelling.

def crashed_with_an_order(world):
    world.at('DELETE', before=lambda: world.job('order'), after=die)
    with pytest.raises(Died):
        world.approve()


@HOSTS
def test_a_label_set_again_and_removed_without_a_notice_releases(either, host):
    crashed_with_an_order(either)
    assert 'set the hold label once at this head and remove it again' in either.later(host)
    either.fake.label_event('labeled', 'hold')
    either.fake.label_event('unlabeled', 'hold')
    said = either.pass_(host)
    assert either.armed, said


@HOSTS
def test_a_label_set_again_and_removed_by_st_does_not(world, host):
    world.approve()                                           # the first round, without another hold
    world.fake.node['autoMergeRequest'] = None
    refused = dict(name='eph-review-fff666', job='review', repo='o/n', pr=7, head=HEAD)
    assert not review_hold.place(world.root, refused, HEAD, gh=world.fake.gh, run=world.fake.run)[1] and world.held
    world.at('DELETE', before=lambda: world.job('order'), after=die)
    with pytest.raises(Died):
        world.approve()
    assert len(world.notices) == 2 and len(set(world.notices)) == 2
    assert ANNOUNCED in world.later(host) and not world.armed


# What the reading side makes of a notice.

def notice(event=12, forge='github', repo='o/n', pr=7, head=HEAD):
    return hold_comment.notice(forge, repo, pr, head, event)


@pytest.fixture
def released(world):
    """An order hold whose label a person set (11) and removed, and comments that vary."""
    world.job('order')
    world.fake.info['labels'] = []
    approved(world.tracker, 'asked', world.monkeypatch, repo='o/n', head=HEAD, forge='github', item=world.item)

    def read(*comments, rows=RELEASED):
        world.fake.show(rows)
        for body, over in comments:
            world.fake.comment(body, **dict(dict(at=iso(1500)), **over))
        return world.pass_('own')
    world.read = read
    return world


AGAIN = [*SHOWN['set again'], label(14, False, 4000)]


@pytest.mark.parametrize('rows,comments,why', [
    (RELEASED, [], None),
    (RELEASED, [('The hold label can go now.', {})], None),
    (RELEASED, [(f'> {notice(11)}', {})], None),                                     # quoted, so nobody's notice
    (RELEASED, [(notice(11), {})], ANNOUNCED),
    (RELEASED, [(notice(11), dict(user=dict(login='passer-by'), author_association='NONE'))], ANNOUNCED),
    # The label event fits, and another part does not.
    (RELEASED, [(notice(11, forge='forgejo'), {})], ANNOUNCED),
    (RELEASED, [(notice(11, repo='o/other'), {})], ANNOUNCED),
    (RELEASED, [(notice(11, pr=8), {})], ANNOUNCED),
    (RELEASED, [(notice(11, head=OTHER_HEAD), {})], ANNOUNCED),
    (RELEASED, [(notice(11), {}), (notice(11), {})], ANNOUNCED),
    (RELEASED, [(notice(11), {}), (notice(11, head=OTHER_HEAD), {})], ANNOUNCED),
    (RELEASED, [(notice(11) + ' and more', {})], ODD),
    (RELEASED, [('Look:\n' + notice(11), {})], ANNOUNCED),
    # It does not say which event it means.
    (RELEASED, [(hold_comment.REMOVAL, {})], ODD),
    (RELEASED, [(notice(11)[:-9], {})], ODD),
    (RELEASED, [(notice('11'), {})], ODD),
    (RELEASED, [(notice(True), {})], ODD),
    (RELEASED, [(hold_comment.REMOVAL + ' [11]', {})], ODD),
    (RELEASED, [(hold_comment.REMOVAL, dict(created_at='soon'))], ODD),
    # Another event: one that the history shows, and one that it does not.
    (AGAIN, [(notice(11), {})], None),
    (AGAIN, [(notice(11), dict(at=iso(3500)))], None),
    (AGAIN, [(notice(13), dict(at=iso(3500)))], ANNOUNCED),
    (RELEASED, [(notice(99), {})], ODD),
    (AGAIN, [(notice(11).replace('releases', 'ends'), dict(at=iso(3500)))], ODD),      # not st's words
    (AGAIN, [(notice(11), dict(at=iso(3500), updated_at=iso(3600)))], ODD),            # edited: it may have said 13
    # From before the label was set again, so a person has a way out.
    (AGAIN, [(hold_comment.REMOVAL, {}), (notice(99), {}), (notice(11), dict(updated_at=iso(3600)))], None),
    (AGAIN, [(hold_comment.REMOVAL, dict(at=iso(3000)))], ODD)])                       # the same second is not before
def test_what_a_notice_does(released, rows, comments, why):
    said = released.read(*comments, rows=rows)
    assert released.armed is (why is None) and (why or '') in said, said


def test_every_label_that_one_removal_ended_counts(released):
    rows = [label(11, True, 1000), label(12, True, 1100), label(13, False, 2000)]
    assert ANNOUNCED in released.read((notice(11), {}), rows=rows) and not released.armed


@pytest.mark.parametrize('change', [
    lambda rows: None, lambda rows: rows[:-1], lambda rows: {}, lambda rows: [dict(rows[0], body=None)]],
    ids=['unread', 'cut short', 'no list', 'no text'])
def test_comments_that_are_not_complete_are_unknown(released, change):
    gh = released.fake.gh

    def read(path):
        answer = gh(path)
        if '/issues/7/comments?' in path and '&page=' in path:
            if change(answer) is None:
                raise OSError('forge')
            return change(answer)
        return answer
    released.fake.gh = read
    said = released.read(('fine', {}))
    assert not released.armed and UNREAD in said


@pytest.mark.parametrize('count', [None, '1'])
def test_an_unread_number_of_comments_is_unknown(released, count):
    gh = released.fake.gh
    released.fake.gh = lambda path: {**gh(path), 'comments': count} if path.endswith('/pulls/7') else gh(path)
    assert UNREAD in released.read() and not released.armed


def test_a_removal_between_the_two_reads_of_a_reader(released):
    """Whatever is read first, the notice and the removal come right after it."""
    gh, moved = released.fake.gh, []

    def read(path):
        answer = gh(path)
        if not moved and ('/events?' in path or '/issues/7/comments?' in path and '&page=' in path):
            moved.append(path)
            answer = list(answer)
            released.fake.comment(notice(13))
            released.fake.show(AGAIN)
        return answer
    released.fake.gh = read
    said = released.read(rows=SHOWN['set again'])
    assert moved and not released.armed and 'the newest event in the label history sets the hold' in said


def test_old_comments_beside_a_newer_history(released):
    """The forge answers with the list from before the notice; its own count gives it away."""
    gh = released.fake.gh
    released.fake.gh = lambda path: [] if '/issues/7/comments?' in path and '&page=' in path else gh(path)
    said = released.read((notice(11), {}))
    assert not released.armed and f'{UNREAD} (Refused: only 0 of 1 comments)' in said


def test_a_notice_cannot_release_or_replace_anything(released):
    said = released.read((notice(11), {}), rows=[])
    assert not released.armed and 'the label history shows no hold' in said


@pytest.mark.parametrize('comments,lands', [([], True), ([notice(11, 'forgejo', 'owner/repo', head=SHA)], False)])
def test_the_other_forge_reads_notices_too(drain, place, monkeypatch, comments, lands):  # noqa: F811
    place('other', held('order'))
    approved(drain.tracker, 'asked', monkeypatch)
    drain.fake.timeline = [push(3, SHA, 500), *RELEASED]
    request = drain.fake.request
    rows = [dict(id=1, body=body, created_at=iso(1500), updated_at=iso(1500)) for body in comments]
    monkeypatch.setattr(cli, '_lifecycle_api', lambda rec: lambda path: (
        rows if '/issues/7/comments?' in path else request(path)))
    result = drain.run()
    assert result.merged is lands, result.out
    if not lands:
        not_landed(result, ANNOUNCED)
