"""A signed answer is read apart from lifecycle status. All evidence is synthetic."""
from argparse import Namespace
from copy import deepcopy
import io
import json
from pathlib import Path

import pytest

from shantytown import ask_answer, seeds_item, seeds_reader, work_context, work_item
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
ONTO = "http://aegis.gastown.local/ontology/"
TYPE = "http://www.w3.org/1999/02/22-rdf-syntax-ns#type"
DEFINITION = Path(__file__).parent / "fixtures/signed_answers/ask_signed_answers_v1.json"
TEMPLATE = json.loads(DEFINITION.read_text())["template"]
NOBODY = "https://schema.org/version"      # the query's own value for an unused slot
CONTROL = "https://seeds.local/item/demo-control"
SETTINGS = f'''endpoint = "http://graph.test/"
definition = "query.json"
project = "{PROJECT}"
requests = "{REQUESTS}"
answers = "{ANSWERS}"
open_status = "{OPEN}"
answers_g = 42
answers_creation = {{ actor = "{CREATION["actor"]}", timestamp = "{CREATION["timestamp"]}" }}
control = {{ ask = "{CONTROL}", option = "Yes", signed_revision = 3, attestation = "urn:quipu:attest:{900:064x}" }}
evidence = {{ attested_only = "urn:example:proof:1", reader_scope = "urn:example:proof:2" }}
[[admitted]]
signer = "{SIGNER}"
actor = "{ACTOR}"
'''


def decision(n=1, *, signed=12, current=12, option="Yes", action="choose", at=100, iri=IRI):
    """One row; the request's own revision is always 1, never the Ask's."""
    request = f"urn:example:request:{n}"
    row = {"ask": iri, "ask_revision": current, "decision": f"urn:rikuy:operation:{n:064x}",
           "decision_type": ask_answer.RIKUY + "Decision", "seed": iri,
           "attestation_type": ONTO + "AttestedWrite", "request": request, "request_revision": 1, "action": action,
           "attestation": f"urn:quipu:attest:{n:064x}", "signer": SIGNER, "actor": ACTOR,
           "attest_graph": ANSWERS, "recorded_at": at,
           "expect": [{"graph": PROJECT, "s": iri, "p": VERSION, "o": {"kind": "int", "value": signed}},
                      {"graph": PROJECT, "s": iri, "p": STATUS, "o": {"kind": "iri", "value": OPEN}},
                      {"graph": REQUESTS, "s": request, "p": CURRENT, "o": {"kind": "int", "value": 1}},
                      {"graph": ANSWERS, "s": f"urn:rikuy:operation:{n:064x}", "p": TYPE, "o": None},
                      {"graph": ANSWERS, "s": request + "#revision-1", "p": ask_answer.RIKUY + "decided",
                       "o": None}],
           "manifest": {"id": request, "revision": 1, "seed": iri, "itemRevision": signed,
                        "options": ["Yes", "No"], "actions": ["choose", "later"]}}
    return row | ({"option": option} if action == "choose" else {})


def later(n, **over):
    return decision(n, action="later", **over)


def bare(current=12, iri=IRI):
    return {"ask": iri, "ask_revision": current}


def control():
    """The configured choice whose presence proves that the answers graph was read: history by now."""
    return decision(900, signed=3, current=4, iri=CONTROL)


def signed_facts(row):
    """The facts about the decision in a receipt's proposal, as the card page signs them."""
    kinds = {"action": "str", "optionLabel": "str", "revision": "int"}
    return [{"s": row["decision"], "p": name if name == TYPE else ask_answer.RIKUY + name,
             "o": {"kind": kinds.get(name, "iri"), "value": row[key]}}
            for name, key in (("action", "action"), ("optionLabel", "option"), (TYPE, "decision_type"),
                              ("seed", "seed"), ("request", "request"), ("revision", "request_revision"))
            if key in row]


class Server:
    """Answers the three reads; `edit` changes one reply before it is returned."""

    def __init__(self, *rows, edit=None, control=control):
        self.rows, self.edit, self.calls, self.control = rows, edit or {}, [], control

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
                sparql = sparql.replace(f"{{ask{n}}}", body["params"].get(f"ask{n}", NOBODY))
            for name in ("project", "requests", "answers"):
                sparql = sparql.replace(f"{{{name}}}", body["params"][name])
            rows = [row | {k: json.dumps(row[k]) for k in ("expect", "manifest")
                           if isinstance(row.get(k), (list, dict))}
                    for row in (*self.rows, *([self.control()] if CONTROL in body["params"].values() else []))]
            reply = {"query": body["name"], "sparql": sparql, "rows": rows, "count": len(rows),
                     "truncated": False}
        else:
            facts = [fact for row in self.rows if row.get("attestation", "").endswith(body["nonce"])
                     for fact in signed_facts(row)]
            reply = {"found": True, "verified": True, "receipt": {"challenge": {
                "nonce": body["nonce"], "actor": ACTOR,
                "proposal": {"signer": SIGNER, "graph": ANSWERS, "datums": facts}}}}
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
    (tmp_path / "query.json").write_text(DEFINITION.read_text())
    (tmp_path / "answers.toml").write_text(SETTINGS)
    (tmp_path / "shantytown.toml").write_text(
        f'[env]\nSHANTY_SIGNED_ANSWERS = "{tmp_path / "answers.toml"}"\nSHANTY_ONTO_NS = "{ONTO}"\n')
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
    # A condition on the item that the choice settles is no contradiction.
    extra = {"graph": PROJECT, "s": "https://seeds.local/item/demo-2", "p": VERSION,
             "o": {"kind": "int", "value": 3}}
    row = deep(lambda r: r["expect"].append(extra) or r["manifest"].update(settlement={"target": extra["s"]}))
    assert one(root, Server(row)) == got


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
    ("/ask", lambda r: r.update(count=r["count"] + 1)),
    ("/ask", lambda r: r.update(rows=(r["rows"] * 501)[:501], count=501)),
    ("/ask", lambda r: r["rows"].append(bare(iri="https://seeds.local/item/demo-9")) or r.update(count=len(r["rows"]))),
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


def without(*columns):
    return {k: v for k, v in decision().items() if k not in columns}


def text(column, old, new):
    """The row with that column as JSON text, changed in a way that no parsed value can show."""
    raw = json.dumps(decision()[column])
    assert raw.count(old) >= 1
    return edited(**{column: raw.replace(old, new, 1)})


OTHER_DECISION = "urn:rikuy:operation:" + "f" * 64


@pytest.mark.parametrize("rows", [
    # The query also returns records that are no Decision, so that they can read as unknown.
    [without("decision_type")],
    [edited(decision_type=ask_answer.RIKUY + "Comment")],
    [without("attestation_type")],
    [edited(attestation_type=ask_answer.RIKUY + "Decision")],
    [without("seed")],
    [edited(seed="https://seeds.local/item/demo-2")],
    [without("decision_type", "seed", "attestation_type")],       # the earlier form of the query
    [decision(), decision(2, signed=11) | {"decision_type": ask_answer.RIKUY + "Note"}],
    # `in` finds a part of a text as well.
    [deep(lambda r: r.update(option="Y") or r["manifest"].update(options="Yes"))],
    [deep(lambda r: r["manifest"].update(actions="choose or later"))],
    [deep(lambda r: r["manifest"].update(options=["Yes", None]))],
    [deep(lambda r: r["manifest"].update(options={"Yes": 1}))],
    [later(1) | {"manifest": later(1)["manifest"] | {"options": "Yes"}}],
    # A lenient parser keeps the last of two equal keys and takes numbers JSON does not have.
    [text("manifest", '"options": ', '"options": ["A", "B"], "options": ')],
    [text("manifest", '"options": ', '"options": ["Yes", "No"], "options": ')],
    [text("manifest", '"itemRevision": ', '"item\\u0052evision": 11, "itemRevision": ')],
    [text("manifest", '{', '{"settlement": {"target": "a", "target": "b"}, ')],
    [text("manifest", '{', '{"expiresAt": NaN, ')],
    [text("manifest", '{', '{"expiresAt": Infinity, ')],
    [text("manifest", '{', '{"expiresAt": 1.5, ')],
    [text("expect", '"value": 12', '"value": 11, "value": 12')],
    [text("expect", '"o": {', '"o": null, "o": {')],
    [text("expect", '[', '[{"graph": "g", "s": "s", "p": "p", "o": {"kind": "int", "value": -Infinity}}, ')],
    # The signature names its own decision, twice.
    [deep(lambda r: r["expect"].pop(3))],
    [deep(lambda r: r["expect"].pop(4))],
    [deep(lambda r: r["expect"].append(r["expect"][3]))],
    [deep(lambda r: r["expect"][3].update(s=OTHER_DECISION))],
    [deep(lambda r: r["expect"][3].update(o={"kind": "iri", "value": "urn:example:type"}))],
    [deep(lambda r: r["expect"][3].update(graph=REQUESTS))],
    [deep(lambda r: r["expect"][4].update(s="urn:example:request:1#revision-2"))],
    [edited(decision=OTHER_DECISION)],
    # True equals 1 and is no revision; null is no value.
    [edited(request_revision=True)],
    [deep(lambda r: r["manifest"].update(revision=True))],
    [deep(lambda r: r["expect"][2]["o"].update(value=True))],
    [edited(note=None)],
    [bare() | {"action": "choose"}],
    [decision(), decision()],
])
def test_evidence_outside_the_contract_is_unknown(root, rows):
    got = one(root, Server(*rows))
    assert got.state == UNKNOWN and got.reason and got.choice is None and got.history == ()


def facts(reply):
    return reply["receipt"]["challenge"]["proposal"]["datums"]


@pytest.mark.parametrize("change", [
    lambda r: facts(r)[1]["o"].update(value="No"),
    lambda r: facts(r)[1]["o"].update(kind="iri"),
    lambda r: facts(r)[1].update(s=OTHER_DECISION),
    lambda r: facts(r).pop(1),
    lambda r: facts(r).append(deepcopy(facts(r)[1])),
    lambda r: facts(r)[0]["o"].update(value="later"),
    lambda r: r["receipt"]["challenge"]["proposal"].pop("datums"),
])
def test_a_receipt_for_another_option_is_unknown(root, change):
    got = one(root, Server(decision(), edit={"/attest/receipt": change}))
    assert got.state == UNKNOWN and got.reason and got.choice is None


def fact(reply, name):
    """The one fact of the receipt with that name."""
    found, = (f for f in facts(reply) if f["p"] == (TYPE if name == "type" else ask_answer.RIKUY + name))
    return found


ELSEWHERE = {"type": ask_answer.RIKUY + "Comment", "seed": "https://seeds.local/item/demo-2",
             "request": "urn:example:request:2", "revision": 2}


@pytest.mark.parametrize("name", ELSEWHERE)
@pytest.mark.parametrize("change", [
    lambda r, name: fact(r, name)["o"].update(value=ELSEWHERE[name]),
    lambda r, name: fact(r, name)["o"].update(kind="str"),
    lambda r, name: fact(r, name).update(s=OTHER_DECISION),
    lambda r, name: fact(r, name).update(o=None),
    lambda r, name: facts(r).remove(fact(r, name)),
    lambda r, name: facts(r).append(deepcopy(fact(r, name))),
    lambda r, name: facts(r).append(deepcopy(fact(r, name)) | {"o": {"kind": "iri", "value": ELSEWHERE[name]}}),
], ids=["elsewhere", "kind", "subject", "null", "missing", "twice", "contradicted"])
def test_a_receipt_for_another_request_ask_or_record_is_unknown(root, name, change):
    got = one(root, Server(decision(), edit={"/attest/receipt": lambda r: change(r, name)}))
    assert (got.state, got.reason, got.choice) == (UNKNOWN, "the receipt is for another answer", None)


@pytest.mark.parametrize("value", [True, 1.0, "1"])
def test_a_receipt_revision_that_only_looks_like_the_request_revision_is_unknown(root, value):
    got = one(root, Server(decision(), edit={
        "/attest/receipt": lambda r: fact(r, "revision")["o"].update(value=value)}))
    assert got.state == UNKNOWN and got.choice is None


def test_a_receipt_may_hold_more_facts_in_any_order(root):
    # The card page also signs these. st reads nothing from them.
    row = decision()
    more = [{"s": row["decision"], "p": ask_answer.RIKUY + "operationId", "o": {"kind": "str", "value": "1"}},
            {"s": row["decision"], "p": ask_answer.RIKUY + "comment", "o": {"kind": "str", "value": "Why"}},
            {"s": row["request"] + "#revision-1", "p": ask_answer.RIKUY + "decided",
             "o": {"kind": "iri", "value": row["decision"]}}]
    got = one(root, Server(row, edit={"/attest/receipt": lambda r: facts(r).extend(more) or facts(r).reverse()}))
    assert (got.state, got.choice.option) == (ANSWERED, "Yes")


@pytest.mark.parametrize("path, change", [
    ("/graphs", lambda r: r.update(count=True)),
    ("/graphs", lambda r: r["graphs"][0].update(g=42.0)),
    ("/graphs", lambda r: r["graphs"][0]["creation"].update(source="urn:example:import")),
    ("/ask", lambda r: r.update(count=float(r["count"]))),
    ("/ask", lambda r: r.update(error="partial")),
])
def test_a_reply_with_another_type_or_an_error_is_unknown(root, path, change):
    got = one(root, Server(decision(), edit={path: change}))
    assert got.state == UNKNOWN and got.reason and got.choice is None


@pytest.mark.parametrize("change", [
    lambda r: r.clear(),
    lambda r: r.update(bare(4, iri=CONTROL)) or [r.pop(k) for k in set(r) - {"ask", "ask_revision"}],
    lambda r: r.update(option="No"),
    lambda r: r.update(attestation="urn:quipu:attest:" + "f" * 64),
    lambda r: r.update(signer="other"),
    lambda r: r.update(ask_revision="4"),
    lambda r: [r.pop(k) for k in ("decision_type", "seed", "attestation_type")],
])
def test_without_the_control_choice_no_ask_reads_as_unanswered(root, change):
    # An answers graph this reader may not see gives rows without a decision, and no error.
    def changed():
        row = control()
        change(row)
        return row or bare(iri="https://seeds.local/item/demo-2")

    got = ask_answer.read({ASK: 12, "demo-2": 12}, ask_answer.settings(root), receipts=False,
                          http=Server(bare(), control=changed))
    assert {(v.state, v.choice, v.history) for v in got.values()} == {(UNKNOWN, None, ())}


def test_the_control_takes_one_of_the_fifty_places(root):
    cfg = ask_answer.settings(root)
    asks = {f"demo-{n}": 1 for n in range(1, 51)}
    with pytest.raises(ValueError, match="at most 49"):
        ask_answer.read(asks, cfg, receipts=False, http=Server())
    # An Ask that is the control itself takes no second place.
    del asks["demo-50"]
    rows = [bare(1, iri=f"https://seeds.local/item/{key}") for key in asks]
    got = ask_answer.read(asks | {"demo-control": 4}, cfg, receipts=False, http=Server(*rows))
    assert len(got) == 50 and {v.state for v in got.values()} == {UNANSWERED}
    assert got["demo-control"].history == (Choice("Yes", 3, control()["decision"]),)


@pytest.mark.parametrize("old, new", [
    ('attested_only = "urn:example:proof:1", ', ""),
    ('reader_scope = "urn:example:proof:2"', 'reader_scope = ""'),
    ("signed_revision = 3", 'signed_revision = "3"'),
    ("signed_revision = 3", "signed_revision = true"),
    (f'ask = "{CONTROL}"', 'ask = "demo-control"'),
    ('option = "Yes"', 'option = ""'),
    ("urn:quipu:attest:", "urn:example:"),
    ("control = {", "controls = {"),
])
def test_settings_without_evidence_or_a_control_read_nothing(monkeypatch, root, old, new):
    server = Server(decision())
    monkeypatch.setattr(ask_answer.read, "__kwdefaults__", {"http": server})
    assert SETTINGS.count(old) == 1
    (root / "answers.toml").write_text(SETTINGS.replace(old, new))
    got = ask_answer.for_item(item(), root)
    assert got.state == UNKNOWN and "settings are unreadable" in got.reason and server.calls == []


@pytest.mark.parametrize("body", [
    b'{"rows": [], "rows": [1]}', b'{"rows": [{"a": 1, "a": 1}]}', b'{"count": NaN}', b'{"count": 1.0}',
    b'{"count": 1e3}'])
def test_a_reply_body_is_strict_json(monkeypatch, body):
    monkeypatch.setattr(seeds_reader, "open_query", lambda request, timeout: io.BytesIO(body))
    with pytest.raises(ValueError):
        ask_answer._http("http://graph.test/ask", {}, 1)


def json_with(node, path, members):
    """`node` as JSON text with the member at `path` replaced by `members`, which may repeat a key."""
    if isinstance(node, list):
        return "[" + ",".join(json_with(v, path[1:], members) if i == path[0] else json.dumps(v)
                              for i, v in enumerate(node)) + "]"
    parts = []
    for key, value in node.items():
        if key != path[0]:
            parts.append((key, json.dumps(value)))
        elif len(path) > 1:
            parts.append((key, json_with(value, path[1:], members)))
        else:
            parts += [(k, json.dumps(v)) for k, v in members]
    return "{" + ",".join(f"{json.dumps(k)}:{v}" for k, v in parts) + "}"


def changed_members():
    """(name, column, text): each member the checks use, missing, twice, of another type and from elsewhere."""
    row, other = decision(), decision(2, iri="https://seeds.local/item/demo-2")
    members = [("manifest", (key,), wrong, other["manifest"][key] if elsewhere is None else elsewhere)
               for key, wrong, elsewhere in (
                   ("id", 5, None), ("revision", "1", 2), ("seed", 5, None), ("itemRevision", "12", 13),
                   ("actions", "choose", ["later"]), ("options", "Yes", ["A", "B"]))]
    for i, condition in enumerate(row["expect"]):
        members += [("expect", (i, "graph"), 5, "urn:example:elsewhere"), ("expect", (i, "p"), 5, "urn:example:p"),
                    ("expect", (i, "s"), 5, other["expect"][i]["s"]),
                    ("expect", (i, "o"), "12", {"kind": "int", "value": 9})]
        if condition["o"]:
            value = condition["o"]["value"]
            members += [("expect", (i, "o", "kind"), 5, "str"),
                        ("expect", (i, "o", "value"), str(value) if type(value) is int else 5,
                         value + 1 if type(value) is int else "urn:example:closed")]
    for column, path, wrong, elsewhere in members:
        key, value = path[-1], row[column]
        for step in path:
            value = value[step]
        for change, new in {"missing": [], "twice": [(key, value), (key, elsewhere)],
                            "twice, reversed": [(key, elsewhere), (key, value)], "twice the same": [(key, value)] * 2,
                            "wrong type": [(key, wrong)], "from elsewhere": [(key, elsewhere)]}.items():
            yield (column, *path, change), column, json_with(row[column], path, new)


def test_every_changed_member_of_the_signed_conditions_and_the_request_is_unknown(root):
    cases = list(changed_members())
    assert len(cases) == (6 + 5 * 4 + 3 * 2) * 6
    got = {name: one(root, Server(edited(**{column: changed}))).state for name, column, changed in cases}
    assert {name: state for name, state in got.items() if state != UNKNOWN} == {}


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
    full = {f"demo-{n}": 1 for n in range(1, 50)}
    rows = [bare(1, iri=f"https://seeds.local/item/{key}") for key in full]
    got = ask_answer.read(full, cfg, receipts=False, http=Server(*rows))
    assert {v.state for v in got.values()} == {UNANSWERED}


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
