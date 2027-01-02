"""A removal of the hold label by st releases nothing, also when st dies right after it.

st asked for other holds and found none, a job with an open hold ended, st removed its
own review label and died. The history then showed a hold that was set and removed at
this head, and the next pass on any host armed the merge. st's repair of the label
could not help: the process that had to do it was gone, and without a crash another
host could look in the moment before it.

Later the same gap used up a label of a person: st looked at its label a last time, a
person took it off and set it again, and the removal by st ended the new one. No job
recorded that hold and no notice named it, so the head landed."""
import json
import sys
import time
from subprocess import CompletedProcess

import pytest

from shantytown import cli, ephemeral as eph, hold_comment, review_hold
from shantytown.answer import Answer
from shantytown.files import FilesTracker
from shantytown.hold_comment import BEFORE, LATEST, WINDOW

from test_forge_lifecycle import SHA, holds  # noqa: F401
from test_ephemeral import store  # noqa: F401
from test_hold_release import (APPROVER, BY_HAND, DETAILS, RELEASED, SHOWN, WRITER, Pull, approved, complete, held, iso,
                               label, place, push, refusal)  # noqa: F401
from test_pr_auto_merge import HEAD
from test_required_review import NATIVE, drain, elsewhere, lane, not_landed, source  # noqa: F401
from test_review_changes_binding import a_for, no_identity_service, signed  # noqa: F401
from test_review_release import DraftForge, author

OTHER_HEAD, EVENT = 'd' * 40, 900
IN_WINDOW = 'the label was removed in the time of a removal notice'
USED, ON_ITS_WAY = 'a hold label that was set again is not released', 'may still arrive until'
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
        now, clock, boot, self.moved = time.time, time.clock_gettime, time.CLOCK_BOOTTIME, 0
        # The host sleeps through a move: time.monotonic does not see it.
        monkeypatch.setattr(time, 'time', lambda: now() + self.moved)
        monkeypatch.setattr(time, 'clock_gettime', lambda which: clock(which) + (
            self.moved if which == boot else 0))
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

    def sleep(self, seconds):
        self.moved += seconds

    def sets(self):
        """Somebody sets the label. With the shared login the forge shows st's account."""
        self.fake.info['labels'] = [dict(name='hold')]
        self.fake.label_event('labeled', 'hold')

    def removes(self):
        self.fake.info['labels'] = []
        self.fake.label_event('unlabeled', 'hold')

    def relabels(self):
        self.removes()
        self.sets()

    def approve(self, head=HEAD):
        """The approve that was asked for: it ends st's own label, and then it lands."""
        hold_comment.RETURNED.clear()                         # another process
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

    def later(self, host, head=HEAD):
        """The next pass, when only the recorded approve is left of the review."""
        approved(self.tracker, 'asked', self.monkeypatch, repo='o/n', head=head, forge='github', item=self.item)
        hold_comment.RETURNED.clear()
        return self.pass_(host, head=head)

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
    assert not either.armed                                   # nobody else knows that the removal has returned
    if kind in ('review', 'none'):
        assert ON_ITS_WAY in said and 'wait for the next pass after that time' in said
    either.sleep(WINDOW + 1)
    said = either.later(host)
    assert either.armed is (kind in ('review', 'none')), said
    if not either.armed:
        assert 'is not released' in said
        assert (BY_HAND if kind == 'decision' else 'set the hold label once at this head') in said
        assert (IN_WINDOW if when == 'before' else 'before the newest recorded hold') in said


def test_another_host_looks_before_the_label_is_back(either):
    seen = []

    def look():
        seen.append((either.held, either.later('other'), either.armed))
    either.at('DELETE', before=lambda: either.job('order'), after=look)
    said = either.approve()
    (label_then, told, armed), = seen
    assert not label_then and not armed and IN_WINDOW in told
    assert either.held and not either.armed and 'the hold label is on the PR again' in said


# The notice comes first, or the label stays.

def refuse_write(f):
    return lambda: CompletedProcess([], 1, '', 'HTTP 403')


def other_text(f):
    return lambda: f.issue_comments[-1].update(
        body=f.issue_comments[-1]['body'].replace('"attempt":"', '"attempt":"0'))


@pytest.mark.parametrize('after', [
    lambda f: lambda: f.issue_comments.pop() and refuse_write(f)(), lambda f: lambda: f.issue_comments.pop() and None,
    other_text], ids=['refused', 'not there', 'different'])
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


def test_st_dies_before_the_notice(either):
    either.at('POST', before=die)
    with pytest.raises(Died):
        either.approve()
    assert either.held and not either.armed and not either.notices
    either.approve()
    assert either.armed and len(either.notices) == 1


def test_st_dies_between_the_notice_and_the_removal(either):
    either.at('DELETE', before=die)
    with pytest.raises(Died):
        either.approve()
    (first,) = either.notices
    assert either.held and not either.armed and either.removals == 0
    either.sleep(WINDOW / 2)
    said = either.approve()                                   # with a notice of its own
    assert not either.held and either.removals == 1 and len(set(either.notices)) == 2
    assert not either.armed and ON_ITS_WAY in said            # the first removal could still be on its way
    either.sleep(WINDOW / 2 + 1)
    assert ON_ITS_WAY in either.approve()                     # and nobody else knows about the second one
    either.sleep(WINDOW / 2)
    said = either.approve()
    assert either.armed, said


def test_a_repeat_after_a_crash_behind_the_removal(either):
    either.at('DELETE', after=die)
    with pytest.raises(Died):
        either.approve()
    either.sleep(WINDOW + 1)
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
    assert values['attempt'] and '\n' not in body and not any(word in body for word in (APPROVER, WRITER, world.fake.login, world.item))


# A label set again is a new labelling.

def crashed_with_an_order(world):
    world.at('DELETE', before=lambda: world.job('order'), after=die)
    with pytest.raises(Died):
        world.approve()


@HOSTS
def test_a_label_set_again_and_removed_releases_only_behind_the_window(either, host):
    crashed_with_an_order(either)
    end = iso(int(time.time()) + WINDOW)[:16]
    said = either.later(host)
    assert 'set the hold label once at this head and remove it again; a removal counts only after ' + end in said
    either.sets()
    either.sleep(WINDOW - 30)
    either.removes()
    either.pass_(host)
    assert not either.armed
    either.sleep(60)
    said = either.pass_(host)
    assert not either.armed and IN_WINDOW in said
    either.sets()
    either.removes()
    said = either.pass_(host)
    assert either.armed, said


@HOSTS
def test_a_label_set_again_and_removed_by_st_does_not(world, host):
    world.approve()                                           # the first round, without another hold
    world.sleep(WINDOW + 1)
    world.fake.node['autoMergeRequest'] = None
    refused = dict(name='eph-review-fff666', job='review', repo='o/n', pr=7, head=HEAD)
    assert not review_hold.place(world.root, refused, HEAD, gh=world.fake.gh, run=world.fake.run)[1] and world.held
    world.at('DELETE', before=lambda: world.job('order'), after=die)
    with pytest.raises(Died):
        world.approve()
    assert len(world.notices) == 2 and len(set(world.notices)) == 2
    world.sleep(WINDOW + 1)
    assert IN_WINDOW in world.later(host) and not world.armed


# The label of a person, set between the last look of st and its removal.

def lost():
    raise TimeoutError('reply lost')


@HOSTS
@pytest.mark.parametrize('st', ['dies', 'lives', 'reply lost'])
@pytest.mark.parametrize('kind', [*KINDS, 'none'])
def test_a_label_that_somebody_set_again_is_never_used_up(either, kind, st, host):
    def again():
        if kind != 'none':
            either.job(kind, time.time())
        either.relabels()
    either.at('DELETE', before=again, after={'dies': die, 'lives': lambda: None, 'reply lost': lost}[st])
    if st == 'dies':
        with pytest.raises(Died):
            either.approve()
    else:
        said = either.approve()
        assert either.held and 'the hold label is on the PR again' in said
        assert kind == 'decision' or 'a removal counts only after ' in cli._spawn_landing_failure(said)
        assert review_hold.read_record(either.root, 'o/n', 7) is None      # it is not st's
    assert either.removals == 1 and not either.armed
    for wait in (0, WINDOW + 1, 10 * WINDOW):
        either.sleep(wait)
        either.approve()                                      # and no later approve removes it
        said = either.later(host)
        assert either.removals == 1 and not either.armed
        assert either.held or 'set the hold label once at this head and remove it again' in said or kind == 'decision'
    if kind in ('review', 'none') and st == 'dies':
        assert USED in said
    if not either.held:
        either.sets()
    either.removes()
    said = either.later(host)
    assert either.armed is (kind != 'decision'), said         # which also needs its disposition
    assert either.armed or BY_HAND in said


@HOSTS
@pytest.mark.parametrize('ended', [False, True])
def test_the_hold_stands_after_a_new_head_and_a_whole_round_of_st(world, host, ended):
    """st's own label, set and removed later, says nothing about the one that was used up."""
    world.at('DELETE', before=world.relabels, after=die)
    with pytest.raises(Died):
        world.approve()
    world.sleep(WINDOW + 1)
    fake = world.fake
    fake.info['head']['sha'] = fake.node['headRefOid'] = OTHER_HEAD
    refused = dict(name='eph-review-fff666', job='review', repo='o/n', pr=7, head=OTHER_HEAD)
    assert not review_hold.place(world.root, refused, OTHER_HEAD, gh=fake.gh, run=fake.run)[1] and world.held
    said = world.approve(OTHER_HEAD)
    assert world.held and world.removals == 1 and len(world.notices) == 1 and USED in said
    if ended:                                                 # an older process still removes it, with its notice
        fake.comment(notice(fake.events[-1]['id']))
        world.removes()
        world.sleep(WINDOW + 1)
        assert USED in world.later(host, OTHER_HEAD) and not world.armed
        world.sets()
    world.removes()
    said = world.later(host, OTHER_HEAD)
    assert world.armed, said


@HOSTS
def test_a_removal_that_arrives_late_finds_nobody_landing(world, host):
    """No reply, and no effect yet. The forge carries it out minutes later."""
    real, sent = world.fake.run, []

    def run(argv, **kw):
        if 'DELETE' in argv and not sent:
            sent.append(argv)
            raise TimeoutError('no reply')
        return real(argv, **kw)
    world.fake.run = run
    said = world.approve()
    assert world.held and not world.armed and 'still reads back' in said
    world.removes()                                           # a person, for a moment
    world.sleep(WINDOW - 90)
    assert ON_ITS_WAY in world.later(host) and not world.armed
    world.sets()
    real(sent[0])
    assert not world.held and USED in world.later(host) and not world.armed
    world.sleep(91)
    assert USED in world.later(host) and not world.armed


def test_a_removal_that_arrives_between_the_two_reads_of_a_reader(world):
    """The window ends while the reader is between the history and the comments."""
    world.at('DELETE', before=die)
    with pytest.raises(Died):
        world.approve()
    world.removes()
    world.sleep(WINDOW - 10)
    gh, done = world.fake.gh, []

    def read(path):
        answer = gh(path)
        if '/events?' in path and not done:
            done.append(path)
            answer = list(answer)
            world.sets()
            world.removes()
            world.sleep(20)
        return answer
    world.fake.gh = read
    assert ON_ITS_WAY in world.later('other') and done and not world.armed
    assert USED in world.later('other') and not world.armed


def test_a_label_that_is_there_only_for_a_moment_stops_the_arm(world):
    """Off at the first look, on at the question, and off again at the last look."""
    world.job('none')
    world.removes()
    gh = world.fake.gh

    def read(path):
        if path.endswith('/branches/main/protection'):
            world.fake.info['labels'] = [dict(name='hold')]
        answer = gh(path)
        if '/events?' in path:
            world.fake.info['labels'] = []
        return answer
    world.fake.gh = read
    assert 'it is on the pull request' in world.later('other') and not world.armed


def test_a_history_that_is_behind_the_label_waits(world):
    world.job('none')
    world.fake.info['labels'] = []                            # the forge does not show the removal yet
    said = world.later('other')
    assert not world.armed and 'the pull request does not show it' in said and 'wait for the next pass' in said


# When st sends its removal, and when it does not.

@pytest.mark.parametrize('state', [dict(autoMergeRequest=dict(enabledAt='now')),
                                   dict(isInMergeQueue=True, mergeQueueEntry=dict(id='MQ_1'))])
@pytest.mark.parametrize('when', ['before the notice', 'after it'])
def test_no_removal_while_the_forge_could_land_by_itself(either, state, when):
    def arm():
        either.fake.node.update(state)
    if when == 'after it':
        either.at('POST', after=arm)
    else:
        arm()
    said = either.approve()
    assert either.held and either.removals == 0 and len(either.notices) == (when == 'after it')
    assert 'auto-merge is on or the PR is in the merge queue' in said


@pytest.mark.parametrize('slept,sent', [(LATEST - 30, True), (LATEST + 1, False), (WINDOW, False), (-60, False)])
def test_the_removal_is_sent_early_enough_or_not_at_all(either, slept, sent):
    """Also when the whole host slept, which only one of its clocks shows."""
    either.at('POST', after=lambda: either.sleep(slept))
    said = either.approve()
    assert either.removals == sent and either.held is not sent and either.armed is sent
    assert sent or 'seconds passed since the removal notice' in said


@pytest.mark.parametrize('platform,name,sent', [('darwin', 'CLOCK_MONOTONIC', True), ('freebsd15', '', False)])
def test_a_host_needs_a_clock_that_counts_sleep(world, platform, name, sent):
    asked, clock = [], time.clock_gettime
    world.monkeypatch.setattr(sys, 'platform', platform)
    world.monkeypatch.setattr(time, 'clock_gettime', lambda which: asked.append(which) or clock(which))
    world.monkeypatch.delattr(time, 'CLOCK_BOOTTIME')
    try:
        world.approve()
    finally:
        world.monkeypatch.setattr(time, 'clock_gettime', clock)
    assert set(asked) == ({getattr(time, name)} if name else set())
    assert world.removals == sent and len(world.notices) == sent


def test_a_notice_that_reads_back_late_is_never_used(either):
    """It is on the forge, so its window holds. The next attempt writes its own."""
    gh, hidden = either.fake.gh, [True]
    first = len(either.fake.issue_comments)

    def read(path):
        answer = gh(path)
        if hidden and '/issues/7/comments?' in path:
            return answer[:first]
        return {**answer, 'comments': first} if hidden and path.endswith('/pulls/7') else answer
    either.fake.gh = read
    said = either.approve()
    assert either.held and either.removals == 0 and 'hold-removal-v1 comment missing or unverified' in said
    hidden.clear()
    either.sleep(60)
    said = either.approve()
    assert either.removals == 1 and len(set(either.notices)) == 2
    assert not either.armed and ON_ITS_WAY in said
    either.sleep(WINDOW)
    either.approve()
    assert either.armed


def test_two_windows_that_overlap(world):
    """Two processes remove one label; what counts is the time outside both."""
    world.job('order')
    world.fake.comment(notice(EVENT))
    world.sleep(WINDOW - 60)
    world.fake.comment(notice(EVENT))
    world.removes()
    world.sleep(120)                                          # the first one is over
    world.sets()
    world.removes()
    world.later('own')
    world.sleep(WINDOW)
    assert IN_WINDOW in world.later('own') and not world.armed
    world.sets()
    world.removes()
    said = world.later('own')
    assert world.armed, said


# What the reading side makes of a notice.

def notice(event=12, forge='github', repo='o/n', pr=7, head=HEAD, attempt='0123'):
    return hold_comment.notice(forge, repo, pr, head, event, attempt)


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
OTHER_WORDS = notice(11).replace('releases', 'ends')
#: The same, as st would have written it with fewer words.
SHORT = notice(11).replace(',"attempt":"0123"', '')

#: What a notice does to a head with a hold of kind order, and to one without any
#: recorded hold: whether it lands. The label went at 2000, and with AGAIN also at 4000.
NOTICES = [
    (RELEASED, [], True, True),
    (RELEASED, [('The hold label can go now.', {})], True, True),
    (RELEASED, [(f'> {notice(11)}', {})], True, True),                               # quoted, so nobody's notice
    # It names the label that was removed: no release, and nobody else's hold was used up.
    (RELEASED, [(notice(11), {})], False, True),
    (RELEASED, [(notice(11), dict(user=dict(login='passer-by'), author_association='NONE'))], False, True),
    (RELEASED, [(notice(11, 'forgejo', 'o/other', 8, OTHER_HEAD), {})], False, True),
    (RELEASED, [(notice(11), {}), (notice(11, attempt='4567'), {})], False, True),
    (RELEASED, [('Look:\n' + notice(11), {})], False, True),
    # Its window: a few seconds before its own time, and then ten minutes.
    (RELEASED, [(notice(11), dict(at=iso(2000 + BEFORE)))], False, True),
    (RELEASED, [(notice(11), dict(at=iso(2001 + BEFORE)))], True, True),
    (RELEASED, [(notice(11), dict(at=iso(2000 - WINDOW)))], False, True),
    (RELEASED, [(notice(11), dict(at=iso(1999 - WINDOW)))], True, True),
    # It names another label, or none that can be read: a hold was perhaps used up.
    (RELEASED, [(notice(99), {})], False, False),
    (RELEASED, [(notice(11), {}), (notice(99), {})], False, False),
    (RELEASED, [(notice(11) + ' and more', {})], False, False),
    (RELEASED, [(hold_comment.REMOVAL, {})], False, False),
    (RELEASED, [(notice(11)[:-9], {})], False, False),
    (RELEASED, [(notice('11'), {})], False, False),
    (RELEASED, [(notice(True), {})], False, False),
    (RELEASED, [(hold_comment.REMOVAL + ' [11]', {})], False, False),
    (RELEASED, [(OTHER_WORDS, {})], False, False),
    (RELEASED, [(SHORT, {})], False, False),
    (RELEASED, [(notice(11), dict(updated_at=iso(1600)))], False, False),             # edited: what did it say?
    (RELEASED, [(notice(11), dict(updated_at=None))], False, False),
    # One removal ended two labels.
    ([label(11, True, 1000), label(12, True, 1100), label(13, False, 2000)], [(notice(11), {})], False, False),
    # Set again, and removed outside the window: a release of everything before it.
    (AGAIN, [(notice(11), {})], True, True),
    (AGAIN, [(notice(99), {})], True, True),
    (AGAIN, [(hold_comment.REMOVAL, {})], True, True),
    (AGAIN, [(notice(99), {}), (notice(13), dict(at=iso(3500)))], False, False),     # st removed the second one
    (AGAIN, [(notice(13), dict(at=iso(3500)))], False, True),
    (AGAIN, [(notice(11), dict(at=iso(3500)))], False, False)]


@pytest.mark.parametrize('kind', ['order', 'none'])
@pytest.mark.parametrize('rows,comments,order,none', NOTICES)
def test_what_a_notice_does(released, kind, rows, comments, order, none):
    released.job(kind)
    lands, why = (order, IN_WINDOW) if kind == 'order' else (none, USED)
    said = released.read(*comments, rows=rows)
    assert released.armed is lands and (lands or why in said), said


@pytest.mark.parametrize('kind', ['order', 'none'])
@pytest.mark.parametrize('at', ['soon', None, '2027-01-02T10:00:00'])
def test_a_notice_without_a_usable_time_is_unknown(released, kind, at):
    released.job(kind)
    said = released.read((notice(11), dict(created_at=at, updated_at=at)))
    assert not released.armed and ODD in said


@pytest.mark.parametrize('named', ['the label of the person', 'nothing'])
def test_a_forged_notice_can_only_hold(world, named):
    """Beside the real one it cannot make the used-up label look like st's own."""
    def forged():
        world.relabels()
        world.fake.comment(notice(world.fake.events[-1]['id']) if named != 'nothing' else hold_comment.REMOVAL,
                           user=dict(login='passer-by'), author_association='NONE')
    world.at('DELETE', before=forged, after=die)
    with pytest.raises(Died):
        world.approve()
    world.sleep(WINDOW + 1)
    assert USED in world.later('other') and not world.armed


def test_a_forged_notice_alone_holds_for_its_window(world):
    world.job('none')
    world.sleep(60)
    world.removes()
    world.sleep(60)
    world.fake.comment(notice(EVENT), user=dict(login='passer-by'), author_association='NONE')
    assert ON_ITS_WAY in world.later('other') and not world.armed
    world.sleep(WINDOW + 1)
    world.later('other')
    assert world.armed


@pytest.mark.parametrize('seconds,lands', [(WINDOW, False), (WINDOW + 1, True)])
def test_no_landing_before_the_end_of_the_window(world, seconds, lands):
    world.job('none')
    world.fake.show(RELEASED)
    world.fake.info['labels'] = []
    world.fake.comment(notice(11), at=iso(5000))
    world.monkeypatch.setattr(time, 'time', lambda: 5000.0 + seconds)
    world.pass_('other')
    assert world.armed is lands


@pytest.mark.parametrize('kind', ['order', 'none'])
@pytest.mark.parametrize('change', [
    lambda rows: None, lambda rows: rows[:-1], lambda rows: {}, lambda rows: [dict(rows[0], body=None)]],
    ids=['unread', 'cut short', 'no list', 'no text'])
def test_comments_that_are_not_complete_are_unknown(released, change, kind):
    released.job(kind)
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
        not_landed(result, IN_WINDOW)


@pytest.mark.parametrize('name,reviewed', [('approve', True), ('late-approve', True), *(
    (name, reviewed) for name in ('ci-green', *NATIVE) for reviewed in (True, False))])
@pytest.mark.parametrize('rows,why', [(SHOWN['released'], USED), (AGAIN, None), (OSError('forge'), 'could not be read')])
def test_every_way_to_a_landing_on_the_other_forge_asks_too(lane, drain, place, monkeypatch, name, reviewed, rows, why):  # noqa: F811
    """No job recorded a hold, so nothing but the label history says that there was one.
    The head lands with or without a review, because nothing demands one here."""
    place('own', complete())
    if reviewed and name not in ('approve', 'late-approve'):
        approved(drain.tracker, 'asked', monkeypatch)
    request = drain.fake.request
    used = [dict(id=1, body=notice(10), created_at=iso(1500), updated_at=iso(1500))]
    monkeypatch.setattr(cli, '_lifecycle_api', lambda rec: lambda path: (
        (used if 'page=1' in path.split('&') else []) if '/issues/7/comments?per_page' in path else request(path)))
    drain.fake.timeline = rows
    result = lane(name)
    assert result.merged is (why is None), result.out
    assert why is None or why in result.out and result.settled is None
