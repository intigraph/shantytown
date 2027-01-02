"""Register real harness artifacts from a rig card, without a launch or install plan."""
import json
import tomllib

import pytest

from shantytown import cli, provision, tooling
from shantytown.answer import Answer
from shantytown.files import FilesRegistry
from shantytown.protocols import Agent


@pytest.fixture
def rig(tmp_path, monkeypatch):
    root = tmp_path / "store"
    root.mkdir()
    (root / "crew").mkdir()
    (root / "shantytown.toml").write_text(
        '[host]\nname = "local"\n[env]\nSHANTY_TOOLING_MANIFEST = "urn:test:tools"\nSHANTY_ONTO_NS = "https://example.test/ontology/"\n')
    kit = root / "provision"
    kit.mkdir()
    (kit / provision.CONSENT_TEMPLATE).write_text('{}')
    ws = tmp_path / "workspace"
    ws.mkdir()
    data = {"version": 1, "mcpServers": {
        "yupana": {"command": "yupana", "args": ["serve"]},
        "bobbin": {"command": "bobbin", "args": ["serve"]},
        "example_forge": {"type": "http", "url": "https://forge.example/mcp"},
        "homelab": {"type": "http", "url": "https://homelab.example/mcp",
                    "headers": {"Authorization": "Bearer ${TEST_MCP_TOKEN}"}},
    }, "skills": {}, "instructions": "Use the canonical tools."}
    monkeypatch.setenv("TEST_MCP_TOKEN", "private-fixture-value")
    monkeypatch.setattr(tooling.QuipuRegistry, "_query_answer",
                        lambda self, query: Answer.complete_read(
                            [{"value": json.dumps(data)}], how="fixture"))
    monkeypatch.setattr(cli, "_panes", lambda *a, **kw: pytest.fail("must not touch panes"))
    return root, ws, data


def run(root, *args):
    return cli.main(["--root", str(root), "ops", "provision", "--json", *args])


@pytest.mark.parametrize("harness", ["claude", "codex"])
def test_rig_card_registers_all_manifest_servers_and_preserves_settings(rig, capsys, harness):
    root, ws, data = rig
    FilesRegistry(root / "crew").set(Agent(name="ada", workspace=str(ws), harness=harness))
    config = root / "settings/codex/agent-ada/config.toml"
    config.parent.mkdir(parents=True)
    config.write_text('model = "chosen-model"\n')
    (ws / "AGENTS.md").write_text("Personal guidance.\n")
    assert run(root) == 0
    receipt = json.loads(capsys.readouterr().out)
    assert receipt["owner"] == "shantytown"
    assert receipt["agents"][0]["servers"] == sorted(data["mcpServers"])
    assert "private-fixture-value" not in json.dumps(receipt)
    assert provision.servers_in(ws / ".mcp.json") == sorted(data["mcpServers"])
    if harness == "codex":
        projected = tomllib.loads(config.read_text())
        assert sorted(projected["mcp_servers"]) == sorted(data["mcpServers"])
        assert projected["model"] == "chosen-model"
    assert (ws / "AGENTS.md").read_text().startswith("Personal guidance.")
    before = (ws / ".mcp.json").read_bytes()
    assert run(root, "ada") == 0
    assert (ws / ".mcp.json").read_bytes() == before


def test_empty_crew_gives_actionable_remedy(rig, capsys):
    root, ws, _ = rig
    assert run(root) != 0
    assert "no crew on this rig yet" in capsys.readouterr().err
    assert not (ws / ".mcp.json").exists()


@pytest.mark.parametrize("harness", ["claude", "codex"])
def test_instruction_report_previews_tooling_without_graph_config(
        rig, monkeypatch, capsys, harness):
    import hashlib
    root, ws, data = rig
    FilesRegistry(root / "crew").set(
        Agent(name="ada", workspace=str(ws), harness=harness))
    before = b"Keep local guidance.\n"
    (ws / "CLAUDE.md").write_bytes(before)
    (ws / "AGENTS.md").symlink_to("CLAUDE.md")
    monkeypatch.setattr(provision, "provision", lambda *a, **kw: pytest.fail("report must not provision"))
    expected = tooling.instruction_text(before.decode(), data["instructions"]).encode()
    for equal in (False, True):
        assert run(root, "--instruction-report", "ada") == 0
        receipt = json.loads(capsys.readouterr().out)
        agent = receipt["agents"][0]
        assert agent["tooling"] == "configured"
        assert set(agent["comparisons"]) == {"CLAUDE.md", "AGENTS.md"}
        for comparison in agent["comparisons"].values():
            assert comparison["equal"] is equal
            assert comparison["after_sha256"] == hashlib.sha256(expected).hexdigest()
        assert (ws / "CLAUDE.md").read_bytes() == (expected if equal else before)
        assert (ws / "AGENTS.md").is_symlink()
        assert not (ws / ".mcp.json").exists()
        assert "private-fixture-value" not in json.dumps(receipt)
        (ws / "CLAUDE.md").write_bytes(expected)


def test_instruction_report_refuses_unknown_tooling(rig, monkeypatch, capsys):
    root, ws, _ = rig
    FilesRegistry(root / "crew").set(Agent(name="ada", workspace=str(ws)))
    def unavailable(*args, **kwargs):
        raise tooling.ToolingError("tooling unavailable")
    monkeypatch.setattr(tooling, "load", unavailable)
    assert run(root, "--instruction-report") != 0
    output = capsys.readouterr()
    receipt = json.loads(output.out)
    assert "agents" not in receipt and "tooling unavailable" in receipt["refused"]["reason"]
    assert "tooling unavailable" in output.err
    assert not list(ws.iterdir())


@pytest.mark.parametrize("failure", ["no-manifest", "empty-manifest", "graph", "secret"])
def test_authority_failure_never_falls_back_to_local_template(rig, monkeypatch, capsys, failure):
    root, ws, data = rig
    FilesRegistry(root / "crew").set(Agent(name="ada", workspace=str(ws)))
    (root / "provision" / provision.MCP_TEMPLATE).write_text(
        '{"mcpServers":{"stale":{"command":"stale"}}}')
    if failure == "no-manifest":
        (root / "shantytown.toml").write_text('')
    elif failure == "empty-manifest":
        data["mcpServers"] = {}
    elif failure == "graph":
        def unavailable(root):
            raise tooling.ToolingError("graph unavailable")
        monkeypatch.setattr(tooling, "load", unavailable)
    else:
        monkeypatch.delenv("TEST_MCP_TOKEN")
    assert run(root) != 0
    assert "registration refused" in capsys.readouterr().err
    assert not (ws / ".mcp.json").exists()


def test_remote_card_and_unknown_selection_cannot_be_provisioned(rig, capsys):
    root, ws, _ = rig
    registry = FilesRegistry(root / "crew")
    registry.set(Agent(name="remote", host="elsewhere", workspace=str(ws)))
    assert run(root, "remote") != 0
    assert not (ws / ".mcp.json").exists()
    registry.set(Agent(name="local", workspace=str(ws)))
    assert run(root, "absent") != 0
    assert "not in this rig" in capsys.readouterr().err
    assert not (ws / ".mcp.json").exists()


def test_missing_registry_has_setup_remedy(rig, capsys):
    root, _, _ = rig
    (root / "crew").rmdir()
    assert run(root) != 0
    assert "run st fleet init / st agent new first" in capsys.readouterr().err


def test_missing_workspace_refuses_before_any_write(rig, capsys):
    root, ws, _ = rig
    registry = FilesRegistry(root / "crew")
    registry.set(Agent(name="ada", workspace=str(ws)))
    registry.set(Agent(name="missing"))
    assert run(root) != 0
    assert "workspace missing for missing" in capsys.readouterr().err
    assert not (ws / ".mcp.json").exists()


@pytest.mark.parametrize("role", ["worker", "keeper", "lead", "administrator"])
@pytest.mark.parametrize("per_agent", [False, True])
def test_provision_repairs_selected_failure_hook_without_changing_other_settings(
        rig, role, per_agent):
    root, ws, _ = rig
    FilesRegistry(root / "crew").set(
        Agent(name="ada", role=role, workspace=str(ws), harness="claude"))
    selected = root / "settings" / (
        "agent-ada.settings.json" if per_agent else f"{role}.settings.json")
    selected.parent.mkdir(exist_ok=True)
    original = {"permissions": {"allow": ["Read"]}, "env": {"CUSTOM": "preserve"},
                "hooks": {"Stop": [{"hooks": [{"type": "command", "command": "operator-stop"}]}]}}
    if per_agent:
        original["hooks"]["StopFailure"] = [{"hooks": [
            {"type": "command", "command": "operator-failure"},
            {"type": "command", "command": "python -m shantytown.stop_failure --root old",
             "async": False}]}]
    selected.write_text(json.dumps(original))
    assert run(root, "ada") == 0
    actual = json.loads(selected.read_text())
    groups = actual["hooks"].pop("StopFailure")
    commands = [h for g in groups for h in g["hooks"]]
    generated = [h for h in commands if "-m shantytown.stop_failure" in h["command"]]
    assert len(generated) == 1
    assert generated[0]["async"] is True and generated[0]["timeout"] == 30
    assert str(root.resolve()) in generated[0]["command"]
    if per_agent:
        assert any(h["command"] == "operator-failure" for h in commands)
    original["hooks"].pop("StopFailure", None)
    assert actual == original
    stamp, before = selected.stat().st_mtime_ns, selected.read_bytes()
    assert run(root, "ada") == 0
    assert selected.read_bytes() == before and selected.stat().st_mtime_ns == stamp


def test_failure_hook_refresh_preserves_module_mentions_and_refuses_bad_settings(tmp_path):
    from shantytown.protocols import Agent
    path = tmp_path / "selected.json"
    operator = {"type": "command", "command": "echo -m shantytown.stop_failure"}
    original = {"hooks": {"StopFailure": [{"hooks": [operator]}]}}
    path.write_text(json.dumps(original))
    provision._refresh_failure_hook(Agent(name="ada", harness="claude"), tmp_path, path)
    actual = json.loads(path.read_text())
    assert actual["hooks"]["StopFailure"][0]["hooks"] == [operator]
    for invalid in ("{bad json", "[]", '{"hooks":[]}'):
        path.write_text(invalid)
        with pytest.raises(provision.ProvisionError, match="StopFailure"):
            provision._refresh_failure_hook(Agent(name="ada", harness="claude"), tmp_path, path)
        assert path.read_text() == invalid


def test_lead_read_route_survives_normal_provision_and_rolls_back(rig, monkeypatch, capsys):
    from test_lead_mini import Owner, configure
    from shantytown import lead_mini
    root, ws, _ = rig
    configure(root, monkeypatch)
    config_path = root / "settings/codex/agent-one/config.toml"
    config_path.parent.mkdir(parents=True)
    config_path.write_text('model = "chosen-model"\n')
    FilesRegistry(root / "crew").set(Agent("one", role="lead", workspace=str(ws), harness="codex"))
    manage = lead_mini.manage
    owner = Owner()
    monkeypatch.setattr(lead_mini, "manage", lambda *args: manage(*args, run=owner))
    assert run(root, "--lead-mini", "provision") != 0
    assert run(root, "one", "--lead-mini", "discard") != 0
    assert not owner.calls
    for args in (["--lead-mini", "provision"], [], ["--lead-mini", "main"]):
        assert run(root, "one", *args) == 0
        config = tomllib.loads(config_path.read_text())
        headers = config["mcp_servers"]["homelab"]["http_headers"]
        route = json.loads(headers["X-Quipu-Read-Route"])
        assert route["primary"] == ("https://main.example" if "main" in args else "http://127.0.0.1:8001")
        assert route["visible"] and route["always_main"] == ["semantic", "hybrid"]
        assert "unknown_staleness" in route["fallback"]
    assert "private-fixture-value" not in capsys.readouterr().out


@pytest.mark.parametrize("target", ["claude", "codex", "opencode", "agy"])
def test_conversion_projects_and_verifies_canonical_kit(rig, harness_home, monkeypatch, capsys, target):
    root, ws, data = rig
    data["skills"] = {"sample": "canonical/sample"}
    source = ws / "canonical/sample"
    source.mkdir(parents=True)
    (source / "SKILL.md").write_text("# Sample")
    reg = FilesRegistry(root / "crew")
    reg.set(Agent(name="sample", workspace=str(ws), chrome=True,
                  harness="codex" if target == "claude" else "claude"))
    monkeypatch.setattr(cli, "_harness_lane_held", lambda *args: False)
    assert cli.main(["--root", str(root), "agent", "harness", "sample", target]) == cli.OK
    capsys.readouterr()
    assert run(root, "sample") == cli.OK
    receipt = json.loads(capsys.readouterr().out)["agents"][0]
    assert receipt["servers"] == sorted(data["mcpServers"])
    assert ("Claude Chrome" in receipt.get("unavailable", [])) == (target != "claude")
    assert ("named accounts" in receipt.get("unavailable", [])) == (target in ("agy", "opencode"))
    card = reg.get("sample")
    report, broken = provision.uniformity_report([card], root)
    assert not broken, report
    assert ("Claude Chrome" in report) == (target != "claude")
    assert ("named accounts" in report) == (target in ("agy", "opencode"))
    assert data["instructions"] in (ws / "AGENTS.md").read_text()
    link = ws / (".claude" if target == "claude" else ".agents") / "skills/sample"
    assert link.resolve() == source
    link.unlink()
    report, broken = provision.uniformity_report([card], root)
    assert broken and "skills(sample)" in report


@pytest.mark.parametrize("named", [False, True])
@pytest.mark.parametrize("receiver", [False, True])
def test_manifest_follows_launch_home(rig, monkeypatch, named, receiver):
    root, ws, data = rig
    monkeypatch.setenv("XDG_STATE_HOME", str(root / "state"))
    registry = FilesRegistry(root / "crew")
    card = Agent(name="ada", role="worker", workspace=str(ws), harness="codex")
    registry.set(card)
    if receiver:
        registry.set(Agent(name="report", role="worker", reports_to="ada", host="remote"))
        worker = cli._emit_role_settings(root, {"worker"}, harness_name="codex")[0]
        worker_before = worker.read_bytes()
    role = "lead" if receiver else "worker"
    base = cli._emit_role_settings(root, {role}, harness_name="codex")[0]
    actual = base
    if named:
        with (root / "shantytown.toml").open("a") as stream:
            stream.write("""
[accounts.sample]
harness = "codex"
model = "model-codex"
credential_ref = "secret:TEST_ACCOUNT"
default = true
[accounts.sample.governor]
source = "stub"
stub_pct = 20
max_agents = 2
[[accounts.sample.governor.tier]]
at = 95
action = "drain"
""")
        actual = root / "settings/accounts/sample/ada/config.toml"
    clean = base.read_bytes()
    assert run(root, "ada") == cli.OK
    if receiver:
        assert worker.read_bytes() == worker_before
        cli._check_switch_hooks(cli.harness_mod.get("codex"), actual, "lead", root)
    assert provision.codex_servers_in(actual) == sorted(data["mcpServers"])
    if named:
        assert base.read_bytes() == clean
    cards = registry.all().exact()
    gaps = cli._tend_kit_gaps(root, cards)
    assert not gaps(card)
    report, broken = provision.uniformity_report(cards, root)
    assert not broken, report
    if named:
        base.write_bytes(actual.read_bytes())
    actual.write_bytes(clean)
    assert "codex-mcp(Quipu drift)" in gaps(card)
    report, broken = provision.uniformity_report(cards, root)
    assert broken and "codex-mcp(Quipu drift)" in report
    assert actual.read_bytes() == clean
