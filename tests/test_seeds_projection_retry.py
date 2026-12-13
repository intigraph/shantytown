"""Short watermark retries retain the cap, shared budget and fail-closed proof."""
import json,time
from urllib.error import URLError
import pytest
from shantytown import seeds_read_cache as cache

class Response:
    status=200
    def __enter__(self):return self
    def __exit__(self,*a):pass
    def read(self,size):return json.dumps(dict(store_id='store',watermark_tx=10)).encode()

@pytest.mark.parametrize('wrapped',[False,True])
@pytest.mark.parametrize('cap',[1,2])
def test_short_watermark_timeout_recovers_without_widening_cap(monkeypatch,wrapped,cap):
    calls=[];sleeps=[]
    def send(request,timeout):
        calls.append(timeout)
        if len(calls)==1:
            error=TimeoutError('fixture short read')
            raise URLError(error) if wrapped else error
        return Response()
    monkeypatch.setattr(cache.time,'sleep',sleeps.append)
    budget=dict(remaining=2,deadline=time.monotonic()+90)
    with cache.projection_reads(budget):
        assert cache._watermark('https://example.test',cap,send)==('store',10)
    assert calls==[min(cap,2)]*2
    assert sleeps==[.1]
    assert budget['remaining']==1

def test_watermark_recovery_cannot_add_an_unbounded_inner_retry(monkeypatch):
    calls=[];sleeps=[]
    def send(request,timeout):calls.append(timeout);raise TimeoutError('still unavailable')
    monkeypatch.setattr(cache.time,'sleep',sleeps.append)
    budget=dict(remaining=2,deadline=time.monotonic()+90)
    with cache.projection_reads(budget),pytest.raises(TimeoutError):
        cache._watermark('https://example.test',30,send)
    assert calls==[4,2]
    assert sleeps==[.1]
    assert budget['remaining']==0

def test_non_timeout_failure_is_never_a_retry_permission(monkeypatch):
    calls=[]
    def send(request,timeout):calls.append(timeout);raise ValueError('malformed proof')
    budget=dict(remaining=2,deadline=time.monotonic()+90)
    with cache.projection_reads(budget),pytest.raises(ValueError,match='malformed'):
        cache._watermark('https://example.test',30,send)
    assert calls==[4]
    assert budget['remaining']==2

def test_ordinary_single_query_keeps_its_existing_timeout_refusal():
    calls=[]
    def send(request,timeout):calls.append(timeout);raise TimeoutError('no projection')
    with pytest.raises(TimeoutError):cache._watermark('https://example.test',30,send)
    assert calls==[2]

def test_expired_projection_never_starts_another_watermark_call():
    calls=[]
    def send(request,timeout):calls.append(timeout);return Response()
    budget=dict(remaining=2,deadline=time.monotonic()-1)
    with cache.projection_reads(budget),pytest.raises(ValueError,match='time budget'):
        cache._watermark('https://example.test',30,send)
    assert not calls


def test_spent_recovery_tokens_do_not_starve_entity_repairs(monkeypatch):
    """aegis-a5pr: timeouts spend restart tokens; repairs have their own allowance."""
    calls=[]
    def send(request,timeout):
        calls.append(timeout)
        if len(calls)<2:raise TimeoutError('brief writer pressure')
        return Response()
    monkeypatch.setattr(cache.time,'sleep',lambda delay:None)
    budget=dict(remaining=2,deadline=time.monotonic()+90)
    with cache.projection_reads(budget):
        assert cache._watermark('https://example.test',30,send)==('store',10)
        assert budget['remaining']==0
        cache.repair_entities(cache.EntityChanges({'urn:test'},('store',10)))
    assert len(calls)==2 and budget['repairs']==cache.REPAIR_ALLOWANCE-1


def test_entity_repairs_are_bounded_and_end_as_a_consistency_move():
    budget=dict(remaining=1,deadline=time.monotonic()+90)
    change=cache.EntityChanges({'urn:test'},('store',10))
    with cache.projection_reads(budget):
        for _ in range(cache.REPAIR_ALLOWANCE):
            cache.repair_entities(change)
        with pytest.raises(cache.RepairBudgetExhausted) as raised:
            cache.repair_entities(change)
    assert isinstance(raised.value,cache.WatermarkMoved)
    assert budget['remaining']==1  # repairs never spend restart tokens


def test_entity_repairs_still_respect_the_projection_deadline():
    budget=dict(remaining=2,deadline=time.monotonic()-1)
    with cache.projection_reads(budget),pytest.raises(ValueError,match='time budget'):
        cache.repair_entities(cache.EntityChanges({'urn:test'},('store',10)))


def test_unreadable_url_error_is_not_a_timeout_retry(monkeypatch):
    calls=[]
    def send(request,timeout):calls.append(timeout);raise URLError('not a timeout')
    budget=dict(remaining=2,deadline=time.monotonic()+90)
    with cache.projection_reads(budget),pytest.raises(URLError):
        cache._watermark('https://example.test',30,send)
    assert len(calls)==1
    assert budget['remaining']==2


@pytest.mark.parametrize("delay, expected", [(3, [4]), (5, [4, 2])])
def test_projection_pools_short_timeout_slots(monkeypatch, delay, expected):
    calls = []
    monkeypatch.setattr(cache.time, "sleep", lambda _: None)

    def send(request, timeout):
        calls.append(timeout)
        if len(calls) == 1 and delay > timeout:
            raise URLError(TimeoutError())
        return Response()

    budget = dict(remaining=2, deadline=time.monotonic() + 90)
    with cache.projection_reads(budget):
        assert cache._watermark("https://example.test", 30, send) == ("store", 10)
    assert calls == expected
    assert budget["remaining"] == (2 if delay == 3 else 0)


@pytest.mark.parametrize("tokens, caller, left, expected", [
    (0, 30, 90, 2), (1, 30, 90, 2), (2, 3, 90, 2), (2, 30, 1.5, 1.5),
])
def test_short_or_constrained_projection_keeps_cap(monkeypatch, tokens, caller, left, expected):
    monkeypatch.setattr(cache.time, "monotonic", lambda: 100)
    calls = []

    def send(request, timeout):
        calls.append(timeout)
        return Response()

    with cache.projection_reads(dict(remaining=tokens, deadline=100 + left)):
        cache._watermark("https://example.test", caller, send)
    assert calls == [expected]


def test_pooled_timeout_rechecks_deadline_before_last_attempt(monkeypatch):
    now = [100.0]
    calls = []
    monkeypatch.setattr(cache.time, "monotonic", lambda: now[0])
    monkeypatch.setattr(cache.time, "sleep", lambda delay: now.__setitem__(0, now[0] + delay))

    def send(request, timeout):
        calls.append(timeout)
        now[0] += timeout
        raise TimeoutError()

    budget = dict(remaining=2, deadline=105)
    with cache.projection_reads(budget), pytest.raises(TimeoutError):
        cache._watermark("https://example.test", 30, send)
    assert calls == pytest.approx([4, .9])
    assert budget["remaining"] == 0
