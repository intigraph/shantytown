"""A Stop hook reads its owner plate once and shares complete answers (n0wc)."""
import pytest

from shantytown import owner_display_cache, seeds_plate, seeds_read_cache as cache
from shantytown.answer import Answer


def _moving_projection(calls):
    @seeds_plate._retry_owner_projection
    def read(proof, agent, *, timeout=30, recovery_tokens=3):
        calls.append(agent)
        raise cache.WatermarkMoved("fixture watermark moved")
    return read


def test_outside_a_hook_a_moved_watermark_still_restarts(monkeypatch):
    monkeypatch.setattr(cache, "projection_pause", lambda budget: True)
    calls = []
    answer = _moving_projection(calls)(object(), "ian", timeout=1)
    assert len(calls) == 3
    assert not answer.complete


def test_a_hook_read_restarts_once_on_a_moved_watermark_then_reports_unknown(monkeypatch):
    monkeypatch.setattr(cache, "projection_pause", lambda budget: True)
    calls = []
    with owner_display_cache.hook_reads():
        answer = _moving_projection(calls)(object(), "ian", timeout=1)
    assert calls == ["ian", "ian"]
    assert not answer.complete
    assert "unreadable" in answer.caveat


def test_the_hook_scope_ends_with_its_block():
    with owner_display_cache.hook_reads():
        assert owner_display_cache.single_attempt()
    assert not owner_display_cache.single_attempt()


def test_a_hook_scope_shares_complete_owner_rows_between_stops(monkeypatch, tmp_path):
    monkeypatch.setenv("ST_SEEDS_STALE_TTL", "60")
    monkeypatch.setattr(cache, "_directory", lambda: tmp_path)
    reads = []

    @owner_display_cache.shared_owner_display(seeds_plate.RenderShapeReads)
    def owner_rows(proof, agent, *, timeout=30, shape_reads=None):
        reads.append(agent)
        return Answer.complete_read([{"id": "aegis-x", "status": "in_progress"}], how="fixture")

    class Proof:
        quipu_url, graph = "https://quipu.test", "https://seeds.test/board"

    for _stop in range(3):
        with owner_display_cache.hook_reads():
            rows = owner_rows(Proof(), "ian", timeout=5).exact()
        assert rows == [{"id": "aegis-x", "status": "in_progress"}]
    assert reads == ["ian"]


def test_an_incomplete_hook_read_is_never_shared(monkeypatch, tmp_path):
    monkeypatch.setenv("ST_SEEDS_STALE_TTL", "60")
    monkeypatch.setattr(cache, "_directory", lambda: tmp_path)
    reads = []

    @owner_display_cache.shared_owner_display(seeds_plate.RenderShapeReads)
    def owner_rows(proof, agent, *, timeout=30, shape_reads=None):
        reads.append(agent)
        return Answer.capped([], how="fixture",
                             caveat=f"owner plate unreadable: {owner_display_cache.CONSISTENCY_MOVED}")

    class Proof:
        quipu_url, graph = "https://quipu.test", "https://seeds.test/board"

    for _stop in range(2):
        with owner_display_cache.hook_reads():
            answer = owner_rows(Proof(), "ian", timeout=5)
            assert not answer.complete
            assert "shared stale fetch failed" not in (answer.caveat or "")
    # An incomplete single attempt is the leader's own answer. The next
    # stop makes its own attempt instead of inheriting a broadcast refusal,
    # and nothing complete was ever published.
    assert reads == ["ian", "ian"]
    assert not list(tmp_path.glob("ttlr-*.json"))


def test_a_store_refusal_is_still_shared_by_the_waiting_cohort(monkeypatch, tmp_path):
    monkeypatch.setenv("ST_SEEDS_STALE_TTL", "60")
    monkeypatch.setattr(cache, "_directory", lambda: tmp_path)
    reads = []

    @owner_display_cache.shared_owner_display(seeds_plate.RenderShapeReads)
    def owner_rows(proof, agent, *, timeout=30, shape_reads=None):
        reads.append(agent)
        return Answer.capped([], how="fixture", caveat="HTTP 503 from the store")

    class Proof:
        quipu_url, graph = "https://quipu.test", "https://seeds.test/board"

    for _stop in range(2):
        with owner_display_cache.hook_reads():
            assert not owner_rows(Proof(), "ian", timeout=5).complete
    assert reads == ["ian"]


def test_a_moved_watermark_answer_carries_the_consistency_mark(monkeypatch):
    monkeypatch.setattr(cache, "projection_pause", lambda budget: True)
    with owner_display_cache.hook_reads():
        answer = _moving_projection([])(object(), "ian", timeout=1)
    assert owner_display_cache.CONSISTENCY_MOVED in answer.caveat


def test_a_store_timeout_answer_has_no_consistency_mark(monkeypatch):
    monkeypatch.setattr(cache, "projection_pause", lambda budget: True)

    @seeds_plate._retry_owner_projection
    def read(proof, agent, *, timeout=30, recovery_tokens=3, candidate_batch_size=None):
        raise seeds_plate.CandidateReadTimeout(4)

    with owner_display_cache.hook_reads():
        answer = read(object(), "ian", timeout=1)
    assert owner_display_cache.CONSISTENCY_MOVED not in answer.caveat


def test_a_hook_read_does_not_restart_a_store_timeout(monkeypatch):
    monkeypatch.setattr(cache, "projection_pause", lambda budget: True)
    calls = []

    @seeds_plate._retry_owner_projection
    def read(proof, agent, *, timeout=30, recovery_tokens=3, candidate_batch_size=None):
        calls.append(agent)
        raise seeds_plate.CandidateReadTimeout(4)

    with owner_display_cache.hook_reads():
        assert not read(object(), "ian", timeout=1).complete
    assert calls == ["ian"]


def test_a_hook_read_completes_after_one_moved_watermark(monkeypatch):
    monkeypatch.setattr(cache, "projection_pause", lambda budget: True)
    calls = []

    @seeds_plate._retry_owner_projection
    def read(proof, agent, *, timeout=30, recovery_tokens=3):
        calls.append(agent)
        if len(calls) == 1:
            raise cache.WatermarkMoved("fixture watermark moved")
        return Answer.complete_read([], how="fixture")

    with owner_display_cache.hook_reads():
        assert read(object(), "ian", timeout=1).complete
    assert calls == ["ian", "ian"]


def test_a_waiting_stop_hook_gets_the_read_timeout_not_five_seconds(monkeypatch, tmp_path):
    monkeypatch.setenv("ST_SEEDS_STALE_TTL", "60")
    monkeypatch.setattr(cache, "_directory", lambda: tmp_path)
    seen = {}
    real = owner_display_cache.coalesce

    def spy(*args, **kwargs):
        seen["max_wait"] = kwargs.get("max_wait")
        return real(*args, **kwargs)

    monkeypatch.setattr(owner_display_cache, "coalesce", spy)

    @owner_display_cache.shared_owner_display(seeds_plate.RenderShapeReads)
    def owner_rows(proof, agent, *, timeout=30, shape_reads=None):
        return Answer.complete_read([], how="fixture")

    class Proof:
        quipu_url, graph = "https://quipu.test", "https://seeds.test/board"

    with owner_display_cache.hook_reads():
        assert owner_rows(Proof(), "ian", timeout=30).complete
    assert seen["max_wait"] == 30


@pytest.mark.parametrize("mode", ["send", "drain", "haul"])
def test_every_stop_mode_runs_inside_the_hook_scope(monkeypatch, tmp_path, mode):
    from shantytown import stop_event
    seen = []
    monkeypatch.setattr(stop_event, "_dispatch",
                        lambda *a: seen.append(owner_display_cache.single_attempt()) or 0)
    monkeypatch.setattr(stop_event, "_stop_identity", lambda reg, panes, me: "ian")
    monkeypatch.setattr(stop_event, "Tmux", lambda socket: None)
    monkeypatch.setattr(stop_event, "declared_socket", lambda root: None)
    monkeypatch.setattr("shantytown.job_launch.local_job", lambda: None)
    monkeypatch.setenv("SHANTY_AGENT", "ian")
    assert stop_event._main([mode, "--root", str(tmp_path)]) == 0
    assert seen == [True]
