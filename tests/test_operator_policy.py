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


# [operator] handle_aliases: one operator, two names. Each check below runs
# with and without the alias so it is shown failing, not only passing.
def _aliased(tmp_path, monkeypatch, body='[operator]\nname = "stiwi"\nhandle_aliases = ["steve"]\n'):
    root = _deployment(tmp_path, body)
    monkeypatch.setenv("SHANTY_ROOT", str(root))
    _op._CACHE.clear()
    return root


@pytest.mark.parametrize("aliases, expected", [('["steve"]', True), ('[]', False)])
def test_ask_alias_title_is_an_operator_ask_only_with_the_alias(
        tmp_path, monkeypatch, real_policy, aliases, expected):
    from shantytown import ask_visibility, feed_check
    _aliased(tmp_path, monkeypatch, f'[operator]\nname = "stiwi"\nhandle_aliases = {aliases}\n')
    row = {"id": "a-1", "title": "ASK steve: pick one", "assignee": "w1", "status": "open",
           "labels": [], "priority": 2}
    assert ask_visibility.is_ask(row) is expected
    assert (not feed_check.hauls([row])) is expected
    assert ask_visibility.is_ask({"title": "ASK stiwi: pick one"})
    assert real_policy.current().ask_title_prefixes == (
        ("ask stiwi", "ask steve") if expected else ("ask stiwi",))


@pytest.mark.parametrize("aliases, expected", [('["steve"]', True), ('[]', False)])
def test_needs_alias_label_is_protected_only_with_the_alias(
        tmp_path, monkeypatch, real_policy, aliases, expected):
    from shantytown import ask_visibility, inbox, stale_blocker, stranded_work
    _aliased(tmp_path, monkeypatch, f'[operator]\nname = "stiwi"\nhandle_aliases = {aliases}\n')
    row = {"id": "a-1", "title": "pick one", "assignee": "w1", "status": "open",
           "labels": ["needs-steve"], "priority": 2}
    assert ask_visibility.is_ask(row) is expected
    assert (not stranded_work.eligible(row)) is expected
    assert inbox.is_decision(["decision-steve"]) is expected
    assert inbox.is_decision(["needs-steve-decision"]) is expected
    assert stale_blocker._held("needs-steve-decision") is expected
    assert ask_visibility.is_ask({"labels": ["needs-stiwi"]})


def test_alias_note_field_and_ruling_line_read_as_the_operator(tmp_path, monkeypatch, real_policy):
    from shantytown import gate_backstop, ruling_memory
    _aliased(tmp_path, monkeypatch)
    notes = "steve_quote: do it\nsteve_source: chat\nsteve_ask_at: 2026-12-01T00:00:00Z"
    assert gate_backstop.operator_ask(notes) is not None
    assert gate_backstop.operator_ask(notes.replace("steve_", "other_")) is None
    assert ruling_memory.marker().fullmatch("[from steve] Steve ruling: ship it today")
    assert ruling_memory.marker().fullmatch("[from stiwi] Stiwi ruling: ship it today")


def test_writes_still_use_name_only(tmp_path, monkeypatch, real_policy):
    from shantytown import gate_backstop, ruling_memory
    root = _aliased(tmp_path, monkeypatch)
    policy = real_policy.current(root)
    assert policy.handles == ("stiwi", "steve")
    assert (policy.needs_label, policy.decision_label, policy.blocked_label,
            policy.needs_decision_label, policy.directive_label, policy.ask_title_prefix,
            policy.person_id, policy.notes) == (
        "needs-stiwi", "decision-stiwi", "blocked:needs-stiwi", "needs-stiwi-decision",
        "stiwi-directive", "ask stiwi", "person-stiwi", "stiwi")
    assert gate_backstop._note("quote") == "stiwi_quote"
    assert "person-stiwi" in ruling_memory.command({"chose": "ship"}, root)


def test_directive_ranking_reads_alias_labels(tmp_path, monkeypatch, real_policy):
    from shantytown import directive_rank
    root = _aliased(tmp_path, monkeypatch)
    policy = real_policy.current(root)
    query = directive_rank.link_query("https://example.invalid/o/", "urn:board", policy=policy)
    assert "steve-directive" in query and "stiwi-directive" in query
    rows = [{"id": "a", "labels": ["steve-directive"]}, {"id": "b", "labels": ["other"]}]
    out = directive_rank.annotate(rows, None, root=root)
    assert out[0]["directive_links"] == ["label:steve-directive"]
    assert out[1]["directive_links"] is None


def test_doctor_does_not_report_an_alias_as_stale_naming():
    from shantytown import vocabulary_doctor
    stored = {"label": {"needs-steve"}, "title": {"steve"}, "notes": {"steve"}}
    without = config.OperatorPolicy(name="stiwi")
    assert vocabulary_doctor.stale_naming(stored, without) == [
        "label needs-steve", 'title "ASK steve"', "note field steve_quote"]
    aliased = config.OperatorPolicy(name="stiwi", handle_aliases=("steve",))
    assert vocabulary_doctor.stale_naming(stored, aliased) == []


@pytest.mark.parametrize("body", [
    '[operator]\nname = "stiwi"\nhandle_aliases = ["steve"]\nignore_handles = ["steve"]\n',
    '[operator]\nname = "stiwi"\nhandle_aliases = ["steve"]\n\n[agents.steve]\noperator_capture = true\n',
    '[operator]\nname = "stiwi"\nhandle_aliases = ["stiwi"]\n',
    '[operator]\nname = "stiwi"\nhandle_aliases = ["Steve"]\n',
    '[operator]\nname = "stiwi"\nhandle_aliases = "steve"\n',
])
def test_conflicting_alias_is_refused_and_fails_closed(tmp_path, real_policy, body):
    root = _deployment(tmp_path, body)
    with pytest.raises(config.ConfigError):
        config.load(root)
    with pytest.raises(real_policy.Unreadable, match="operator policy UNKNOWN"):
        real_policy.current(root)


def test_alias_naming_a_crew_card_is_refused(tmp_path, real_policy):
    root = _deployment(tmp_path, '[operator]\nname = "stiwi"\nhandle_aliases = ["steve"]\n')
    assert real_policy.current(root).handle_aliases == ("steve",)
    (root / "crew").mkdir()
    (root / "crew" / "steve.json").write_text('{"role": "worker"}')
    _op._CACHE.clear()
    with pytest.raises(real_policy.Unreadable, match="operator policy UNKNOWN.*crew member"):
        real_policy.current(root)


def test_protected_alias_key_is_named_and_refused(tmp_path):
    with pytest.raises(config.ConfigError, match="Intigraph/Quipu"):
        _load(tmp_path, '[operator]\nrepository_aliases = { "Intigraph/Quipu" = "other/repo" }')
    policy = config.OperatorPolicy(repository_aliases=(("intigraph/quipu", "other/repo"),))
    assert policy.canonical_repo("Intigraph/Quipu") == "Intigraph/Quipu"


def test_casefold_operator_labels_on_both_sides(monkeypatch):
    from shantytown import ask_visibility, operator_policy, stale_blocker
    policy = config.OperatorPolicy(name="straße")
    monkeypatch.setattr(operator_policy, "current", lambda: policy)
    assert "needs-strasse" in policy.ask_labels
    assert ask_visibility.is_ask({"labels": ["NEEDS-STRAẞE"]})
    assert stale_blocker._held("decision-STRASSE")
