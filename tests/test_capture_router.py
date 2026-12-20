import ast
import json
from datetime import datetime, timezone
from pathlib import Path
from unittest.mock import Mock

import pytest

from shantytown import capture_router, config, operator_capture as oc

POLICY = """
[capture]
default_level = "shared"
order = ["shared", "quiet"]
[capture.levels.shared]
destination = "quipu"
[capture.levels.quiet]
destination = "spool"
"""
AT = datetime(2026, 1, 1, tzinfo=timezone.utc)


def configure(root, text=POLICY):
    (root / "shantytown.toml").write_text(text)


def item(root, label):
    (root / "items").mkdir(exist_ok=True)
    (root / "items" / "sample.json").write_text(json.dumps({
        "assignee": "demo", "status": "in_progress", "labels": ["capture:" + label]}))


@pytest.fixture
def registry(monkeypatch):
    reg = Mock(onto="urn:test:", _last_query_truncated=False)
    reg._query.return_value = []
    monkeypatch.setattr("shantytown.quipu.QuipuRegistry", Mock(return_value=reg))
    monkeypatch.setattr(oc, "_shape", lambda _: {"classes": ["urn:test:OperatorMessage"]})
    return reg


def prompt(root):
    return oc.hook(root, '{"prompt":"sample","session_id":"s"}',
                   env={"SHANTY_AGENT": "demo"}, now=AT, spawn=lambda *args: oc.flush(*args))


@pytest.mark.parametrize("text", ["", POLICY])
def test_default_payload(tmp_path, registry, text):
    configure(tmp_path, text)
    record = prompt(tmp_path)
    fixture = Path(__file__).with_name("fixtures") / "operator_prompt.ttl"
    registry._knot.assert_called_once_with(fixture.read_bytes().decode().format(key=record.key))
    assert "held" not in json.loads(oc._path(tmp_path, record.key).read_text())


@pytest.mark.parametrize("text", [
    '[capture]',
    POLICY.replace('"shared", "quiet"', '"shared"'),
    POLICY.replace('"shared", "quiet"', '"quiet", "shared"'),
    POLICY.replace('default_level = "shared"', 'default_level = "other"'),
    POLICY + '[agents.demo]\ncapture_level = "typo"',
    POLICY.replace('"spool"', '"mini"'),
    POLICY.replace('"spool"', '"quipu"'),
])
def test_invalid_policy(tmp_path, text):
    configure(tmp_path, text)
    with pytest.raises(config.ConfigError, match="capture"):
        config.load(tmp_path)


@pytest.mark.parametrize("default,agent,label", [
    ("quiet", "shared", "shared"),
    ("shared", "quiet", "shared"),
    ("shared", "shared", "quiet"),
    ("shared", "shared", "unknown"),
])
def test_deny_wins_and_survives_flush(tmp_path, registry, default, agent, label):
    configure(tmp_path, POLICY.replace('default_level = "shared"', f'default_level = "{default}"')
              + f'[agents.demo]\ncapture_level = "{agent}"')
    item(tmp_path, label)
    record = prompt(tmp_path)
    assert record.held and record.item_id == "sample"
    configure(tmp_path, "")
    oc.mark(tmp_path, record.key)
    oc.track(tmp_path, record.key, "sample")
    assert oc.flush(tmp_path)[0] == 0
    assert oc._path(tmp_path, record.key).stat().st_mode & 0o777 == 0o600
    assert any("ATTENTION" in line and record.key in line for line in oc.notices(tmp_path))
    registry._query.assert_not_called()
    registry._knot.assert_not_called()


def test_flush_rechecks_bound_item_and_track_target(tmp_path, registry):
    configure(tmp_path)
    item(tmp_path, "shared")
    record = oc.capture(tmp_path, "one", recipient="demo", channel="inbox",
                        session="", deliver=False)
    other = oc.capture(tmp_path, "two", recipient="", channel="inbox",
                       session="", deliver=False)
    assert not record.held and not other.held
    item(tmp_path, "quiet")
    assert oc.flush(tmp_path, record.key)[0] == 0
    assert oc.track(tmp_path, other.key, "sample").held
    with pytest.raises(oc.CaptureRefused, match="held locally"):
        oc.track(tmp_path, "existing", "sample", registry=registry)
    assert len([r for r in oc.records(tmp_path) if r.held]) == 3
    registry._query.assert_not_called()
    registry._knot.assert_not_called()


def test_router_has_only_protocol_literals():
    tree = ast.parse(Path(capture_router.__file__).read_text())
    for node in ast.walk(tree):
        if isinstance(node, ast.Constant) and isinstance(node.value, str) and node.lineno != 1:
            assert node.value in {"capture:", "spool", "quipu"}


def test_capture_environment_uses_current_item(tmp_path):
    from shantytown import task_attribution
    card = Mock(role="worker")
    card.name = "demo"
    assert "SHANTY_CAPTURE_LEVEL" not in task_attribution.environment(card, tmp_path)
    configure(tmp_path)
    item(tmp_path, "quiet")
    env = task_attribution.environment(card, tmp_path)
    assert env["SHANTY_CAPTURE_LEVEL"] == "quiet"
    assert env["SHANTY_CAPTURE_DESTINATION"] == "spool"
    item(tmp_path, "shared")
    assert task_attribution.environment(card, tmp_path)["SHANTY_CAPTURE_DESTINATION"] == "quipu"


def test_invalid_remote_view(tmp_path):
    configure(tmp_path, POLICY + 'remote_view = "full"')
    with pytest.raises(config.ConfigError, match="remote_view"):
        config.load(tmp_path)


@pytest.mark.parametrize("view", ["pointer", "none"])
def test_runtime_snapshot_stays_local(tmp_path, monkeypatch, view):
    from shantytown import br, cli, checkpoint_capture
    configure(tmp_path, POLICY + f'remote_view = "{view}"')
    detail = Mock(id="task", title="private title", labels=["capture:quiet"],
                  notes="https://example.org/ontology/Private")
    tracker = Mock()
    tracker.get.return_value = detail
    monkeypatch.setattr(cli, "_tracker", lambda _: tracker)
    monkeypatch.setattr(cli, "_tracker_plate", lambda *_: detail)
    posted = []
    monkeypatch.setattr(br, "comments", lambda *_: posted)
    monkeypatch.setattr(br, "append_comment", lambda t, i, body: posted.append(dict(text=body)))
    card = Mock()
    card.name = "demo"
    snapshot = cli._runtime_checkpoint(Mock(root=tmp_path), card, None, headline="update")
    assert posted == ([dict(text=snapshot["text"])] if view == "pointer" else [])
    assert not snapshot["nodes"] and "private title" not in snapshot["text"]
    path, = (tmp_path / "checkpoints").glob("*/*.json")
    assert detail.notes in json.loads(path.read_text())["body"]
    path.write_text("{}")
    assert not list(checkpoint_capture.receipts(tmp_path, "demo", "task", runtime=True))
