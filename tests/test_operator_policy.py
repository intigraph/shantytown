"""[operator]: no person's name is built into shantytown."""
import pytest

from shantytown import config


def _load(tmp_path, body):
    (tmp_path / "shantytown.toml").write_text(body)
    return config.load(tmp_path)


def test_neutral_defaults():
    p = config.OperatorPolicy()
    assert p.name == "operator" and p.notes == "operator"
    assert p.ask_labels == {"needs-operator", "blocked:human", "desk", "decision-needed", "decision-operator"}
    assert (p.ask_title_prefix, p.directive_label, p.person_id) == (
        "ask operator", "operator-directive", "person-operator")


def test_deployment_names_its_operator(tmp_path):
    cfg = _load(tmp_path, '[operator]\nname = "avery"\nnotes_prefix = "av"\n'
                          'repository_aliases = { "old-owner/quipu" = "intigraph/quipu" }\n')
    p = cfg.operator
    assert p.needs_label == "needs-avery" and p.decision_label == "decision-avery"
    assert p.blocked_label == "blocked:needs-avery" and p.needs_decision_label == "needs-avery-decision"
    assert p.notes == "av" and p.directive_label == "avery-directive"
    assert p.canonical_repo("Old-Owner/Quipu") == "intigraph/quipu"
    assert p.canonical_repo("other/repo") == "other/repo"


@pytest.mark.parametrize("body", [
    '[operator]\nname = "Avery Smith"\n',
    '[operator]\nname = 3\n',
    '[operator]\nnotes_prefix = "a b"\n',
    '[operator]\nrepository_aliases = { "noslash" = "intigraph/quipu" }\n',
    '[operator]\nnick = "x"\n',
])
def test_invalid_operator_config_is_refused(tmp_path, body):
    with pytest.raises(config.ConfigError):
        _load(tmp_path, body)


def test_configured_operator_drives_matchers(monkeypatch):
    from shantytown import ask_visibility, gate_backstop, operator_policy, ruling_memory
    policy = config.OperatorPolicy(name="avery", notes_prefix="av")
    monkeypatch.setattr(operator_policy, "current", lambda root=None: policy)
    assert ask_visibility.is_ask({"labels": ["needs-avery"]})
    assert not ask_visibility.is_ask({"labels": ["needs-operator"]})
    assert ask_visibility.is_ask({"title": "ASK Avery: pick one"})
    assert ruling_memory.marker().fullmatch("[from avery] Avery ruling: ship it today")
    assert not ruling_memory.marker().fullmatch("[from operator] operator ruling: ship it today")
    notes = "av_quote: do it\nav_source: chat\nav_ask_at: 2026-12-01T00:00:00Z"
    assert gate_backstop.operator_ask(notes) is not None
    assert gate_backstop.operator_ask(notes.replace("av_", "operator_")) is None


def test_accessor_reads_the_deployment_file(tmp_path, monkeypatch):
    import importlib
    import os
    from shantytown import operator_policy
    real = importlib.reload(operator_policy)   # undo the conftest pin for this test
    path = config.config_path(tmp_path)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text('[operator]\nname = "avery"\n')
    assert real.current(tmp_path).name == "avery"
    replacement = tmp_path / "replacement"
    replacement.write_text('[operator]\nname = "blair"\n')
    stamp = path.stat().st_mtime_ns
    os.utime(replacement, ns=(stamp, stamp))
    replacement.replace(path)
    assert real.current(tmp_path).name == "blair"
    assert real.current(tmp_path / "absent").name == "operator"


def test_independent_operator_settings(tmp_path, monkeypatch):
    from shantytown import ask_visibility, doctor, operator_policy, pr_auto_merge
    policy = _load(tmp_path, '''[operator]
display_name = "Duty Manager"
needs_label = "needs-review"
decision_label = "pending-choice"
quipu_repo = "example/graph"
desirepath_repo = "example/signal"
''').operator
    monkeypatch.setattr(operator_policy, "current", lambda: policy)
    assert ask_visibility.is_ask({"title": "ASK Duty Manager: review"})
    assert ask_visibility.is_ask({"labels": ["pending-choice"]})
    assert ask_visibility.is_ask({"labels": ["needs-review"]})
    assert not ask_visibility.is_ask({"labels": ["needs-operator"]})
    spec = next(s for s in doctor.SPECS if s.name == "desirepath")
    assert doctor._install_steps(spec, None) == ("go install github.com/example/signal/cmd/dp@latest",)
    with pytest.raises(pr_auto_merge.eph.Refused):
        pr_auto_merge.quipu_ci_authority("example/graph", 1, "", {}, None)


def test_mixed_case_operator_labels_keep_human_work_out_of_dispatch(tmp_path, monkeypatch):
    from shantytown import ask_visibility, inbox, operator_policy

    policy = _load(tmp_path, '[operator]\nneeds_label = "Needs-Review"\ndecision_label = "Pending-Choice"\n').operator
    monkeypatch.setattr(operator_policy, "current", lambda root=None: policy)
    for label in ("Pending-Choice", "pending-choice", "PENDING-CHOICE"):
        assert inbox.is_decision([label])
        assert ask_visibility.is_ask({"labels": [label]})
    for label in ("Needs-Review", "needs-review", "NEEDS-REVIEW"):
        assert inbox.is_unfeedable("Choose", [label])
        assert ask_visibility.is_ask({"labels": [label]})
    assert not inbox.is_decision(["pending-choice-extra"])
    assert not inbox.is_unfeedable("Choose", ["needs-review-extra"])
