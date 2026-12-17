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
    from shantytown import operator_policy
    real = importlib.reload(operator_policy)   # undo the conftest pin for this test
    path = config.config_path(tmp_path)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text('[operator]\nname = "avery"\n')
    assert real.current(tmp_path).name == "avery"
    assert real.current(tmp_path / "absent").name == "operator"


# The real loader, captured before the conftest fixture pins neutral defaults.
from shantytown import operator_policy as _op  # noqa: E402
_REAL_LOAD = _op._load
OLD_NS = "https://old.example/quechua/ns#"


def _deployment(tmp_path, body):
    path = config.config_path(tmp_path)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(body)
    return tmp_path


@pytest.fixture
def real_policy(monkeypatch):
    monkeypatch.setattr(_op, "_load", _REAL_LOAD)
    _op._CACHE.clear()
    yield _op
    _op._CACHE.clear()


def test_a_typo_elsewhere_keeps_the_operator_and_its_aliases(tmp_path, real_policy):
    # Red on the whole-file read: load_or_default turned this typo into the
    # neutral defaults, dropping the handle, its ask labels and the aliases.
    root = _deployment(tmp_path, f'[operator]\nname = "avery"\nvocabulary_aliases = ["{OLD_NS}"]\n'
                                 '\n[haul]\ntypo_key = 1\n')
    with pytest.raises(config.ConfigError):
        config.load(root)
    policy = real_policy.current(root)
    assert policy.name == "avery" and policy.vocabulary_aliases == (OLD_NS,)
    assert "needs-avery" in policy.ask_labels


@pytest.mark.parametrize("body", [
    '[operator]\nname = "Not A Handle"\n',
    '[operator]\nname = "avery"\nnick = "x"\n',
    'operator = "avery"\n',
    '[operator\nname = "avery"\n',   # not TOML at all: [operator] cannot be read
])
def test_unreadable_operator_table_raises_and_never_defaults(tmp_path, real_policy, body):
    root = _deployment(tmp_path, body)
    for accessor in (real_policy.current, real_policy.checked):
        with pytest.raises(real_policy.Unreadable, match="operator policy UNKNOWN"):
            accessor(root)


def test_absent_file_or_table_is_the_neutral_default(tmp_path, real_policy):
    assert real_policy.current(tmp_path / "absent").name == "operator"
    root = _deployment(tmp_path, '[haul]\ntypo_key = 1\n')
    assert real_policy.current(root) == config.OperatorPolicy()


def test_gate_paths_refuse_on_an_unreadable_operator_table(tmp_path, monkeypatch, real_policy):
    """haul, the Rule Zero feed, stranded release and the backstop never act on
    "operator" while the deployment's own handle is unknown."""
    from shantytown import feed_check, gate_backstop, inbox, stop_event, stranded_work
    root = _deployment(tmp_path, '[operator]\nname = "Not A Handle"\n')
    monkeypatch.setenv("SHANTY_ROOT", str(root))
    row = {"id": "a-1", "title": "ASK avery: pick one", "assignee": "w1", "status": "open",
           "labels": ["needs-avery"], "priority": 2}
    gates = {
        "haul": lambda: stop_event._assigned_to("w1", [row]),
        "rule-zero": lambda: feed_check.hauls([row]),
        "dispatch": lambda: feed_check.dispatchable(set(), [dict(row, assignee="")]),
        "decision": lambda: inbox.is_decision(row["labels"]),
        "stranded": lambda: stranded_work.eligible(row),
        "backstop": lambda: gate_backstop.operator_ask("avery_quote: do it"),
    }
    for name, gate in gates.items():
        with pytest.raises(real_policy.Unreadable, match="operator policy UNKNOWN"):
            gate()


def test_current_honours_the_callers_root(tmp_path, monkeypatch, real_policy):
    first = _deployment(tmp_path / "a", '[operator]\nname = "avery"\n')
    second = _deployment(tmp_path / "b", '[operator]\nname = "blair"\n')
    monkeypatch.setenv("SHANTY_ROOT", str(second))
    assert real_policy.current(first).name == "avery"
    assert real_policy.current().name == "blair"
    from shantytown import ruling_memory
    assert ruling_memory.marker(first).fullmatch("[from avery] Avery ruling: ship it today")
    assert "person-avery" in ruling_memory.command({"chose": "ship"}, first)


def test_the_stop_hook_read_does_not_import_the_cli(tmp_path):
    # The Stop hook reads with no root in hand; resolving it through the CLI
    # module cost about 150 ms per stop.
    import os
    import subprocess
    import sys
    code = ("import sys, shantytown.operator_policy as o; o.current(); "
            "print('shantytown.cli' in sys.modules)")
    env = dict(os.environ, SHANTY_ROOT=str(tmp_path))
    out = subprocess.run([sys.executable, "-c", code], capture_output=True, env=env,
                         text=True, check=True).stdout.strip()
    assert out == "False"


def test_ignore_handles_is_validated(tmp_path):
    assert _load(tmp_path, '[operator]\nignore_handles = ["sattler"]\n').operator.ignore_handles == ("sattler",)
    with pytest.raises(config.ConfigError):
        _load(tmp_path, '[operator]\nignore_handles = ["Not A Handle"]\n')


@pytest.fixture
def ranking_root(tmp_path, monkeypatch, real_policy):
    other = _deployment(tmp_path / "other", '[operator]\nname = "blair"\n')
    monkeypatch.setenv("SHANTY_ROOT", str(other))
    return _deployment(tmp_path / "selected", f'[operator]\nname = "avery"\nvocabulary_aliases = ["{OLD_NS}"]\n')


def test_backlog_uses_selected_root(ranking_root):
    from shantytown import backlog_rank
    item = dict(id="one", revision=1)

    def reader(root, name, params, **bounds):
        assert params["directive_label"] == "avery-directive"
        return [dict(item, sampled_at=params["now"], deferral_observation="UNKNOWN")]

    assert backlog_rank.ordered(ranking_root, [item], owner="ada", board="urn:board", reader=reader) == [item]


def test_directive_links_use_selected_root(ranking_root, monkeypatch):
    import json
    from types import SimpleNamespace
    from shantytown import _deadline_http, directive_rank, quipu
    onto = "https://example.invalid/ontology/"
    proof = SimpleNamespace(graph="urn:board", quipu_url="https://example.invalid")
    monkeypatch.setattr(quipu, "resolve_onto", lambda **kw: onto)

    def post(url, body, headers, **bounds):
        query = json.loads(body)["query"]
        assert "avery-directive" in query and "blair-directive" not in query
        assert OLD_NS in query
        rows = [{"directive": "label:avery-directive", "target": onto + "one"}]
        return json.dumps(dict(rows=rows, count=1, truncated=False))

    monkeypatch.setattr(_deadline_http, "post", post)
    assert directive_rank.read_links(ranking_root, proof=proof) == {"one": {"label:avery-directive"}}


def test_directive_row_labels_use_selected_root(ranking_root):
    from shantytown import directive_rank
    rows = [dict(id="one", labels=["avery-directive"])]
    marked = directive_rank.load(ranking_root, rows, reader=lambda root: {})
    assert marked[0]["directive_links"] == ["label:avery-directive"]
