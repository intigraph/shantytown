"""Waiting assignments remain visible without consuming actionable slots (awy9)."""
import pytest
from shantytown.files import FilesTracker
from shantytown.plate_capacity import size, ensure_room, PlateFull


def test_ten_assignments_four_external_allow_exactly_four_more(tmp_path, monkeypatch):
    monkeypatch.setenv('HOME', str(tmp_path))
    tracker = FilesTracker(tmp_path/'items')
    waiting = [tracker.create('Waiting', assignee='worker', labels=['blocked:external']) for _ in range(4)]
    before = {i.id: tracker._path(i.id).read_bytes() for i in waiting}
    for _ in range(6): tracker.create('Actionable', assignee='worker')
    assert size(tracker, 'worker') == 6
    for _ in range(4):
        ensure_room(tracker, 'worker', candidate={'title':'New'})
        tracker.create('New', assignee='worker')
    with pytest.raises(PlateFull): ensure_room(tracker, 'worker', candidate={'title':'Eleventh'})
    assert {i.id: tracker._path(i.id).read_bytes() for i in waiting} == before


@pytest.mark.parametrize('labels', [['parked:review'], ['parked:by-design'], ['blocked:external'], ['waiting-on:human']])
def test_explicit_wait_markers_do_not_consume_a_slot(tmp_path, monkeypatch, labels):
    monkeypatch.setenv('HOME', str(tmp_path))
    tracker = FilesTracker(tmp_path/'items');tracker.create('Waiting', assignee='worker', labels=labels)
    assert size(tracker, 'worker') == 0


@pytest.mark.parametrize('label', ['parked:review', 'blocked:external'])
def test_waiting_ids_remain_visible_and_return_to_capacity_when_released(tmp_path, monkeypatch, label):
    from shantytown.plate_capacity import capacity_partition, ensure_update_room
    monkeypatch.setenv('HOME', str(tmp_path))
    tracker=FilesTracker(tmp_path/'items')
    for _ in range(10): tracker.create('Actionable', assignee='worker')
    wait=tracker.create('Waiting', assignee='worker', labels=[label])
    counted,waiting=capacity_partition(tracker,'worker')
    assert len(counted)==10 and [x['id'] for x in waiting]==[wait.id]
    with pytest.raises(PlateFull):ensure_update_room(tracker,'worker',wait,vars(wait)|{'labels':[]})


@pytest.mark.parametrize('actionable', [9, 10])
def test_external_wait_release_checks_capacity_before_producer_write(tmp_path, monkeypatch, actionable):
    from shantytown.plate_capacity import guard_producers
    monkeypatch.setenv('HOME', str(tmp_path))
    tracker = FilesTracker(tmp_path / 'items')
    for _ in range(actionable):
        tracker.create('Actionable', assignee='worker')
    wait = tracker.create('Waiting', assignee='worker', labels=['blocked:external'])
    assert wait.blocker_kind == 'blocked:external'
    before = tracker._path(wait.id).read_bytes()
    guard_producers(tracker, lambda *args: pytest.fail('unexpected pool notification'))
    if actionable == 10:
        with pytest.raises(PlateFull):
            tracker.update(wait.id, labels=[])
        assert tracker._path(wait.id).read_bytes() == before
        assert size(tracker, 'worker') == 10
    else:
        tracker.update(wait.id, labels=[])
        assert tracker.get(wait.id).blocker_kind is None
        assert size(tracker, 'worker') == 10


def test_only_positive_external_dependency_evidence_frees_a_slot(tmp_path, monkeypatch):
    from shantytown.answer import Answer
    from shantytown.plate_capacity import CapacityUnknown,capacity_partition
    monkeypatch.setenv('HOME', str(tmp_path))
    row=dict(id='work',title='Work',assignee='worker',status='in_progress')
    class Tracker:
        def capacity_rows(self,owner):return Answer.complete_read([row],how='fixture')
        def capacity_waiting_ids(self,owner,rows,**kwargs):return self.answer
    t=Tracker();t.answer=Answer.complete_read({'work'},how='positive witness')
    assert capacity_partition(t,'worker')==([],[row])
    t.answer=Answer.complete_read(set(),how='own blocker or no known blocker')
    assert size(t,'worker')==1
    t.answer=Answer.capped(set(),how='fixture',caveat='dependency read failed')
    with pytest.raises(CapacityUnknown):size(t,'worker')


def test_legacy_blockers_owned_here_still_count_and_missing_stays_counted(tmp_path,monkeypatch):
    from shantytown.answer import Answer
    from shantytown.protocols import WorkItem
    monkeypatch.setenv('HOME',str(tmp_path))
    row=dict(id='work',title='Work',assignee='worker',status='open',open_blockers=['block'])
    class Tracker:
        def capacity_rows(self,owner):return Answer.complete_read([row],how='fixture')
        def get(self,identifier):
            if self.owner=='missing':raise ValueError('unreadable')
            return WorkItem(id='block',title='Block',status='open',assignee=self.owner)
    t=Tracker()
    for owner,count in [('worker',1),('rig/worker',1),('other',0),(None,0),('missing',1)]:
        t.owner=owner;assert size(t,'worker')==count


def test_native_external_blockers_scoped_and_bounded(monkeypatch):
    from types import SimpleNamespace
    from shantytown import seeds_plate as s
    seen=[]
    def query(proof,q,timeout):
        seen.append(q);return {'rows':[{'id':'w0'}]}
    monkeypatch.setattr(s,'_query',query)
    proof=SimpleNamespace(graph='https://example.test/board')
    rows=[{'id':f'w{i}'} for i in range(126)]
    # First batch witnesses w0; second is empty.
    def query(proof,q,timeout):
        seen.append(q);return {'rows':[{'id':'w0'}] if len(seen)==1 else []}
    monkeypatch.setattr(s,'_query',query)
    assert s.external_blocked_ids(proof,'rig/worker',rows)=={'w0'}
    assert len(seen)==2
    assert all('SELECT DISTINCT ?id' in q and 'LIMIT 126' in q for q in seen)
    assert all('blockedOn' in q and 'https://schema.org/agent' in q for q in seen)
    assert all('principal/worker' in q and '"rig/worker"' in q for q in seen)
    assert all('"closed"' not in q and '"tombstone"' not in q for q in seen)
    monkeypatch.setattr(s,'_query',lambda *a:{'rows':[{'id':'outside-scope'}]})
    with pytest.raises(ValueError,match='invalid external'):s.external_blocked_ids(proof,'worker',rows)


def test_roster_wait_subset_does_not_escape_candidates_or_admission(monkeypatch):
    from shantytown.answer import Answer
    from shantytown.sd import SdTracker
    t=SdTracker(quipu='https://example.test',prefix='fixture')
    t._roster_waiting={'worker':Answer.complete_read({'work','parked'},how='render')}
    assert t.capacity_waiting_ids('worker',[{'id':'work'}]).exact()=={'work'}
    # Mutation admission cannot borrow the frozen positive render.
    monkeypatch.setattr(t,'_use_remote_projection',lambda:False)
    assert t.capacity_waiting_ids('worker',[{'id':'work'}],admission=True).exact()==set()
