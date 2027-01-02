"""Signed review verdicts in Quipu stand in for GitHub approvals (aegis-c01c.7).

One shared GitHub account means a non-author GitHub APPROVE never exists, so
the guarded merge accepts a GateApproval record signed through quipu's verdict
path. Every rule gets a test that shows it saying NO: an unsigned, forged,
tampered, author-written or wrong-head verdict must never approve.

The fake Quipu below runs the real SPARQL (rdflib) and verifies exactly as
quipu's `tool_verdict_verify` does: the verdict message of signing.rs, a key
registered to the verifier FOR the predicate, and a signature that the store
actually recorded on the named verdict."""
from __future__ import annotations

import json
import os
import stat

import pytest

rdflib = pytest.importorskip("rdflib")

from shantytown import cli, config  # noqa: E402
from shantytown import ephemeral as eph  # noqa: E402
from shantytown import gate_verdict as gv  # noqa: E402
from shantytown import pr_preflight  # noqa: E402
from test_pr_preflight import candidate  # noqa: E402,F401
from sparql_once import ask  # noqa: E402

HEAD = "a" * 40
NODE = "PR_kwDOExample42"
GRAPH = "urn:aegis:graph:gate-approvals"
SEED = bytes(range(32))
OTHER_SEED = bytes(range(1, 33))
SIGNER = "st-review.testhost"
NOW = 1_800_000_000.0
REAL_TRUSTED_SIGNERS = gv.trusted_signers     # before the autouse pin below patches it


class FakeQuipu:
    def __init__(self):
        self.ds = rdflib.Dataset()
        self.registry = {}          # verifier -> (public key hex, predicate)
        self.knots = []

    def register(self, verifier, seed, predicate=gv.PREDICATE_ID):
        self.registry[verifier] = (gv.public_key(seed).hex(), predicate)

    def knot(self, turtle, graph):
        self.knots.append((turtle, graph))
        self.ds.graph(rdflib.URIRef(graph or "urn:x-root")).parse(data=turtle, format="turtle")

    def query(self, sparql):
        rows = []
        for r in ask(self.ds, sparql):
            rows.append({k: (None if v is None else str(v)) for k, v in r.asdict().items()})
        return rows

    def verify(self, p):
        # quipu witness_from: the verdict must carry exactly this signature.
        recorded = any(True for _ in self.ds.quads((rdflib.URIRef(p["verdict"]),
                                                    rdflib.URIRef(gv.ontology_base() + "signature"),
                                                    rdflib.Literal(p["signature"]), None)))
        if not recorded:
            raise gv.VerdictError("verdict has no recorded aegis:signature with that value")
        key = self.registry.get(p["verifier"])
        msg = gv.verdict_message(p["predicate_id"], p["target_ref"], p["outcome"],
                                 p["evidence_hash"], p.get("tier", "committed"), p["verifier"])
        try:
            sig = bytes.fromhex(p["signature"])
        except ValueError:
            sig = b""
        ok = bool(key) and key[1] == p["predicate_id"] and gv.verify(bytes.fromhex(key[0]), msg, sig)
        return {"signature_valid": ok, "trusted": ok, "as_of": {"basis": "recorded"}}


def _record(**kw):
    base = dict(repo="o/n", pr=5, pr_node=NODE, head=HEAD, outcome="approve",
                by="eph-review-aaaaaa", recorded_at="2026-10-28T08:00:00Z",
                evidence="https://github.com/o/n/pull/5#issuecomment-1", author_agent="lex")
    base.update(kw)
    return gv.GateApproval(**base)


@pytest.fixture
def q():
    quipu = FakeQuipu()
    quipu.register(SIGNER, SEED)
    return quipu


PINNED = {SIGNER: gv.public_key(SEED).hex()}


def _approval(q, head=HEAD, signers=PINNED, graph=GRAPH):
    return gv.approval(q, repo="o/n", pr=5, node_id=NODE, head=head, graph=graph,
                       signers=signers)


# --- the signature is quipu's ---------------------------------------------------

def test_ed25519_matches_rfc8032_vectors_so_quipus_ring_verifier_agrees():
    s1 = bytes.fromhex("9d61b19deffd5a60ba844af492ec2cc44449c5697b326919703bac031cae7f60")
    assert gv.public_key(s1).hex() == "d75a980182b10ab7d54bfed3c964073a0ee172f3daa62325af021a68f707511a"
    assert gv.sign(s1, b"").hex() == (
        "e5564300c360ac729086e2cc806e828a84877f1eb8e5d974d873e06522490155"
        "5fb8821590a33bacc61e39701cf9b46bd25bf5f0595bbe24655141438e7a100b")
    s2 = bytes.fromhex("4ccd089b28ff96da9db6c346ec114e0f5b8a319f35aba624da8cf6ed4fb8a6fb")
    sig2 = gv.sign(s2, b"\x72")
    assert sig2.hex() == ("92a009a9f0d4cab8720e820b5f642540a2b27b5416503f8fb3762223ebdb69da"
                          "085ac1e43e15996e458f3613d0f11d8c387b2eaeb4302aeeb00d291612bb0c00")
    assert gv.verify(gv.public_key(s2), b"\x72", sig2)
    assert not gv.verify(gv.public_key(s2), b"\x73", sig2)


def test_the_signed_message_is_quipus_verdict_message_byte_for_byte():
    # quipu src/signing.rs: format!("v1|{predicate_id}|{target_ref}|{outcome}|{evidence_hash}|{tier}|{verifier}")
    assert gv.verdict_message("p", "t", "satisfied", "sha256:x", "committed", "v") == \
        b"v1|p|t|satisfied|sha256:x|committed|v"
    r = _record()
    assert r.message(SIGNER) == (f"v1|{gv.PREDICATE_ID}|{r.iri}|satisfied|"
                                 f"{r.evidence_hash()}|committed|{SIGNER}").encode()


def test_signer_key_file_is_private_ring_pkcs8_and_round_trips(tmp_path):
    path = tmp_path / "k" / "verdict-signer.pk8"
    seed = gv.load_or_generate(path)
    raw = path.read_bytes()
    assert len(raw) == 85 and raw[53:] == gv.public_key(seed)       # ring's v2 layout
    assert stat.S_IMODE(path.stat().st_mode) == 0o600
    assert gv.load_or_generate(path) == seed
    os.chmod(path, 0o644)
    with pytest.raises(gv.VerdictError, match="readable by others"):
        gv.load_or_generate(path)


# --- what counts as an approval --------------------------------------------------

def test_a_signed_verdict_from_a_non_author_agent_approves_its_head(q):
    gv.write(_record(), quipu=q, graph=GRAPH, seed=SEED, verifier=SIGNER)
    turtle, graph = q.knots[0]
    assert graph == GRAPH and "st:GateApproval" in turtle and "st:Verdict" in turtle
    out = _approval(q)
    assert out["approved"] and out["author_agent"] == "lex"
    assert [a["by"] for a in out["approvals"]] == ["eph-review-aaaaaa"]


def test_a_forged_unsigned_verdict_is_ignored(q):
    """The forger writes a perfect GateApproval but has no key: no Verdict node."""
    q.knot(_record().turtle(), GRAPH)
    out = _approval(q)
    assert not out["approved"] and out["approvals"] == []
    assert "no trusted signature" in out["ignored"][0]["why"]


def test_a_verdict_signed_with_an_unregistered_key_is_ignored(q):
    gv.write(_record(), quipu=q, graph=GRAPH, seed=OTHER_SEED, verifier=SIGNER)
    assert not _approval(q)["approved"]
    q2 = FakeQuipu()
    q2.register("someone-else", SEED)                      # key registered, wrong verifier
    gv.write(_record(), quipu=q2, graph=GRAPH, seed=SEED, verifier=SIGNER)
    assert not _approval(q2)["approved"]
    q3 = FakeQuipu()
    q3.register(SIGNER, SEED, predicate="some-other-predicate")   # not authorized for it
    gv.write(_record(), quipu=q3, graph=GRAPH, seed=SEED, verifier=SIGNER)
    assert not _approval(q3)["approved"]


def test_a_garbage_signature_on_a_verdict_node_is_ignored(q):
    r = _record()
    q.knot(r.turtle(SIGNER, "00" * 64), GRAPH)
    assert not _approval(q)["approved"]


def test_editing_a_signed_record_breaks_it(q):
    """Approve-then-sneak-in: the evidence hash seals every field."""
    r = _record()
    gv.write(r, quipu=q, graph=GRAPH, seed=SEED, verifier=SIGNER)
    g = q.ds.graph(rdflib.URIRef(GRAPH))
    g.set((rdflib.URIRef(r.iri), rdflib.URIRef(gv.ontology_base() + "authorAgent"), rdflib.Literal("mallory")))
    assert not _approval(q)["approved"]
    q2 = FakeQuipu()
    q2.register(SIGNER, SEED)
    gv.write(r, quipu=q2, graph=GRAPH, seed=SEED, verifier=SIGNER)
    g2 = q2.ds.graph(rdflib.URIRef(GRAPH))
    g2.set((rdflib.URIRef(r.iri), rdflib.URIRef(gv.ontology_base() + "by"), rdflib.Literal("eph-review-bbbbbb")))
    assert not _approval(q2)["approved"]


def test_the_author_agent_can_never_approve_its_own_pr(q):
    with pytest.raises(gv.VerdictError, match="author agent cannot review"):
        _record(by="lex").check()
    # Declared authorship beats a verdict that claims a different author.
    gv.write_authorship(quipu=q, graph=GRAPH, node_id=NODE, agent="eph-review-aaaaaa")
    gv.write(_record(author_agent=None), quipu=q, graph=GRAPH, seed=SEED, verifier=SIGNER)
    out = _approval(q)
    assert not out["approved"] and out["ignored"][-1]["why"] == "by the PR's author agent"


def test_an_unknown_author_agent_approves_nothing(q):
    gv.write(_record(author_agent=None), quipu=q, graph=GRAPH, seed=SEED, verifier=SIGNER)
    out = _approval(q)
    assert not out["approved"] and out["author_agent_unknown"]


def test_a_verdict_on_another_head_counts_for_nothing(q):
    gv.write(_record(head="b" * 40), quipu=q, graph=GRAPH, seed=SEED, verifier=SIGNER)
    assert not _approval(q)["approved"]
    assert _approval(q, head="b" * 40)["approved"]


def test_a_later_changes_verdict_blocks_and_the_latest_word_per_reviewer_counts(q):
    gv.write(_record(), quipu=q, graph=GRAPH, seed=SEED, verifier=SIGNER)
    gv.write(_record(by="eph-review-bbbbbb", outcome="changes",
                     recorded_at="2026-10-28T08:05:00Z"), quipu=q, graph=GRAPH, seed=SEED,
             verifier=SIGNER)
    out = _approval(q)
    assert not out["approved"] and [b["by"] for b in out["blocking"]] == ["eph-review-bbbbbb"]
    gv.write(_record(by="eph-review-bbbbbb", recorded_at="2026-10-28T08:10:00Z"),
             quipu=q, graph=GRAPH, seed=SEED, verifier=SIGNER)
    assert _approval(q)["approved"]


def test_a_later_approve_by_another_reviewer_of_the_same_head_supersedes_its_veto(
        q, monkeypatch, tmp_path):
    """#1419: one review job requested changes, a later lead-authorized
    re-review by another job approved the same head, and the drain still
    held auto-merge on the first job's veto. Default: supersession on."""
    monkeypatch.chdir(tmp_path)
    monkeypatch.delenv(gv.SUPERSEDE_ENV, raising=False)
    gv.write(_record(by="eph-review-rcrcrc", outcome="changes"), quipu=q, graph=GRAPH,
             seed=SEED, verifier=SIGNER)
    first = _approval(q)
    assert not first["approved"] and [b["by"] for b in first["blocking"]] == ["eph-review-rcrcrc"]
    gv.write(_record(by="eph-review-apapap", recorded_at="2026-10-28T08:10:00Z"),
             quipu=q, graph=GRAPH, seed=SEED, verifier=SIGNER)
    out = _approval(q)
    assert out["approved"] and out["blocking"] == []
    assert [s["by"] for s in out["superseded"]] == ["eph-review-rcrcrc"]
    # Ruling B still sees the superseded veto and orders it before the approval.
    rows = gv.history(q, repo="o/n", pr=5, node_id=NODE, graph=GRAPH, signers=PINNED,
                      current=HEAD, current_state=out)
    assert {(r["by"], r["verdict"]) for r in rows} == {
        ("eph-review-rcrcrc", "changes"), ("eph-review-apapap", "approve")}
    assert eph.outstanding_change_request(HEAD, eph.review_verdicts([], [], dict(out, history=rows))) == ""


@pytest.mark.parametrize("value", ["off", "0", "false", "NO"])
def test_supersession_switched_off_lets_any_veto_block(q, monkeypatch, tmp_path, value):
    """The rollback switch: off restores "any reviewer's veto blocks"."""
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv(gv.SUPERSEDE_ENV, value)
    gv.write(_record(by="eph-review-rcrcrc", outcome="changes"), quipu=q, graph=GRAPH,
             seed=SEED, verifier=SIGNER)
    gv.write(_record(by="eph-review-apapap", recorded_at="2026-10-28T08:10:00Z"),
             quipu=q, graph=GRAPH, seed=SEED, verifier=SIGNER)
    out = _approval(q)
    assert not out["approved"] and [b["by"] for b in out["blocking"]] == ["eph-review-rcrcrc"]
    assert out["superseded"] == []


@pytest.mark.parametrize("value,on", [(None, True), ("on", True), ("true", True),
                                      ("off", False), ("no", False)])
def test_supersession_is_on_unless_explicitly_switched_off(monkeypatch, tmp_path, value, on):
    monkeypatch.chdir(tmp_path)
    if value is None:
        monkeypatch.delenv(gv.SUPERSEDE_ENV, raising=False)
    else:
        monkeypatch.setenv(gv.SUPERSEDE_ENV, value)
    assert gv.approval_supersedes() is on


def test_the_deployment_file_switches_supersession_off(monkeypatch, tmp_path):
    root = tmp_path / ".shanty"
    root.mkdir()
    (root / "shantytown.toml").write_text(f'[env]\n{gv.SUPERSEDE_ENV} = "off"\n')
    monkeypatch.delenv(gv.SUPERSEDE_ENV, raising=False)
    from shantytown.deployment import command_environment
    with command_environment(root):
        assert gv.approval_supersedes() is False
    assert gv.approval_supersedes() is True


def test_a_veto_recorded_after_or_with_the_newest_approval_still_blocks(q):
    gv.write(_record(by="eph-review-apapap"), quipu=q, graph=GRAPH, seed=SEED, verifier=SIGNER)
    gv.write(_record(by="eph-review-rcrcrc", outcome="changes"), quipu=q, graph=GRAPH,
             seed=SEED, verifier=SIGNER)
    out = _approval(q)
    assert not out["approved"] and [b["by"] for b in out["blocking"]] == ["eph-review-rcrcrc"]


def test_an_untrusted_later_approve_cannot_supersede_a_veto(q):
    gv.write(_record(by="eph-review-rcrcrc", outcome="changes"), quipu=q, graph=GRAPH,
             seed=SEED, verifier=SIGNER)
    rogue = b"\x07" * 32
    gv.write(_record(by="eph-review-apapap", recorded_at="2026-10-28T08:10:00Z"),
             quipu=q, graph=GRAPH, seed=rogue, verifier=SIGNER)
    out = _approval(q)
    assert not out["approved"] and [b["by"] for b in out["blocking"]] == ["eph-review-rcrcrc"]


# --- the guarded merge accepts it --------------------------------------------------

def _pr(**kw):
    pr = {"head": {"sha": HEAD}, "state": "open", "merged": False, "draft": False,
          "author_association": "MEMBER", "user": {"login": "legacy-owner"}, "node_id": NODE,
          "labels": []}
    pr.update(kw)
    return pr


GREEN = [{"name": "ci", "status": "completed", "conclusion": "success"}]
MERGE = {"name": "eph-merge-aaaaaa", "job": "merge", "state": eph.LIVE, "head": HEAD}
APPROVED = {"approved": True, "approvals": [{"by": "eph-review-aaaaaa"}], "blocking": []}


def test_merge_gate_takes_a_verified_verdict_instead_of_a_github_review():
    assert eph.merge_gate(MERGE, HEAD, _pr(), [], GREEN, APPROVED) == ""
    assert "no non-author APPROVE" in eph.merge_gate(MERGE, HEAD, _pr(), [], GREEN, None)
    assert "no non-author APPROVE" in eph.merge_gate(
        MERGE, HEAD, _pr(), [], GREEN, {"approved": False, "approvals": [], "blocking": []})
    assert "requests changes" in eph.merge_gate(
        MERGE, HEAD, _pr(), [], GREEN, dict(APPROVED, blocking=[{"by": "x"}]))
    # Same-login GitHub "approval" (the shared account) still never counts.
    self_review = [{"user": {"login": "legacy-owner"}, "state": "APPROVED", "commit_id": HEAD}]
    assert "no non-author APPROVE" in eph.merge_gate(MERGE, HEAD, _pr(), self_review, GREEN)


def test_merge_gate_merges_only_the_items_head():
    assert "exactly the item's head" in eph.merge_gate(
        dict(MERGE, head="c" * 40), HEAD, _pr(), [], GREEN, APPROVED)


@pytest.fixture
def root(tmp_path, monkeypatch):
    r = tmp_path / ".shanty"
    (r / "crew").mkdir(parents=True)
    (r / "shantytown.toml").write_text(
        f'[ephemeral]\nmax_agents = 5\nverdict_graph = "{GRAPH}"\n'
        f'verdict_signer = "{SIGNER}"\nverdict_key = "{tmp_path / "signer.pk8"}"\n'
        'lane_release = ["chaski-github-work", "--config", "/etc/chaski/r.yaml"]\n')
    key = tmp_path / "signer.pk8"
    fd = os.open(key, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    with os.fdopen(fd, "wb") as fh:
        fh.write(gv._PKCS8_V2 + SEED + gv._PKCS8_PUB + gv.public_key(SEED))
    monkeypatch.delenv("SHANTY_AGENT", raising=False)
    return r


def _rec(root, **kw):
    job = kw.pop("job", "merge")
    req = eph.Request(job=job, item="it-1", repo="o/n", pr=5,
                      head=kw.pop("head", HEAD if job == "merge" else None),
                      request_id=kw.pop("request_id", None))
    rec = eph.plan(req, root=root, policy=config.Ephemeral(max_agents=10), actor=None,
                   administrator="boss", host=None, now=NOW, role_of=lambda n: None)
    rec.update(kw)
    eph.write(root, rec)
    return rec


def _args(root, *argv):
    a = cli._parse_args(["--root", str(root), "agent", "spawn", *argv])
    a.root = root
    return a


class _R:
    returncode, stdout, stderr = 0, "", ""


def _merge_run(ran):
    """A forge whose PR is OPEN until `gh pr merge` runs, then MERGED: the
    guarded merge reads the state first (aegis-1jtb) and must not mistake a
    fixture for an already-landed PR."""
    import json as _json
    opened = {"state": "OPEN", "merged": False, "mergedAt": None, "mergeCommit": None,
              "isInMergeQueue": False, "mergeQueueEntry": None}
    merged = {"state": "MERGED", "merged": True, "mergeCommit": {"oid": "c" * 40}}

    class _Done(_R):
        def __init__(self, stdout=""):
            self.stdout = stdout

    def run(argv, **_k):
        ran.append(argv)
        if argv[:3] == ["gh", "api", "graphql"]:
            node = merged if any(a[:3] == ["gh", "pr", "merge"] for a in ran) else opened
            return _Done(_json.dumps({"data": {"repository": {"pullRequest": node}}}))
        return _Done()
    return run


@pytest.fixture(autouse=True)
def _pinned(monkeypatch):
    monkeypatch.setattr(gv, "trusted_signers", lambda *a, **k: dict(PINNED))


def test_guarded_merge_merges_on_a_signed_verdict_with_no_github_review(root, q):
    gv.write(_record(), quipu=q, graph=GRAPH, seed=SEED, verifier=SIGNER)
    rec = _rec(root, state=eph.LIVE)
    reads = {"repos/o/n/pulls/5": _pr(), "repos/o/n/issues/5/comments?per_page=100": [],
             "repos/o/n/issues/5/events?per_page=100&page=1": [], "repos/o/n/pulls/5/reviews?per_page=100": [],
             f"repos/o/n/commits/{HEAD}/check-runs?per_page=100": {"check_runs": GREEN}}
    ran = []
    a = _args(root, "--merge", "--head", HEAD)
    assert cli._spawn_merge(a, rec["name"], gh=reads.__getitem__, quipu=q,
                            run=_merge_run(ran)) == cli.OK
    merges = [argv for argv in ran if argv[:3] == ["gh", "pr", "merge"]]
    assert merges == [["gh", "pr", "merge", "5", "--repo", "o/n", "--squash",
                       "--match-head-commit", HEAD]]
    assert ran[0][:3] == ["gh", "api", "graphql"] and ran[-1][:3] == ["gh", "api", "graphql"]


def test_guarded_merge_refuses_a_forged_unsigned_verdict(root, q):
    q.knot(_record().turtle(), GRAPH)
    rec = _rec(root, state=eph.LIVE)
    reads = {"repos/o/n/pulls/5": _pr(), "repos/o/n/issues/5/comments?per_page=100": [],
             "repos/o/n/issues/5/events?per_page=100&page=1": [], "repos/o/n/pulls/5/reviews?per_page=100": [],
             f"repos/o/n/commits/{HEAD}/check-runs?per_page=100": {"check_runs": GREEN}}
    with pytest.raises(eph.Refused, match="no non-author APPROVE"):
        cli._spawn_merge(_args(root, "--merge", "--head", HEAD), rec["name"],
                         gh=reads.__getitem__, quipu=q, run=lambda *a, **k: 1 / 0)


# --- the review job writes the record ----------------------------------------------

def test_a_review_report_writes_a_signed_record_the_merge_gate_accepts(root, q):
    gv.write_authorship(quipu=q, graph=GRAPH, node_id=NODE, agent="lex")
    rec = _rec(root, job="review", state=eph.LIVE)
    note, problem = cli._spawn_write_verdict(
        _args(root, "--report"), rec, "approve", HEAD, "https://github.com/o/n/pull/5#c1",
        gh=lambda path: _pr(), quipu=q, now=NOW)
    assert problem == "" and "signed verdict record" in note
    out = _approval(q)
    assert out["approved"] and out["approvals"][0]["by"] == rec["name"]
    assert out["author_agent"] == "lex"


FORGEJO_NODE = gv.forgejo_pr_node("o/n", 5)


def _forgejo_pr(**kw):
    pr = _pr(**kw)
    del pr["node_id"]       # Forgejo's PR read carries no GraphQL node_id
    return pr


def test_a_forgejo_review_writes_a_signed_record_under_the_authorship_key(root, q):
    """A Forgejo review used to write no verdict record: the key was node_id only."""
    gv.write_authorship(quipu=q, graph=GRAPH, node_id=FORGEJO_NODE, agent="lex")
    rec = _rec(root, job="review", state=eph.LIVE, forge="forgejo")
    note, problem = cli._spawn_write_verdict(
        _args(root, "--report"), rec, "approve", HEAD, "https://forge.example/o/n/pulls/5#c1",
        gh=lambda path: _forgejo_pr(), quipu=q, now=NOW)
    assert problem == "" and note.startswith("signed verdict record ")
    iri = note.split()[3]
    out = gv.approval(q, repo="o/n", pr=5, node_id=FORGEJO_NODE, head=HEAD, graph=GRAPH,
                      signers=PINNED)
    assert out["approved"] and [r["record"] for r in out["approvals"]] == [iri]
    assert out["author_agent"] == "lex" and not out["author_agent_unknown"]
    # Approval is per head: another head of the same PR has nothing.
    other = gv.approval(q, repo="o/n", pr=5, node_id=FORGEJO_NODE, head="b" * 40,
                        graph=GRAPH, signers=PINNED)
    assert not other["approved"] and other["approvals"] == []
    # Keyed per PR: another Forgejo PR, or a GitHub node, sees none of it.
    assert not gv.approval(q, repo="o/n", pr=5, node_id=gv.forgejo_pr_node("o/n", 6),
                           head=HEAD, graph=GRAPH, signers=PINNED)["approvals"]
    assert not _approval(q)["approvals"]
    history = gv.history(q, repo="o/n", pr=5, node_id=FORGEJO_NODE, graph=GRAPH,
                         signers=PINNED)
    assert [(row["verdict"], row["head"]) for row in history] == [("approve", HEAD)]


def test_a_forgejo_pr_author_cannot_sign_its_own_review(root, q):
    """Authorship and verdict share one IRI, so independence holds on Forgejo."""
    rec = _rec(root, job="review", state=eph.LIVE, forge="forgejo")
    gv.write_authorship(quipu=q, graph=GRAPH, node_id=FORGEJO_NODE, agent=rec["name"])
    note, problem = cli._spawn_write_verdict(
        _args(root, "--report"), rec, "approve", HEAD, "",
        gh=lambda path: _forgejo_pr(), quipu=q, now=NOW)
    assert note == "" and "NOT written" in problem and "author agent cannot review" in problem
    assert not any("GateApproval" in turtle for turtle, graph in q.knots)


def test_a_signed_forgejo_verdict_at_the_live_head_holds_a_task_job(root, q, monkeypatch):
    """The task gate read signed verdicts for GitHub only; Forgejo now meets
    the record its review wrote."""
    monkeypatch.setattr(cli, "_spawn_quipu", lambda a: q)
    rec = dict(repo="o/n", pr=5, forge="forgejo")
    api = lambda path: []
    a = _args(root, "--report")
    assert not cli._spawn_task_approval(a, rec, _forgejo_pr(), api)
    gv.write_authorship(quipu=q, graph=GRAPH, node_id=FORGEJO_NODE, agent="lex")
    gv.write(_record(pr_node=FORGEJO_NODE), quipu=q, graph=GRAPH, seed=SEED, verifier=SIGNER)
    assert cli._spawn_task_approval(a, rec, _forgejo_pr(), api)
    assert not cli._spawn_task_approval(a, rec, _forgejo_pr(head={"sha": "b" * 40}), api)


def test_review_node_keeps_github_on_node_id():
    assert gv.review_node(_pr(), forge="github", repo="o/n", number=5) == NODE
    assert gv.review_node(_pr(), forge=None, repo="o/n", number=5) == NODE
    # A GitHub reply without node_id stays empty, not a Forgejo-shaped key.
    assert gv.review_node(_forgejo_pr(), forge="github", repo="o/n", number=5) == ""
    assert gv.review_node(_forgejo_pr(), forge="forgejo", repo="o/n", number=5) == FORGEJO_NODE


@pytest.mark.parametrize("failure", ["unregistered", "unreadable", "missing"])
def test_review_report_preserves_written_record_but_refuses_unproved_merge_acceptance(
        root, q, monkeypatch, failure):
    gv.write_authorship(quipu=q, graph=GRAPH, node_id=NODE, agent="lex")
    rec = _rec(root, job="review", state=eph.LIVE)
    if failure == "unregistered":
        monkeypatch.setattr(q, "verify", lambda payload: {
            "trusted": False, "untrusted_reason": "verifier-not-registered"})
    elif failure == "unreadable":
        def unavailable(payload):
            raise gv.VerdictError("verification unavailable")
        monkeypatch.setattr(q, "verify", unavailable)
    else:
        monkeypatch.setattr(q, "knot", lambda turtle, graph: None)
    note, problem = cli._spawn_write_verdict(
        _args(root, "--report"), rec, "approve", HEAD, "https://github.com/o/n/pull/5#c1",
        gh=lambda path: _pr(), quipu=q, now=NOW)
    assert "signed verdict record" in note
    assert "write acknowledged" in problem and "NOT written" not in problem
    if failure == "unregistered":
        assert "verifier-not-registered" in problem
        verdict = _approval(q)
        assert not verdict["approved"]
        assert "verifier-not-registered" in eph.merge_gate(
            dict(rec, job="merge"), HEAD, _pr(), [], GREEN, verdict)
    if failure != "missing":
        assert any("GateApproval" in turtle for turtle, graph in q.knots)


def test_review_verdict_writes_nothing_when_off_and_never_for_other_jobs(root, q, tmp_path):
    rec = _rec(root, job="review", state=eph.LIVE)
    assert cli._spawn_write_verdict(_args(root, "--report"), dict(rec, job="task"), "done",
                                    HEAD, "", gh=1 / 1, quipu=q) == ("", "")
    off = tmp_path / "off"
    (off / "crew").mkdir(parents=True)
    note, problem = cli._spawn_write_verdict(_args(off, "--report"), rec, "approve", HEAD, "",
                                             gh=lambda p: _pr(), quipu=q)
    assert "verdict_graph is unset" in problem and q.knots == []


def test_a_review_report_without_the_head_is_refused(root, monkeypatch, capsys):
    rec = _rec(root, job="review", state=eph.LIVE)
    monkeypatch.setattr(cli, "_spawn_inside", lambda a, **kw: rec["name"])
    assert cli.main(["--root", str(root), "agent", "spawn", "--report", "--verdict",
                     "approve", "--summary", "ok"]) == cli.REFUSED
    assert "--head" in capsys.readouterr().err


# --- the merge job: exact head, lane freed on no-merge ------------------------------

REQ_ID = "f" * 64


def test_a_merge_job_needs_a_pinned_head():
    with pytest.raises(eph.Refused, match="exactly the item's head"):
        eph.validate(eph.Request(job="merge", item="it-1", repo="o/n", pr=5))


def test_a_merge_that_ended_without_merging_frees_the_lane(root):
    first = _rec(root)
    first.update(state=eph.DONE, ended_at=NOW, result={"verdict": "blocked", "cause": "report"})
    eph.write(root, first)
    assert eph.lane_refusal(root, "o/n", 10, NOW + 60) == ""        # no spacing behind it
    first["result"] = {"verdict": "merged", "cause": "report"}
    eph.write(root, first)
    assert "10m apart" in eph.lane_refusal(root, "o/n", 10, NOW + 60)


def test_an_unmerged_ending_releases_chaskis_lane_turn(root):
    rec = _rec(root, request_id=REQ_ID)
    calls = []

    def run(argv, **k):
        calls.append(argv)
        return _R()
    a = _args(root, "--list")
    assert cli._spawn_lane_release(a, dict(rec, result={"verdict": "blocked", "cause": "report"}),
                                   run=run) == ""
    assert cli._spawn_lane_release(a, dict(rec, result={"verdict": "failed", "cause": "stopped"}),
                                   run=run) == ""
    assert calls == [
        ["chaski-github-work", "--config", "/etc/chaski/r.yaml", "lane", "release",
         "--request", REQ_ID, "--outcome", "blocked"],
        ["chaski-github-work", "--config", "/etc/chaski/r.yaml", "lane", "release",
         "--request", REQ_ID, "--outcome", "stopped"]]
    # Never after a merge (chaski sees the merge fact), never without a request id.
    assert cli._spawn_lane_release(a, dict(rec, result={"verdict": "merged"}), run=1 / 1) == ""
    assert cli._spawn_lane_release(a, dict(rec, request_id=None,
                                           result={"verdict": "blocked"}), run=1 / 1) == ""
    failing = type("F", (), {"returncode": 1})()
    assert "NOT released" in cli._spawn_lane_release(
        a, dict(rec, result={"verdict": "blocked", "cause": "report"}), run=lambda *x, **k: failing)


# --- crew PRs record their author agent ----------------------------------------------

def test_st_repo_pr_records_authored_by_agent_for_chaski(q):
    policy = config.Ephemeral(verdict_graph=GRAPH)
    note = pr_preflight.record_authorship({"created": "u", "node_id": NODE}, actor="lex",
                                          quipu=q, policy=policy)
    assert "authoredByAgent lex" in note
    assert gv.author_agent(q, NODE, graph=GRAPH) == "lex"
    # chaski's author_query shape: ?pr aegis:authoredByAgent ?agent in a named graph.
    assert q.knots[-1][1] == GRAPH
    gv.write_authorship(quipu=q, graph=GRAPH, node_id=NODE, agent="other")
    assert gv.author_agent(q, NODE, graph=GRAPH) is None     # two authors: none (fail closed)


def test_forgejo_create_without_node_id_records_authorship(q, candidate):
    """Forgejo's create reply has no node_id; authorship used to fail every
    Forgejo publication with "create result missing node_id"."""
    from test_forgejo_publication import Forgejo, REPO
    api = Forgejo()
    result = pr_preflight.run(".", REPO, "main", "project-new", "Body", "Title", [],
                              create=True, api=api)
    node = gv.forgejo_pr_node(REPO, 99)
    assert result["node_id"] == node
    note = pr_preflight.record_authorship(result, actor="lex", quipu=q,
                                          policy=config.Ephemeral(verdict_graph=GRAPH))
    assert note.startswith("recorded ") and "authoredByAgent lex" in note
    assert gv.author_agent(q, node, graph=GRAPH) == "lex"
    # Keyed per repository and number: another PR has no author from this write.
    assert gv.author_agent(q, gv.forgejo_pr_node(REPO, 98), graph=GRAPH) is None


def test_github_create_without_node_id_still_fails_loudly(q):
    """The Forgejo fallback must not hide a genuinely malformed GitHub reply."""
    assert pr_preflight.created_node(lambda *a: None, "o/n", {"number": 5}) is None
    note = pr_preflight.record_authorship({"created": "u", "number": 5, "node_id": None},
                                          actor="lex", quipu=q, repo="o/n",
                                          policy=config.Ephemeral(verdict_graph=GRAPH))
    assert note == "NOT recorded: create result missing node_id" and q.knots == []


def test_authorship_is_off_by_default_and_needs_an_agent(q, tmp_path, capsys):
    assert pr_preflight.record_authorship({"created": "u", "node_id": NODE}, actor="lex",
                                          quipu=q, root=tmp_path) == (
        f"authorship off: no verdict_graph configured at {tmp_path}")
    assert capsys.readouterr().err == ""
    assert "no agent identity" in pr_preflight.record_authorship(
        {"created": "u", "node_id": NODE}, actor="", quipu=q,
        policy=config.Ephemeral(verdict_graph=GRAPH))
    assert q.knots == []


@pytest.mark.parametrize("fault,reason", [
    ("missing", "create result missing node_id"),
    ("write", "write failed (HTTPError): HTTP 403"),
    ("empty", "read-back expected eph-task-example, got no unique author"),
    ("different", "read-back expected eph-task-example, got other"),
    ("read", "read-back failed (HTTPError): HTTP 403"),
    ("success", None),
])
def test_ephemeral_authorship_verifies_runtime_graph(q, tmp_path, monkeypatch, capsys, fault, reason):
    actor = "eph-task-example"
    monkeypatch.setenv("SHANTY_AGENT", actor)
    monkeypatch.setenv("SHANTY_ROOT", str(tmp_path))
    (tmp_path / "shantytown.toml").write_text(f'[ephemeral]\nverdict_graph = "{GRAPH}"\n')

    def unavailable(*args, **kwargs):
        from urllib.error import HTTPError
        cause = HTTPError("https://example.org/?token=SENTINEL", 403, "private SENTINEL", {}, None)
        raise gv.VerdictError("response SENTINEL") from cause

    if fault in ("write", "read"):
        monkeypatch.setattr(q, "knot" if fault == "write" else "query", unavailable)
    if fault in ("empty", "different"):
        monkeypatch.setattr(gv, "author_agent", lambda *a, **kw: None if fault == "empty" else "other")
    result = {"number": 7, "node_id": None if fault == "missing" else NODE}
    note = pr_preflight.record_authorship(result, root=".", repo="owner/repo", actor=actor, quipu=q)
    if reason:
        assert note == f"NOT recorded: {reason}"
        assert capsys.readouterr().err == f"ERROR authorship NOT recorded for owner/repo#7: {reason}\n"
    else:
        assert note == f"recorded {gv.pr_iri(NODE)} authoredByAgent {actor}"
        assert capsys.readouterr().err == ""


def test_config_reads_and_refuses_the_verdict_keys(tmp_path):
    (tmp_path / "shantytown.toml").write_text(
        f'[ephemeral]\nverdict_graph = "{GRAPH}"\nlane_release = ["c", "--config", "x"]\n')
    eph_cfg = config.load(tmp_path).ephemeral
    assert eph_cfg.verdict_graph == GRAPH and eph_cfg.lane_release == ("c", "--config", "x")
    (tmp_path / "shantytown.toml").write_text('[ephemeral]\nlane_release = "c lane"\n')
    with pytest.raises(config.ConfigError, match="lane_release"):
        config.load(tmp_path)
    (tmp_path / "shantytown.toml").write_text('[ephemeral]\nverdict_graph = "a b"\n')
    with pytest.raises(config.ConfigError, match="verdict_graph"):
        config.load(tmp_path)


# --- review #408: trust an agent cannot give itself ----------------------------------

def test_a_self_enrolled_signer_key_is_rejected_even_when_quipu_trusts_it(q):
    """The measured attack: the reviewer writes its own VerifierRegistration
    (one unsigned write), so quipu's /verdict/verify says trusted. The gate must
    still refuse: the key is not pinned by a human."""
    attacker = bytes(range(7, 39))
    q.register("eph-review-aaaaaa", attacker)            # self-enrolled in quipu
    gv.write(_record(), quipu=q, graph=GRAPH, seed=attacker, verifier="eph-review-aaaaaa")
    q.register("rogue-signer", attacker)
    gv.write(_record(recorded_at="2026-10-28T08:01:00Z"), quipu=q, graph=GRAPH, seed=attacker,
             verifier="rogue-signer")
    out = _approval(q)
    assert not out["approved"]
    assert all("not pinned" in i["why"] for i in out["ignored"])
    # With the attacker's verifier pinned, a signer id that IS an agent of the PR still never counts.
    out = _approval(q, signers={"eph-review-aaaaaa": gv.public_key(attacker).hex()})
    assert not out["approved"] and any("agent of this PR" in row["why"] for row in out["ignored"])


def test_reusing_the_pinned_signer_name_with_a_self_enrolled_key_is_rejected():
    """Re-enroll the PINNED verifier id under the attacker's key in quipu: quipu
    trusts it, but the signature fails under the human-pinned key."""
    q = FakeQuipu()
    attacker = bytes(range(9, 41))
    q.register(SIGNER, attacker)
    gv.write(_record(), quipu=q, graph=GRAPH, seed=attacker, verifier=SIGNER)
    out = _approval(q)
    assert not out["approved"] and "pinned key" in out["ignored"][0]["why"]


def test_records_outside_the_configured_graph_are_never_read(q):
    gv.write(_record(), quipu=q, graph="urn:agent:scratch", seed=SEED, verifier=SIGNER)
    gv.write_authorship(quipu=q, graph="urn:agent:scratch", node_id=NODE, agent="mallory")
    assert not _approval(q)["approved"] and _approval(q)["ignored"] == []
    assert gv.author_agent(q, NODE, graph=GRAPH) is None
    assert _approval(q, graph="urn:agent:scratch")["approved"]       # only where configured
    with pytest.raises(gv.VerdictError, match="ONE configured graph"):
        _approval(q, graph="")


def test_the_pin_file_must_be_owned_by_root_and_not_writable_by_others(tmp_path):
    pin = tmp_path / "verdict-signers.json"
    pin.write_text(json.dumps({"version": 1, "signers": PINNED}))
    os.chmod(pin, 0o644)
    me = os.getuid()
    assert REAL_TRUSTED_SIGNERS(pin, owner=me) == PINNED
    assert REAL_TRUSTED_SIGNERS(pin, owner=me + 1) == {}         # not the owner the gate trusts
    os.chmod(pin, 0o666)
    assert REAL_TRUSTED_SIGNERS(pin, owner=me) == {}             # writable by others
    assert REAL_TRUSTED_SIGNERS(tmp_path / "absent.json", owner=me) == {}
    os.chmod(pin, 0o644)
    pin.write_text(json.dumps({"version": 1, "signers": {SIGNER: "not-hex"}}))
    assert REAL_TRUSTED_SIGNERS(pin, owner=me) == {}


def test_published_gate_fields_read_without_changing_native_legacy_witness(q):
    from shantytown.stable_vocabulary import TERMS
    record = _record()
    gv.write(record, quipu=q, graph=GRAPH, seed=SEED, verifier=SIGNER)
    graph = q.ds.graph(rdflib.URIRef(GRAPH))
    # Leave the actual native witness predicate legacy until the backend
    # prerequisite is installed; only mapped gate/read fields migrate here.
    for name in ('commitSha', 'outcome', 'by', 'targetRef', 'predicateId', 'verifier'):
        old, new = rdflib.URIRef(gv.ontology_base() + name), rdflib.URIRef(TERMS[name])
        for subject, _, value in list(graph.triples((None, old, None))):
            graph.remove((subject, old, value))
            graph.add((subject, new, value))
    assert _approval(q)['approved']


def test_conflicting_gate_alias_values_refuse_instead_of_overwriting(q):
    from shantytown.stable_vocabulary import TERMS
    record = _record()
    gv.write(record, quipu=q, graph=GRAPH, seed=SEED, verifier=SIGNER)
    q.ds.graph(rdflib.URIRef(GRAPH)).add((rdflib.URIRef(record.iri),
        rdflib.URIRef(TERMS['outcome']), rdflib.Literal('changes')))
    with pytest.raises(gv.VerdictError, match='conflicting canonical/legacy'):
        _approval(q)


def test_canonical_signature_is_read_but_old_native_backend_does_not_verify_it(q):
    from shantytown.stable_vocabulary import TERMS
    record = _record()
    gv.write(record, quipu=q, graph=GRAPH, seed=SEED, verifier=SIGNER)
    graph = q.ds.graph(rdflib.URIRef(GRAPH))
    old = rdflib.URIRef(gv.ontology_base() + 'signature')
    for subject, _, value in list(graph.triples((None, old, None))):
        graph.remove((subject, old, value))
        graph.add((subject, rdflib.URIRef(TERMS['signature']), value))
    # The real existing native-witness model stays unchanged. Do not turn
    # a reader-only compatibility control into invented installed acceptance.
    with pytest.raises(gv.VerdictError, match='no recorded aegis:signature'):
        _approval(q)


def test_dual_reader_terms_match_the_independent_published_crosswalk():
    from pathlib import Path
    from shantytown import stable_vocabulary as vocabulary
    rows = json.loads((Path(__file__).parent / 'fixtures/writer-reader-ownership.json').read_text())
    assert {vocabulary.ontology_base() + name: iri for name, iri in vocabulary.TERMS.items()} == {
        vocabulary.ontology_base() + row['old'].rsplit('/', 1)[1]: row['new'] for row in rows}
    with pytest.raises(KeyError):
        vocabulary.aliases('UnpublishedTerm')


def _retype_gate(q, record, new_class):
    graph = q.ds.graph(rdflib.URIRef(GRAPH))
    subject = rdflib.URIRef(record.iri)
    graph.remove((subject, rdflib.RDF.type, rdflib.URIRef(gv.ontology_base() + 'GateApproval')))
    graph.add((subject, rdflib.RDF.type, rdflib.URIRef(new_class)))


def test_gate_typed_with_the_published_w3id_class_is_read(q):
    # aegis-m5s.3: quipu ns#GateApproval is published, so a record a w3id
    # writer types that way must still approve. Before this reader change
    # the class filter named only the aegis spelling and this returned False.
    from shantytown.stable_vocabulary import TERMS
    record = _record()
    gv.write(record, quipu=q, graph=GRAPH, seed=SEED, verifier=SIGNER)
    _retype_gate(q, record, TERMS['GateApproval'])
    assert _approval(q)['approved']


def test_gate_typed_with_an_unpublished_class_spelling_is_not_read(q):
    # The negative control: no namespace guessing, so a look-alike class
    # in another namespace never becomes an approval.
    record = _record()
    gv.write(record, quipu=q, graph=GRAPH, seed=SEED, verifier=SIGNER)
    _retype_gate(q, record, 'https://w3id.org/intigraph/camayoc/core/ns#GateApproval')
    assert not _approval(q)['approved']


# --- aegis-n0wc R1: the verify wait, and that a timeout is still not approval ----

class _Resp:
    def __init__(self, body): self.body = body
    def __enter__(self): return self
    def __exit__(self, *a): return False
    def read(self, n): return self.body


def test_the_verify_client_waits_past_quipus_slow_p90(monkeypatch):
    # A 27 s p90 verify must be waited for: the default bound sits above Quipu's
    # top finite latency bucket (30 s), and it is what urlopen actually receives.
    seen = {}

    def urlopen(req, timeout):
        seen["timeout"] = timeout
        return _Resp(b'{"trusted": true}')

    monkeypatch.setattr(gv.urllib.request, "urlopen", urlopen)
    assert gv.VERIFY_TIMEOUT_S == 60.0
    assert gv.Quipu("http://q.invalid")._post("/verdict/verify", {}, {}) == {"trusted": True}
    assert seen["timeout"] == gv.VERIFY_TIMEOUT_S > 30.0


def test_a_verify_that_times_out_is_still_not_approved(monkeypatch):
    # Fail-closed is unchanged: a timeout raises VerdictError, never a pass.
    def urlopen(req, timeout):
        raise TimeoutError("timed out")

    monkeypatch.setattr(gv.urllib.request, "urlopen", urlopen)
    with pytest.raises(gv.VerdictError, match="timed out"):
        gv.Quipu("http://q.invalid")._post("/verdict/verify", {}, {})


def test_the_prefix_label_is_cosmetic_so_records_written_before_it_changed_read_the_same(q):
    """The label in st's Turtle changed; the IRIs it abbreviates did not. A record
    written under the old label and one written now are the same triples, so
    stored approvals and authorship stay readable by every query."""
    rdflib = pytest.importorskip("rdflib")
    from rdflib.compare import isomorphic
    gv.write(_record(), quipu=q, graph=GRAPH, seed=SEED, verifier=SIGNER)
    gv.write_authorship(quipu=q, graph=GRAPH, node_id=NODE, agent="lex")
    for turtle, _ in q.knots:
        assert "@prefix st: <%s>" % gv.ontology_base() in turtle
        earlier = turtle.replace("st:", "legacylabel:")
        now, then = rdflib.Graph().parse(data=turtle, format="turtle"), rdflib.Graph().parse(data=earlier, format="turtle")
        assert len(now) > 0 and isomorphic(now, then)
        assert all(str(p).startswith(gv.ontology_base()) for p in now.predicates() if str(p) != str(rdflib.RDF.type))
    # A server may hand an agent back compacted under its own label.
    assert gv._local("legacylabel:lex") == "lex" and gv._local(gv.ontology_base() + "Lex") == "lex"


def test_replayed_scoped_approval_signs_original_comment_link(root, q, monkeypatch):
    from shantytown import review_scope as scope
    gv.write_authorship(quipu=q, graph=GRAPH, node_id=NODE, agent="lex")
    rec = _rec(root, job="review", state=eph.LIVE, review_scope="save")
    url = "https://github.com/o/n/pull/5#issuecomment-1"
    summary = f"APPROVE\n{scope.IN}\n{scope.OUT}\nPrivate note"
    posted = []
    monkeypatch.setattr(cli, "_spawn_post_review_comment",
                        lambda *args: posted.append(args[-1]) or (url, "posted"))
    for _ in range(2):
        evidence, _ = cli._spawn_direct_review_comment(root, rec, "approve", HEAD, summary)
    assert len(posted) == 1 and "Private" not in posted[0]
    assert evidence == url
    _, problem = cli._spawn_write_verdict(
        _args(root, "--report"), rec, "approve", HEAD, evidence,
        gh=lambda path: _pr(), quipu=q, now=NOW)
    assert not problem and _approval(q)["approved"]
    assert any(url in turtle for turtle, graph in q.knots if graph == GRAPH)
