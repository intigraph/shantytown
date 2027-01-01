from dataclasses import replace
from types import SimpleNamespace

import pytest

from shantytown import config, dream, sprint_boundary as sb
from shantytown.files import FilesTracker

DAY = 86400.0
RESET = 1_800_000_000.0


class Reg:
    def __init__(self, *cards):
        self.cards = cards

    def all(self):
        return SimpleNamespace(exact=lambda: list(self.cards))


def card(name, role):
    return SimpleNamespace(name=name, role=role, harness="codex")


def setup(tmp_path, **sprint):
    cfg = config.Config()
    cfg = replace(cfg, dream=replace(cfg.dream, sprint=replace(
        cfg.dream.sprint, enabled=True, **sprint)))
    reg = Reg(card("sattler", "administrator"), card("dearing", "lead"),
              card("harding", "lead"), card("ian", "worker"))
    return cfg, reg, FilesTracker(tmp_path / "items")


def reading(pct, reset=RESET):
    return SimpleNamespace(pct=pct, reset_at=reset, ok=True)


def labels(item):
    return list(item.labels)


def step(tmp_path, cfg, reg, tracker, pct, reset=RESET):
    return sb.step(tmp_path, cfg, reg, tracker, reading(pct, reset), now=reset - DAY)


def test_crossing_emits_once_and_staying_above_does_not(tmp_path):
    cfg, reg, tracker = setup(tmp_path)
    assert step(tmp_path, cfg, reg, tracker, 40) == {}      # baseline
    assert step(tmp_path, cfg, reg, tracker, 59.9) == {}
    out = step(tmp_path, cfg, reg, tracker, 61)
    assert set(out["lanes"]) == {"dearing", "harding"}
    assert step(tmp_path, cfg, reg, tracker, 75) == {}
    assert step(tmp_path, cfg, reg, tracker, 50) == {}
    assert step(tmp_path, cfg, reg, tracker, 65) == {}       # same sprint: no re-emit


def test_first_observation_above_the_line_is_not_a_crossing(tmp_path):
    cfg, reg, tracker = setup(tmp_path)
    assert step(tmp_path, cfg, reg, tracker, 80) == {}
    assert step(tmp_path, cfg, reg, tracker, 85) == {}
    assert not tracker.root.exists()


def test_reset_emits_for_an_uncrossed_sprint_and_not_for_a_crossed_one(tmp_path):
    cfg, reg, tracker = setup(tmp_path)
    step(tmp_path, cfg, reg, tracker, 20)
    out = step(tmp_path, cfg, reg, tracker, 1, reset=RESET + 7 * DAY)
    assert out and sb._read(tmp_path / sb.STATE_FILE)["emitted"] == [f"seven_day:{int(RESET)}"]
    # The next sprint crosses, then resets: it was already reported once.
    step(tmp_path, cfg, reg, tracker, 70, reset=RESET + 7 * DAY)
    assert step(tmp_path, cfg, reg, tracker, 2, reset=RESET + 14 * DAY) == {}


def test_reset_jitter_is_the_same_sprint(tmp_path):
    cfg, reg, tracker = setup(tmp_path)
    step(tmp_path, cfg, reg, tracker, 20)
    assert step(tmp_path, cfg, reg, tracker, 21, reset=RESET + 30) == {}
    assert sb._read(tmp_path / sb.STATE_FILE)["reset"] == RESET


@pytest.mark.parametrize("pct,reset", [(None, RESET), (61, None), (True, RESET)])
def test_unreadable_signal_moves_nothing(tmp_path, pct, reset):
    cfg, reg, tracker = setup(tmp_path)
    step(tmp_path, cfg, reg, tracker, 40)
    before = sb._read(tmp_path / sb.STATE_FILE)
    assert sb.step(tmp_path, cfg, reg, tracker, reading(pct, reset)) == {}
    assert sb._read(tmp_path / sb.STATE_FILE) == before


def test_each_lead_gets_one_report_and_the_compile_item_lists_them(tmp_path):
    cfg, reg, tracker = setup(tmp_path)
    step(tmp_path, cfg, reg, tracker, 40)
    out = step(tmp_path, cfg, reg, tracker, 60)
    for lead, ident in out["lanes"].items():
        item = tracker.get(ident)
        assert item.assignee == lead and sb.REPORT_LABEL in labels(item)
        assert "sprint-boundary seven_day:" in item.description
        cycle = dream.State(tmp_path).read()["cycles"][ident]
        assert cycle["event"] == "sprint-boundary" and cycle["lane"] == lead
    compiled = tracker.get(out["compile"])
    assert compiled.assignee == "sattler" and sb.COMPILE_LABEL in labels(compiled)
    assert all(ident in compiled.description for ident in out["lanes"].values())
    assert "st writes no Quipu facts" in compiled.description


def test_stop_boundary_compile_has_no_weekly_pr_review(tmp_path):
    cfg, reg, tracker = setup(tmp_path)
    step(tmp_path, cfg, reg, tracker, 40)
    out = step(tmp_path, cfg, reg, tracker, 60)
    assert "PR feedback review" not in tracker.get(out["compile"]).description


def test_configured_lanes_and_administrator_win(tmp_path):
    cfg, reg, tracker = setup(tmp_path, lanes=("owen",), administrator="hammond")
    step(tmp_path, cfg, reg, tracker, 40)
    out = step(tmp_path, cfg, reg, tracker, 60)
    assert list(out["lanes"]) == ["owen"] and tracker.get(out["compile"]).assignee == "hammond"


def test_uncertain_write_leaves_a_pending_receipt_that_blocks(tmp_path, monkeypatch):
    cfg, reg, tracker = setup(tmp_path)
    step(tmp_path, cfg, reg, tracker, 40)
    real = tracker.create
    calls = []

    def flaky(title, **fields):
        calls.append(title)
        if len(calls) == 2:
            raise RuntimeError("transport")
        return real(title, **fields)
    monkeypatch.setattr(tracker, "create", flaky)
    with pytest.raises(RuntimeError):
        step(tmp_path, cfg, reg, tracker, 61)
    state = sb._read(tmp_path / sb.STATE_FILE)
    assert state["pending"]["created"] == {"dearing": state["pending"]["created"]["dearing"]}
    monkeypatch.setattr(tracker, "create", real)
    assert step(tmp_path, cfg, reg, tracker, 62, reset=RESET + 7 * DAY) == {}
    assert len(calls) == 2


def test_missing_administrator_refuses_before_writing(tmp_path):
    cfg, _reg, tracker = setup(tmp_path)
    reg = Reg(card("dearing", "lead"))
    step(tmp_path, cfg, reg, tracker, 40)
    with pytest.raises(ValueError, match="administrator UNKNOWN"):
        step(tmp_path, cfg, reg, tracker, 61)
    assert not tracker.root.exists()


def test_disabled_config_reads_nothing(tmp_path, monkeypatch):
    monkeypatch.setattr(config, "load", lambda root: config.Config())
    monkeypatch.setattr("shantytown.cli._local_governors",
                        lambda a: pytest.fail("disabled sprint read the governor"))
    assert sb.run(tmp_path, Reg()) == {}


def test_config_parses_and_refuses(tmp_path):
    path = tmp_path / "shantytown.toml"
    path.write_text('[dream.sprint]\nenabled = true\npct = 70\nlanes = ["dearing"]\n')
    sprint = config.load(tmp_path).dream.sprint
    assert sprint.enabled and sprint.pct == 70.0 and sprint.lanes == ("dearing",)
    assert sprint.window == "seven_day" and sprint.provider == "codex"
    assert config.Config().dream.sprint.enabled is False
    for bad in ("pct = 0", "pct = true", "length_hours = 0", "surprise = 1", 'lanes = "x"'):
        path.write_text(f"[dream.sprint]\n{bad}\n")
        with pytest.raises(config.ConfigError):
            config.load(tmp_path)


def test_tracker_digest_bounds_closed_to_the_sprint(tmp_path):
    rows = {"closed": [{"id": "a-1", "title": "old", "closed_at": "2020-01-01T00:00:00Z"},
                       {"id": "a-2", "title": "new", "closed_at": "2030-01-01T00:00:00Z"}],
            "in_progress": [{"id": "a-3", "title": "doing"}]}

    class T:
        def _bd(self, *args):
            status = args[args.index("--status") + 1]
            import json
            return SimpleNamespace(returncode=0, stderr="", stdout=json.dumps(
                {"issues": rows[status], "has_more": status == "in_progress"}))
    text = sb.tracker_digest(T(), "dearing", since=1_800_000_000)
    assert "closed: 1: a-2 (new)" in text and "a-1" not in text
    assert "in_progress: 1; first 50 read, more exist: a-3" in text

    class Broken:
        def _bd(self, *args):
            return SimpleNamespace(returncode=1, stderr="refused", stdout="")
    assert "closed: UNKNOWN" in sb.tracker_digest(Broken(), "dearing", 0)
