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


def test_a_hook_read_makes_one_attempt_and_reports_unknown(monkeypatch):
    monkeypatch.setattr(cache, "projection_pause", lambda budget: True)
    calls = []
    with owner_display_cache.hook_reads():
        answer = _moving_projection(calls)(object(), "ian", timeout=1)
    assert calls == ["ian"]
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
        return Answer.capped([], how="fixture", caveat="owner plate unreadable")

    class Proof:
        quipu_url, graph = "https://quipu.test", "https://seeds.test/board"

    for _stop in range(2):
        with owner_display_cache.hook_reads():
            assert not owner_rows(Proof(), "ian", timeout=5).complete
    # The second stop inside the shared one-second backoff reads the refusal,
    # not Quipu, and nothing complete was ever published.
    assert reads == ["ian"]
    assert not list(tmp_path.glob("ttlr-*.json"))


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
