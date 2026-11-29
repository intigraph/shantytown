"""Operator pins authorize registration, never trust-root endorsement."""
import pytest

from shantytown import cli, gate_verdict as gv
from test_gate_verdict import FakeQuipu as VerdictQuipu, PINNED, SIGNER
from test_ephemeral import _st, store  # noqa: F401


class FakeQuipu(VerdictQuipu):
    def knot(self, turtle, graph):
        # Quipu ROOT is the query default graph; named verdict graphs stay separate.
        if graph is None:
            self.knots.append((turtle, graph))
            self.ds.default_graph.parse(data=turtle, format="turtle")
        else:
            super().knot(turtle, graph)


def test_missing_registration_is_created_verified_and_idempotent():
    q = FakeQuipu()
    assert "created and verified" in gv.reconcile_signers(quipu=q, signers=PINNED)[0]
    assert len(q.knots) == 1 and q.knots[0][1] is None
    turtle = q.knots[0][0]
    assert "trustTier" not in turtle and "RegistryAmendment" not in turtle
    assert "github-pr-gate-approval" in turtle
    assert "registration verified" in gv.reconcile_signers(quipu=q, signers=PINNED)[0]
    assert len(q.knots) == 1


def test_existing_conflicting_key_is_not_rotated():
    q = FakeQuipu()
    gv.reconcile_signers(quipu=q, signers=PINNED)
    with pytest.raises(gv.VerdictError, match="conflicts"):
        gv.reconcile_signers(quipu=q, signers={SIGNER: "f" * 64})
    assert len(q.knots) == 1


def test_read_failure_never_writes():
    q = FakeQuipu()
    q.query = lambda _: (_ for _ in ()).throw(gv.VerdictError("unavailable"))
    with pytest.raises(gv.VerdictError, match="unavailable"):
        gv.reconcile_signers(quipu=q, signers=PINNED)
    assert not q.knots


def test_write_without_readback_is_not_success():
    q = FakeQuipu()
    q.query = lambda _: []
    with pytest.raises(gv.VerdictError, match="read-back unproved"):
        gv.reconcile_signers(quipu=q, signers=PINNED)
    assert len(q.knots) == 1


def test_governed_write_refusal_is_preserved():
    q = FakeQuipu()
    q.knot = lambda *a: (_ for _ in ()).throw(gv.VerdictError("SHACL refusal"))
    with pytest.raises(gv.VerdictError, match="SHACL refusal"):
        gv.reconcile_signers(quipu=q, signers=PINNED)


def test_dry_run_only_reads():
    q = FakeQuipu()
    assert "would register" in gv.reconcile_signers(quipu=q, signers=PINNED, dry_run=True)[0]
    assert not q.knots


@pytest.mark.parametrize("pin", ["not-a-key", {"public_key": "a" * 64}])
def test_invalid_pin_cannot_register(pin):
    q = FakeQuipu()
    with pytest.raises(gv.VerdictError, match="invalid pinned"):
        gv.reconcile_signers(quipu=q, signers={SIGNER: pin})
    assert not q.knots


def test_pool_status_reconciles_pins(store, monkeypatch, capsys):
    root, _, _ = store
    q = FakeQuipu()
    monkeypatch.setattr(gv, "trusted_signers", lambda: PINNED)
    monkeypatch.setattr(cli, "_spawn_quipu", lambda _: q)
    assert _st(root, "--pool", "status") == cli.OK
    assert "created and verified" in capsys.readouterr().out
    assert len(q.knots) == 1


def test_pool_status_returns_unknown_on_failed_registration(store, monkeypatch, capsys):
    root, _, _ = store
    monkeypatch.setattr(gv, "trusted_signers", lambda: PINNED)
    monkeypatch.setattr(cli, "_spawn_quipu", lambda _: FakeQuipu())
    monkeypatch.setattr(gv, "reconcile_signers", lambda **kw: (_ for _ in ()).throw(gv.VerdictError("denied")))
    assert _st(root, "--pool", "status") == cli.CANNOT_TELL
    assert "registration UNKNOWN: denied" in capsys.readouterr().err


def test_no_pins_never_contacts_quipu(store, monkeypatch):
    root, _, _ = store
    monkeypatch.setattr(gv, "trusted_signers", lambda: {})
    monkeypatch.setattr(cli, "_spawn_quipu", lambda _: pytest.fail("no pins, no network"))
    assert _st(root, "--pool", "status") == cli.OK


def test_named_graph_registration_does_not_substitute_for_root():
    q = FakeQuipu()
    gv.reconcile_signers(quipu=q, signers=PINNED)
    turtle = q.knots[0][0]
    q = FakeQuipu()
    q.knot(turtle, "urn:untrusted-graph")
    assert "created and verified" in gv.reconcile_signers(quipu=q, signers=PINNED)[0]
    assert q.knots[-1][1] is None


def test_incomplete_registration_read_is_unknown_and_cannot_write():
    q = FakeQuipu()
    q.query = lambda _: [{"key": PINNED[SIGNER]}] * 4097
    with pytest.raises(gv.VerdictError, match="inventory incomplete"):
        gv.reconcile_signers(quipu=q, signers=PINNED)
    assert not q.knots


def test_committed_write_with_lost_reply_is_read_before_next_write():
    q = FakeQuipu()
    real_knot = q.knot
    def lost_reply(turtle, graph):
        real_knot(turtle, graph)
        raise gv.VerdictError("reply lost")
    q.knot = lost_reply
    with pytest.raises(gv.VerdictError, match="reply lost"):
        gv.reconcile_signers(quipu=q, signers=PINNED)
    assert "registration verified" in gv.reconcile_signers(quipu=q, signers=PINNED)[0]
    assert len(q.knots) == 1


def test_scoped_job_pin_registers_only_its_public_key():
    q = FakeQuipu()
    name = "st-job-verifier.eph-review-abcdef"
    pin = dict(public_key=PINNED[SIGNER], principal="eph-review-abcdef", repo="o/n",
               pr=1, pr_node="PR_1", head="a" * 40, author_agent="author")
    assert "created and verified" in gv.reconcile_signers(quipu=q, signers={name: pin})[0]
    assert "^^xsd:dateTime" in q.knots[0][0]
    assert pin['public_key'] in q.knots[0][0]
