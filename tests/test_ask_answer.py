"""A signed answer is read apart from lifecycle status. All evidence is synthetic."""
from argparse import Namespace
from copy import deepcopy
import json

import pytest

from shantytown import ask_answer, seeds_item, work_context, work_item
from shantytown.ask_answer import ANSWERED, UNANSWERED, UNKNOWN, Choice
from shantytown.protocols import WorkItem

ASK = "demo-1"
IRI = "https://seeds.local/item/demo-1"
PROJECT, REQUESTS, ANSWERS = "urn:example:project", "urn:example:requests", "urn:example:answers"
OPEN = "https://schema.org/PotentialActionStatus"
VERSION, STATUS = "https://schema.org/version", "https://schema.org/actionStatus"
CURRENT = ask_answer.RIKUY + "currentRevision"
SIGNER, ACTOR = "fixture-signer", "urn:example:operator"
CREATION = {"actor": "urn:example:admin", "timestamp": "2026-01-01T00:00:00Z"}
TEMPLATE = ("SELECT * WHERE { GRAPH <{project}> { VALUES ?ask { "
            + " ".join(f"<{{ask{n}}}>" for n in range(1, 51))
            + " } } GRAPH <{requests}> { } GRAPH <{answers}> { } } LIMIT 501")
SETTINGS = f'''endpoint = "http://graph.test/"
definition = "query.json"
project = "{PROJECT}"
requests = "{REQUESTS}"
answers = "{ANSWERS}"
open_status = "{OPEN}"
answers_g = 42
answers_creation = {{ actor = "{CREATION["actor"]}", timestamp = "{CREATION["timestamp"]}" }}
[[admitted]]
signer = "{SIGNER}"
actor = "{ACTOR}"
'''


def decision(n=1, *, signed=12, current=12, option="Yes", action="choose", at=100, iri=IRI):
    """One row; the request's own revision is always 1, never the Ask's."""
    request = f"urn:example:request:{n}"
    row = {"ask": iri, "ask_revision": current, "decision": f"urn:rikuy:operation:{n:064x}",
           "request": request, "request_revision": 1, "action": action,
           "attestation": f"urn:quipu:attest:{n:064x}", "signer": SIGNER, "actor": ACTOR,
           "attest_graph": ANSWERS, "recorded_at": at,
           "expect": [{"graph": PROJECT, "s": iri, "p": VERSION, "o": {"kind": "int", "value": signed}},
                      {"graph": PROJECT, "s": iri, "p": STATUS, "o": {"kind": "iri", "value": OPEN}},
                      {"graph": REQUESTS, "s": request, "p": CURRENT, "o": {"kind": "int", "value": 1}},
                      {"graph": ANSWERS, "s": request, "p": "urn:example:decided", "o": None}],
           "manifest": {"id": request, "revision": 1, "seed": iri, "itemRevision": signed,
                        "options": ["Yes", "No"], "actions": ["choose", "later"]}}
    return row | ({"option": option} if action == "choose" else {})


def later(n, **over):
    return decision(n, action="later", **over)


def bare(current=12, iri=IRI):
    return {"ask": iri, "ask_revision": current}


class Server:
    """Answers the three reads; `edit` changes one reply before it is returned."""

    def __init__(self, *rows, edit=None):
        self.rows, self.edit, self.calls = rows, edit or {}, []

    def __call__(self, url, body, timeout):
        assert url.startswith("http://graph.test/") and 0 < timeout <= ask_answer.SECONDS
        path = url.removeprefix("http://graph.test").partition("?")[0]
        self.calls.append(path)
        if path == "/graphs":
            assert body is None
            reply = {"count": 1, "graphs": [{"iri": ANSWERS, "class": "committed", "g": 42,
                                             "creation": dict(CREATION)}]}
        elif path == "/ask":
            assert set(body) == {"name", "params"} and "graph" not in body["params"]
            sparql = TEMPLATE
            for n in range(1, 51):
                sparql = sparql.replace(f"{{ask{n}}}", body["params"].get(f"ask{n}", "urn:none:ask"))
            for name in ("project", "requests", "answers"):
                sparql = sparql.replace(f"{{{name}}}", body["params"][name])
            rows = [row | {k: json.dumps(row[k]) for k in ("expect", "manifest")
                           if isinstance(row.get(k), (list, dict))} for row in self.rows]
            reply = {"query": body["name"], "sparql": sparql, "rows": rows, "count": len(rows),
                     "truncated": False}
        else:
            reply = {"found": True, "verified": True, "receipt": {"challenge": {
                "nonce": body["nonce"], "actor": ACTOR,
                "proposal": {"signer": SIGNER, "graph": ANSWERS}}}}
        if path in self.edit:
            self.edit[path](reply)
        return reply


@pytest.fixture(autouse=True)
def unpinned():
    ask_answer._PINNED.clear()
    yield
    ask_answer._PINNED.clear()


@pytest.fixture
def root(tmp_path):
    (tmp_path / "query.json").write_text(json.dumps({
        "name": ask_answer.QUERY, "template": TEMPLATE, "params": [
            *({"name": n, "type": "iri", "required": True}
              for n in ("project", "requests", "answers", "ask1")),
            *({"name": f"ask{n}", "type": "iri", "required": False, "default": "urn:none:ask"}
              for n in range(2, 51))]}))
    (tmp_path / "answers.toml").write_text(SETTINGS)
    (tmp_path / "shantytown.toml").write_text(
        f'[env]\nSHANTY_SIGNED_ANSWERS = "{tmp_path / "answers.toml"}"\n')
    return tmp_path


def one(root, server, seen=12, receipts=True):
    return ask_answer.read({ASK: seen}, ask_answer.settings(root), receipts=receipts, http=server)[ASK]


def item(**over):
    base = dict(id=ASK, title="Which way?", status="open", assignee="ana", priority=1,
                description="", issue_type="ask", revision=12)
    return WorkItem(**{**base, **over})


def test_a_choice_signed_at_the_current_revision_is_the_answer(root):
    server = Server(decision())
    got = one(root, server)
    assert (got.state, got.revision, got.history) == (ANSWERED, 12, ())
    assert got.choice == Choice("Yes", 12, decision()["decision"])
    assert server.calls == ["/graphs", "/ask", "/attest/receipt"]


def test_a_covered_ask_without_a_choice_is_unanswered(root):
    assert one(root, Server(bare())) == ask_answer.Answer(UNANSWERED, 12)
    got = one(root, Server(later(1)))
    assert (got.state, got.reason, got.history[0].option) == (UNANSWERED, "later", None)


def test_an_older_choice_is_history_with_the_revision_signed(root):
    # Closing the Ask moved it from 12 to 13 after the signature.
    got = one(root, Server(decision(current=13)), seen=13)
    assert (got.state, got.choice, got.history) == (
        UNANSWERED, None, (Choice("Yes", 12, decision()["decision"]),))
    got = one(root, Server(decision(signed=11), decision(2, option="No")))
    assert (got.state, got.choice.option, got.history[0].revision) == (ANSWERED, "No", 11)


def test_a_choice_may_follow_later_but_not_precede_it(root):
    assert one(root, Server(later(1, at=99), decision(2))).state == ANSWERED
    assert one(root, Server(later(1, at=101), decision(2))).state == UNKNOWN


def edited(**fields):
    return decision() | fields


def deep(change):
    row = deepcopy(decision())
    change(row)
    return row


@pytest.mark.parametrize("rows", [
    [],
    [edited(attestation="urn:quipu:attest:1")],
    [{k: v for k, v in decision().items() if k != "attestation"}],
    [edited(decision="urn:example:decision")],
    [edited(signer="other")],
    [edited(actor="urn:example:other")],
    [edited(attest_graph=REQUESTS)],
    [edited(recorded_at="100")],
    [edited(expect="not json")],
    [{k: v for k, v in decision().items() if k != "manifest"}],
    [edited(option="Maybe")],
    [edited(action="comment")],
    [later(1) | {"option": "Yes"}],
    [edited(request_revision=2)],
    [edited(request="urn:example:request:other")],
    [deep(lambda r: r["expect"].pop(0))],
    [deep(lambda r: r["expect"].pop(1))],
    [deep(lambda r: r["expect"].pop(2))],
    [deep(lambda r: r["expect"].append(r["expect"][0]))],
    [deep(lambda r: r["expect"][0].update(graph=REQUESTS))],
    [deep(lambda r: r["expect"][0].update(s="https://seeds.local/item/demo-2"))],
    [deep(lambda r: r["expect"][0].update(o=None))],
    [deep(lambda r: r["expect"][0]["o"].update(kind="str"))],
    [deep(lambda r: r["expect"][1]["o"].update(value="urn:example:closed"))],
    [deep(lambda r: r["manifest"].update(itemRevision=1))],
    [deep(lambda r: r["manifest"].update(seed="https://seeds.local/item/demo-2"))],
    [deep(lambda r: r["manifest"].update(actions=["later"]))],
    [decision(signed=13)],
    [decision(current="12")],
    [decision(), decision(2)],
    [decision(), decision(2, option="No")],
    [decision(), edited(attestation="urn:quipu:attest:" + "f" * 64)],
    [decision(), decision(2, signed=11) | {"signer": "other"}],
    [decision(), decision(2, signed=11, current=13)],
    [bare(), decision()],
    [bare(), bare(13)],
])
def test_unproven_evidence_is_unknown_with_a_reason_and_no_choice(root, rows):
    got = one(root, Server(*rows))
    assert got.state == UNKNOWN and got.reason and got.choice is None and got.history == ()


@pytest.mark.parametrize("option", ["Yes", "No"])
def test_two_choices_at_one_revision_conflict_even_when_they_agree(root, option):
    got = one(root, Server(decision(), decision(2, option=option, at=101)))
    assert (got.state, got.reason) == (UNKNOWN, "more than one choice on the current revision")


def test_an_older_decision_with_two_receipts_is_not_history(root):
    old = decision(signed=11)
    got = one(root, Server(old, old | {"attestation": "urn:quipu:attest:" + "f" * 64}))
    assert (got.state, got.history) == (UNKNOWN, ())


@pytest.mark.parametrize("seen", [11, 13, None, "12"])
def test_an_ask_that_moved_between_reads_is_unknown(root, seen):
    assert one(root, Server(decision()), seen=seen).state == UNKNOWN
    assert one(root, Server(bare()), seen=seen).state == UNKNOWN


@pytest.mark.parametrize("path, change", [
    ("/graphs", lambda r: r.update(count=0, graphs=[])),
    ("/graphs", lambda r: r["graphs"][0].update(g=43)),
    ("/graphs", lambda r: r["graphs"][0].update({"class": "overlay"})),
    ("/graphs", lambda r: r["graphs"][0]["creation"].update(timestamp="2026-01-02T00:00:00Z")),
    ("/graphs", lambda r: r["graphs"][0]["creation"].update(actor="urn:example:other")),
    ("/ask", lambda r: r.update(query="other")),
    ("/ask", lambda r: r.update(sparql=r["sparql"].replace(PROJECT, "urn:example:else"))),
    ("/ask", lambda r: r.update(truncated=True)),
    ("/ask", lambda r: r.pop("truncated")),
    ("/ask", lambda r: r.update(count=2)),
    ("/ask", lambda r: r.update(rows=r["rows"] * 501, count=501)),
    ("/ask", lambda r: r["rows"].append(bare(iri="https://seeds.local/item/demo-9")) or r.update(count=2)),
    ("/attest/receipt", lambda r: r.update(found=False)),
    ("/attest/receipt", lambda r: r.update(verified=False)),
    ("/attest/receipt", lambda r: r["receipt"]["challenge"].update(nonce="0" * 64)),
    ("/attest/receipt", lambda r: r["receipt"]["challenge"].update(actor="urn:example:other")),
    ("/attest/receipt", lambda r: r["receipt"]["challenge"]["proposal"].update(signer="other")),
    ("/attest/receipt", lambda r: r["receipt"]["challenge"]["proposal"].update(graph=REQUESTS)),
])
def test_a_reply_outside_the_contract_is_unknown(root, path, change):
    got = one(root, Server(decision(), edit={path: change}))
    assert got.state == UNKNOWN and got.reason and got.choice is None


def test_a_wrong_answers_graph_cannot_look_unanswered(root):
    server = Server(bare(), edit={"/graphs": lambda r: r.update(count=0, graphs=[])})
    assert one(root, server).state == UNKNOWN and server.calls == ["/graphs"]
    # A refusal is not remembered, and a proof is read once per process.
    good = Server(bare())
    assert [one(root, good).state for _ in range(2)] == [UNANSWERED] * 2
    assert good.calls == ["/graphs", "/ask", "/ask"]


def test_a_failed_read_leaks_no_reply(root):
    def broken(url, body, timeout):
        raise OSError("private reply text")

    got = one(root, broken)
    assert got.state == UNKNOWN and "OSError" in got.reason and "private" not in got.reason


def test_the_reads_share_one_deadline(root, monkeypatch):
    ticks = iter([0.0, 1.0, 9.0])
    monkeypatch.setattr(ask_answer.time, "monotonic", lambda: next(ticks))
    server = Server(decision())
    got = one(root, server)
    assert got.state == UNKNOWN and "TimeoutError" in got.reason and server.calls == ["/graphs"]


def test_one_read_serves_the_batch_and_keeps_asks_apart(root):
    cfg = ask_answer.settings(root)
    two = "https://seeds.local/item/demo-2"
    server = Server(decision(), bare(4, iri=two))
    got = ask_answer.read({ASK: 12, "demo-2": 4, "demo-3": 1}, cfg, receipts=False, http=server)
    assert {k: v.state for k, v in got.items()} == {
        ASK: ANSWERED, "demo-2": UNANSWERED, "demo-3": UNKNOWN}
    assert server.calls == ["/graphs", "/ask"]
    full = {f"demo-{n}": 1 for n in range(1, 51)}
    rows = [bare(1, iri=f"https://seeds.local/item/{key}") for key in full]
    got = ask_answer.read(full, cfg, receipts=False, http=Server(*rows))
    assert {v.state for v in got.values()} == {UNANSWERED}
    with pytest.raises(ValueError, match="at most"):
        ask_answer.read(full | {"demo-51": 1}, cfg, receipts=False, http=server)


def test_only_the_deployment_file_can_turn_it_on(root, tmp_path, monkeypatch):
    path = root / "answers.toml"
    monkeypatch.setenv(ask_answer.SETTING, str(path))
    empty = tmp_path / "other"
    empty.mkdir()
    assert ask_answer.settings(empty) is None and ask_answer.settings(None) is None
    assert ask_answer.for_item(item(), empty) is None
    for broken in (SETTINGS.replace(f'"{SIGNER}"', '""'), SETTINGS.partition("[[admitted]]")[0],
                   SETTINGS.replace("= 42", '= "42"'), SETTINGS.replace("http://", "file://")):
        path.write_text(broken)
        got = ask_answer.for_item(item(), root)
        assert got.state == UNKNOWN and "settings are unreadable" in got.reason


def shown(monkeypatch, root, value, *rows):
    monkeypatch.setattr(ask_answer.read, "__kwdefaults__", {"http": Server(*rows)})
    tracker = type("Tracker", (), {"get": lambda self, item_id: value})()
    return work_item.command(Namespace(item_action="show", item=value.id, root=root), tracker)


@pytest.mark.parametrize("status", ["open", "closed"])
def test_item_show_reports_answer_and_status_independently(monkeypatch, root, status):
    got = shown(monkeypatch, root, item(status=status), decision())
    assert got["status"] == status and got["signed_answer"]["choice"]["option"] == "Yes"
    got = shown(monkeypatch, root, item(status=status), bare())
    assert got["status"] == status and got["signed_answer"]["state"] == UNANSWERED


def test_no_signer_actor_or_receipt_reaches_the_output(monkeypatch, root):
    rows = decision(signed=11), decision(2)
    text = json.dumps(shown(monkeypatch, root, item(), *rows))
    text += "\n".join(ask_answer.lines(one(root, Server(*rows))))
    assert decision(2)["decision"] in text
    assert not any(private in text for private in (SIGNER, ACTOR, "quipu:attest", "itemRevision"))


def test_item_show_is_unchanged_when_off_or_not_an_ask(monkeypatch, root, tmp_path):
    assert "signed_answer" not in shown(monkeypatch, root, item(issue_type="task"))
    (root / "shantytown.toml").write_text("")
    assert "signed_answer" not in shown(monkeypatch, root, item())


@pytest.mark.parametrize("rows, expected", [
    ([decision()], "signed answer: Yes (signed at revision 12; record: "),
    ([decision(signed=11)], "history, not the current answer: Yes (signed at revision 11; "),
    ([bare()], "signed answer: none at the current revision 12"),
    ([later(1)], "signed answer: none at the current revision 12 (later)"),
    ([], "signed answer: UNKNOWN (the read did not cover this Ask); this is not an unanswered Ask"),
])
def test_exact_context_shows_the_answer_beside_the_unchanged_status(monkeypatch, root, rows, expected):
    monkeypatch.setattr(seeds_item, "read_item", lambda tracker, item_id: item())
    monkeypatch.setattr(ask_answer.read, "__kwdefaults__", {"http": Server(*rows)})

    class Tracker:
        def prove_store(self):
            raise OSError("no store")

    text = work_context.render(work_context.context(
        Tracker(), ASK, onto="https://example.org/", root=root))
    assert expected in text and "item: [open] P1 Which way?" in text
