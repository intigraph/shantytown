"""Exercise the native wire boundary without a service or signing credentials."""
import fcntl
import json
from types import SimpleNamespace

import pytest

from shantytown import lead_mini as lifecycle
from shantytown.protocols import Agent
from test_mini_dispatch import identity, native_descriptor


class Owner:
    def __init__(self):
        self.calls = []
        self.retired = {}
        self.accepted = {}
        self.tx = 4
        self.fault = None

    def __call__(self, args, **kwargs):
        assert args[:2] == ["quipu", "mini"]
        verb = args[2]
        name = args[args.index("--name") + 1]
        self.calls.append(verb)
        assert args[args.index("--mini") + 1] == name + ".db"
        assert args[args.index("--owner") + 1] == (name + "-remote" if verb == "promote" else name)
        lead = name.removeprefix("lead-")
        descriptor = native_descriptor(name)
        descriptor.update(owner=name, mini=identity(name), mini_head=dict(identity(name), tx=self.tx),
                          writable=[dict(iri="urn:archive:" + lead, pinned_tx=7)], references=[])
        result = dict(schema="quipu-mini-result/v1", verb=verb, outcome="OK",
                      fork_name=name, owner=name, descriptor=descriptor, mini_head=descriptor["mini_head"],
                      state=dict(registry="open", mini_fenced=False))
        if verb == "register":
            assert args[-2:] == ["--writable", "urn:archive:" + lead]
            result = descriptor
            if self.fault == "register":
                result["owner"] = "other"
        elif verb == "promote":
            receipt = dict(identity("home"), operation_id="op", signer=lead, accepted_tx=8,
                           fingerprint="example", post_state_hash="example", accepted_at="now",
                           public_key="example", key_id="example", verdict="accepted")
            result.update(owner=name + "-remote", outcome="ACCEPTED", receipt=receipt, merge_id="op",
                          mini_head=dict(name=name, log_epoch=name + "-epoch", tx=self.tx),
                          readback=dict(inserted=["new"], deleted=["old"]))
            self.accepted[name] = result
            if self.fault == "signer":
                receipt["signer"] = "other"
            if self.fault == "head":
                result["mini_head"]["tx"] += 1
            if self.fault == "conflict":
                result["outcome"] = "CONFLICT"
            if self.fault == "missing":
                result.pop("receipt")
        elif verb == "retire":
            reason = args[args.index("--reason") + 1]
            promotion = None
            if name in self.accepted:
                assert reason == "promoted"
                accepted = self.accepted[name]
                path = self.root / lead / (name + ".db.receipt.json")
                assert path.stat().st_mode & 0o777 == 0o600
                assert json.loads(path.read_text()) == accepted
                promotion = dict(outcome="accepted", receipt=accepted["receipt"], **accepted["readback"])
            else:
                assert reason == "abandoned"
            self.retired[name] = (reason, promotion)
            if self.fault == "lost":
                raise TimeoutError
        else:
            assert verb == "status"
        if name in self.retired:
            reason, promotion = self.retired[name]
            result.update(promotion=promotion, state=dict(registry="retired", mini_fenced=self.fault != "fence"),
                          retirement=dict(name=name, store_id=name, last_merge=reason,
                                          fenced_head=self.tx))
            if self.fault == "status_tx":
                result["mini_head"] = dict(result["mini_head"], tx=float(self.tx))
            if self.fault == "fenced_tx":
                result["retirement"]["fenced_head"] = float(self.tx)
        return SimpleNamespace(stdout=json.dumps(result), returncode=0)


def configure(root, monkeypatch):
    main = "https://main.example"
    relay = dict(identity("relay"), members=["urn:shared"], path=str(root / "relay.db"),
                 upstream_store_id="home", upstream_log_epoch="home-epoch", policy="policy")
    leads, owners = {}, {}
    for port, name in enumerate(("one", "two"), 8001):
        graph = "urn:archive:" + name
        leads[name] = dict(port=port, principal=name, graph=graph, actions={"urn:Draft": "local"})
        owner = dict(graph=graph, mini_directory=str(root / name))
        owners["lead-" + name] = dict(owner, promotion=dict(owner="lead-" + name + "-remote", signer=name))
        (root / name).mkdir()
        (root / name / ("lead-" + name + ".db.promotion.json")).write_text("signed proposal")
        owners["lead-" + name + "-remote"] = dict(owner, home=main, public_key="example")
    path = root / "owners.json"
    path.write_text(json.dumps(dict(version=1, owners=owners)))
    monkeypatch.setenv("QUIPU_MINI_OWNERS", str(path))
    (root / "provision").mkdir(exist_ok=True)
    (root / "provision/lead-minis.json").write_text(json.dumps(
        dict(server="homelab", main=main, leads=leads, relay=relay)))


@pytest.fixture
def rig(tmp_path, monkeypatch):
    configure(tmp_path, monkeypatch)
    owner = Owner()
    owner.root = tmp_path
    return tmp_path, Agent("one", role="lead"), owner


def test_isolated_provision_and_rollback(rig, monkeypatch):
    root, card, owner = rig
    with pytest.raises(ValueError):
        lifecycle.manage(root, Agent("one"), "provision", run=owner)
    for lead in (card, card, Agent("two", role="lead")):
        lifecycle.manage(root, lead, "provision", run=owner)
        manifest = json.loads((root / "lead-minis" / lead.name / "endpoint.json").read_text())
        assert manifest["grants"] == [
            dict(principal=lead.name, graph="urn:shared", mode="read"),
            dict(principal=lead.name, graph="urn:archive:" + lead.name, mode="write")]
        assert manifest["sets"][1]["path"].endswith("lead-" + lead.name + ".db")
    assert owner.calls.count("register") == 2
    monkeypatch.delenv("QUIPU_MINI_OWNERS")
    lifecycle.manage(root, card, "main", run=owner)
    assert card.lead_mini(root)["primary"] == "https://main.example"
    assert Agent("two", role="lead").lead_mini(root)["primary"].endswith(":8002")


@pytest.mark.parametrize("decision", ["promote", "discard"])
def test_teardown_requires_exact_fence_and_retains_evidence(rig, decision):
    root, card, owner = rig
    manage = lambda action, tx=None: lifecycle.manage(root, card, action, tx, run=owner)
    manage("provision")
    with pytest.raises(ValueError):
        manage(decision, 4)
    directory = root / "lead-minis/one"
    with (directory / "writer.lock").open() as writer:
        fcntl.flock(writer, fcntl.LOCK_SH)
        with pytest.raises(ValueError):
            manage("fence")
    assert manage("fence") == manage("fence")
    assert all(g["mode"] == "read" for g in json.loads((directory / "endpoint.json").read_text())["grants"])
    with pytest.raises(ValueError):
        manage(decision, 5)
    owner.tx = 5
    with pytest.raises(ValueError):
        manage(decision, 4)
    owner.tx = 4
    assert manage(decision, 4) == manage(decision, 4)
    assert owner.calls.count("retire") == 1
    assert owner.calls.count("promote") == int(decision == "promote")
    evidence = json.loads((directory / "minis/lead-one/journal.json").read_text())
    assert evidence["receipt"] and evidence["retirement"] and evidence["phase"] == "retired"
    with pytest.raises(ValueError):
        manage("provision")


@pytest.mark.parametrize("fault", ["signer", "head", "conflict", "missing", "fence", "lost"])
def test_unverified_teardown_never_resends(rig, fault):
    root, card, owner = rig
    for action in ("provision", "fence"):
        lifecycle.manage(root, card, action, run=owner)
    owner.fault = fault
    with pytest.raises((ValueError, TimeoutError)):
        lifecycle.manage(root, card, "promote", 4, run=owner)
    if fault == "lost":
        assert lifecycle.manage(root, card, "promote", 4, run=owner)["phase"] == "retired"
    else:
        with pytest.raises(ValueError):
            lifecycle.manage(root, card, "promote", 4, run=owner)
    assert owner.calls.count("promote") == 1
    assert owner.calls.count("retire") == int(fault in ("fence", "lost"))


def test_uncertain_registration_is_retained(rig):
    root, card, owner = rig
    owner.fault = "register"
    for _ in range(2):
        with pytest.raises(ValueError):
            lifecycle.manage(root, card, "provision", run=owner)
    assert card.lead_mini(root) is None
    assert owner.calls == ["register"]


@pytest.mark.parametrize("field", ["principal", "graph", "port"])
def test_removed_configuration_cannot_transfer_a_live_binding(rig, field):
    root, card, owner = rig
    lifecycle.manage(root, card, "provision", run=owner)
    path = root / "provision/lead-minis.json"
    config = json.loads(path.read_text())
    config["leads"]["two"][field] = config["leads"].pop("one")[field]
    path.write_text(json.dumps(config))
    with pytest.raises(ValueError):
        lifecycle.manage(root, Agent("two", role="lead"), "provision", run=owner)
    assert owner.calls.count("register") == 1


@pytest.mark.parametrize("decision", ["promote", "discard"])
def test_restart_rechecks_decision_before_retiring(rig, decision):
    root, card, owner = rig
    for action in ("provision", "fence"):
        lifecycle.manage(root, card, action, run=owner)
    path = root / "lead-minis/one/minis/lead-one/journal.json"
    journal = json.loads(path.read_text())
    journal.update(phase="decided", decision=decision, receipt={"decision": decision})
    path.write_text(json.dumps(journal))
    with pytest.raises(ValueError):
        lifecycle.manage(root, card, decision, 4, run=owner)
    assert "retire" not in owner.calls


@pytest.mark.parametrize("field", ["owner", "signer"])
def test_local_promotion_binding_required(rig, field):
    root, card, owner = rig
    path = root / "owners.json"
    config = json.loads(path.read_text())
    config["owners"]["lead-one"]["promotion"][field] = "other"
    path.write_text(json.dumps(config))
    with pytest.raises(ValueError):
        lifecycle.manage(root, card, "provision", run=owner)
    assert not owner.calls


@pytest.mark.parametrize("fault", [
    "receipt", "inserted", "deleted", "reason", "head", "file", "mode",
    "outcome", "proposal", "file_tx", "receipt_tx", "status_tx", "fenced_tx",
])
def test_restart_rechecks_promoted_status_and_evidence(rig, fault):
    root, card, owner = rig
    for action in ("provision", "fence", "promote"):
        lifecycle.manage(root, card, action, 4, run=owner)
    path = root / "one/lead-one.db.receipt.json"
    assert (root / "one/lead-one.db.promotion.json").read_text() == "signed proposal"
    restarted = Owner()
    restarted.retired = owner.retired
    assert lifecycle.manage(root, card, "promote", 4, run=restarted)["phase"] == "retired"
    assert restarted.calls == ["status"]
    reason, promotion = restarted.retired["lead-one"]
    assert reason == "promoted"
    if fault == "reason":
        restarted.retired["lead-one"] = ("abandoned", promotion)
    elif fault == "head":
        restarted.tx += 1
    elif fault == "proposal":
        (root / "one/lead-one.db.promotion.json").write_text("different proposal")
    elif fault == "outcome":
        promotion["outcome"] = "conflict"
    elif fault == "file_tx":
        saved = json.loads(path.read_text())
        saved["receipt"]["accepted_tx"] = 8.0
        path.write_text(json.dumps(saved))
    elif fault == "receipt_tx":
        promotion["receipt"]["accepted_tx"] = 8.0
    elif fault in ("status_tx", "fenced_tx"):
        restarted.fault = fault
    elif fault == "file":
        path.write_text("{}")
    elif fault == "mode":
        path.chmod(0o644)
    elif fault == "receipt":
        promotion["receipt"]["operation_id"] = "other"
    else:
        promotion[fault] = []
    with pytest.raises(ValueError):
        lifecycle.manage(root, card, "promote", 4, run=restarted)
    assert set(restarted.calls) == {"status"}
