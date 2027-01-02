"""Synthetic cross-graph evidence for ask_signed_answers_v1. No real id, signer or receipt.

Ported from the query's own contract, which keeps the cases beside the query text in
`fixtures/signed_answers/`. Both move together: a case changed here alone would test a
contract that nobody else holds.
"""
import hashlib
import json

R = "https://intigraph.github.io/rikuy/ns#"
A = "http://aegis.gastown.local/ontology/"
S = "https://schema.org/"
TYPE = "http://www.w3.org/1999/02/22-rdf-syntax-ns#type"
PROJECT, REQUESTS, ANSWERS = "https://example.test/project", "https://example.test/requests", "https://example.test/answers"
PREFIX = "https://seeds.local/item/"
OPEN = S + "PotentialActionStatus"
OPERATOR = "urn:fixture:operator"
SIGNERS = ("fixture-signer", "fixture-retired")


class Iri(str):
    pass


quads, want = [], {}


def q(graph, s, p, o):
    quads.append((graph, s, p, o))


def case(name, state, reason=None, rev=3, also=None, status="PotentialActionStatus"):
    want[PREFIX + name] = (state, reason)
    q(PROJECT, PREFIX + name, S + "actionStatus", Iri(S + status))
    q(PROJECT, PREFIX + name, S + "version", rev)
    if also:
        q(PROJECT, PREFIX + name, S + "version", also)


def request(name, item_revision, n=1, seed=None, manifest=True, inner=None, actions=("choose", "later", "comment")):
    rid = "urn:fixture:request:" + name
    if manifest:
        q(REQUESTS, f"{rid}#revision-{n}", R + "requestManifest", json.dumps(dict(
            id=inner or rid, revision=n, seed=PREFIX + (seed or name), itemRevision=item_revision, title="Synthetic?",
            options=["Yes", "No"], actions=list(actions), expiresAt=1893459600), separators=(",", ":")))


def decide(name, signed, n=1, option="Yes", action="choose", signer="fixture-signer", actor="urn:fixture:operator",
           bound=None, attested=1, graph=ANSWERS, attest_graph=ANSWERS, expect_request=None, open_status=OPEN,
           at=1893456000, kind="Decision", receipt="urn:quipu:attest:"):
    rid = "urn:fixture:request:" + name
    digest = hashlib.sha256(repr((name, signed, n, option, action, signer, actor, bound, graph, at)).encode()).hexdigest()
    d = "urn:rikuy:operation:" + digest
    if kind:
        q(graph, d, TYPE, Iri(R + kind))
    q(graph, d, R + "request", Iri(rid)); q(graph, d, R + "revision", n)
    q(graph, d, R + "seed", Iri(PREFIX + name))
    if action is not None:
        q(graph, d, R + "action", action)
    if option is not None:
        q(graph, d, R + "optionLabel", option)
    item = PREFIX + (bound or name)
    expect = [dict(graph=REQUESTS, s=rid, p=R + "currentRevision", o=dict(kind="int", value=expect_request or n)),
              dict(graph=ANSWERS, s=f"{rid}#revision-{n}", p=R + "decided", o=None),
              dict(graph=PROJECT, s=item, p=S + "version", o=dict(kind="int", value=signed)),
              dict(graph=PROJECT, s=item, p=S + "actionStatus", o=dict(kind="iri", value=open_status)),
              dict(graph=ANSWERS, s=d, p=TYPE, o=None)]
    for i in range(attested):
        w = receipt + hashlib.sha256((digest + str(i)).encode()).hexdigest()
        q(graph, d, A + "attestedBy", Iri(w)); q(graph, w, TYPE, Iri(A + "AttestedWrite"))
        q(graph, w, A + "attestSigner", signer); q(graph, w, A + "attestActor", actor)
        q(graph, w, A + "attestGraph", attest_graph); q(graph, w, A + "attestRecordedAt", at)
        q(graph, w, A + "attestExpect", json.dumps(expect, separators=(",", ":")))


def simple(name, state, reason=None, rev=3, signed=3, **kw):
    case(name, state, reason, rev)
    request(name, signed)
    decide(name, signed, **kw)


case("no-request", "unanswered")
case("waiting", "unanswered"); request("waiting", 3)
simple("answered", "answered")
simple("retired-key", "answered", signer="fixture-retired")
simple("comment-only", "unanswered", kind="Comment", action="comment", option=None)
simple("later", "unanswered", "later", action="later", option=None)
simple("edited", "unanswered", rev=4)
case("closed", "unanswered", rev=4, status="CompletedActionStatus"); request("closed", 3); decide("closed", 3)
case("asked-again", "answered", rev=4)
request("asked-again", 3); decide("asked-again", 3, option="No")
request("asked-again", 4, 2); decide("asked-again", 4, 2)
case("later-then-yes", "answered")
request("later-then-yes", 3); decide("later-then-yes", 3, action="later", option=None)
request("later-then-yes", 3, 2); decide("later-then-yes", 3, 2, at=1893456060)
case("yes-then-later", "unknown", "conflicting")
request("yes-then-later", 3); decide("yes-then-later", 3)
request("yes-then-later", 3, 2); decide("yes-then-later", 3, 2, action="later", option=None, at=1893456060)
for name, option, later in (("conflict", "No", 60), ("conflict-reversed", "No", -60), ("duplicate", "Yes", 0)):
    case(name, "unknown", "conflicting")
    request(name, 3); decide(name, 3)
    request(name, 3, 2); decide(name, 3, 2, option=option, at=1893456000 + later)
simple("two-attestations", "unknown", "conflicting", attested=2)
simple("later-two-attestations", "unknown", "conflicting", action="later", option=None, attested=2)
# A record that points at the Ask counts, whatever its type. Only an ordinary Comment does not.
simple("untyped", "unknown", "malformed", kind=None)
simple("other-type", "unknown", "malformed", kind="Note")
simple("comment-that-chooses", "unknown", "malformed", kind="Comment")
simple("comment-with-option", "unknown", "malformed", kind="Comment", action="comment")
simple("comment-that-defers", "unknown", "malformed", kind="Comment", action="later", option=None)
simple("comment-without-action", "unknown", "malformed", kind="Comment", action=None, option=None)
simple("comment-with-number", "unknown", "malformed", kind="Comment", action=5, option=None)
simple("untyped-comment", "unknown", "malformed", kind=None, action="comment", option=None)
simple("comment-and-decision", "unknown", "undeclared_action", kind="Comment", action="comment", option=None)
q(ANSWERS, next(s for g, s, p, o in quads if p == R + "seed" and o == PREFIX + "comment-and-decision"), TYPE, Iri(R + "Decision"))
case("second-untyped", "unknown", "malformed")
request("second-untyped", 3); decide("second-untyped", 3)
request("second-untyped", 3, 2); decide("second-untyped", 3, 2, option="No", kind=None, at=1893456060)
for name, state in (("answered-with-comments", "answered"), ("waiting-with-comments", "unanswered")):
    case(name, state)
    request(name, 3)
    if state == "answered":
        decide(name, 3)
    for i in range(3):
        decide(name, 3, kind="Comment", action="comment", option=None, at=1893456000 + i)
case("bare-decision", "unknown", "not_attested")
bare = "urn:rikuy:operation:" + "0" * 64
q(ANSWERS, bare, TYPE, Iri(R + "Decision"))
q(ANSWERS, bare, R + "seed", Iri(PREFIX + "bare-decision"))
simple("partial-second", "unknown", "conflicting", attested=2)
quads.pop()  # Drop only the second attestation's expect condition.
simple("partial-only", "unknown", "malformed")
quads.pop()
simple("foreign-receipt", "unknown", "malformed", receipt="urn:fixture:receipt:")
simple("unattested", "unknown", "not_attested", attested=0)
simple("wrong-signer", "unknown", "not_authorized", signer="other-signer")
simple("wrong-actor", "unknown", "not_authorized", actor="urn:fixture:other")
simple("wrong-attest-graph", "unknown", "not_authorized", attest_graph=REQUESTS)
simple("other-ask", "unknown", "wrong_ask", bound="answered")
simple("not-open", "unknown", "wrong_ask", open_status=S + "CompletedActionStatus")
simple("other-request-revision", "unknown", "wrong_request", expect_request=2)
simple("undeclared-option", "unknown", "undeclared_option", option="Maybe")
simple("no-option", "unknown", "undeclared_option", option=None)
simple("lookalike-graph", "unanswered", graph=REQUESTS)
simple("signed-ahead", "unknown", "revision_moved", signed=5)
case("no-manifest", "unknown", "malformed"); request("no-manifest", 3, manifest=False); decide("no-manifest", 3)
case("manifest-other-revision", "unknown", "wrong_ask"); request("manifest-other-revision", 2); decide("manifest-other-revision", 3)
case("manifest-other-ask", "unknown", "wrong_ask"); request("manifest-other-ask", 3, seed="answered"); decide("manifest-other-ask", 3)
case("two-revisions", "unknown", "revision_ambiguous", also=5); request("two-revisions", 3); decide("two-revisions", 3)
case("manifest-other-request", "unknown", "wrong_request"); request("manifest-other-request", 3, inner="urn:fixture:request:x"); decide("manifest-other-request", 3)
case("later-not-offered", "unknown", "undeclared_action"); request("later-not-offered", 3, actions=("choose",)); decide("later-not-offered", 3, action="later", option=None)
want[PREFIX + "missing"] = ("unknown", "not_covered")
# The control is a known signed choice that is now history: signed at 3, and the Ask is at 4.
_CONTROL = next(s for g, s, p, o in quads if p == R + "seed" and o == PREFIX + "closed")
CONTROL = dict(ask=PREFIX + "closed", option="Yes", signed_revision=3, attestation=next(
    str(o) for g, s, p, o in quads if s == _CONTROL and p == A + "attestedBy"))
SEEN = {s: o for g, s, p, o in quads if g == PROJECT and p == S + "version"}


def extra(build):
    """Quads that `build` adds, kept out of the shared cases."""
    start, before = len(quads), dict(want)
    build()
    new = quads[start:]
    del quads[start:]
    want.clear()
    want.update(before)
    return new


# Each fact the query reads, by its column: graph, start of the subject, predicate, and a value from elsewhere.
FACTS = dict(
    ask_revision=(PROJECT, PREFIX, S + "version", 4),
    manifest=(REQUESTS, "urn:fixture:request:", R + "requestManifest", None),
    decision_type=(ANSWERS, "urn:rikuy:", TYPE, Iri(R + "Comment")),
    seed=(ANSWERS, "urn:rikuy:", R + "seed", Iri(PREFIX + "waiting")),
    request=(ANSWERS, "urn:rikuy:", R + "request", Iri("urn:fixture:request:answered")),
    request_revision=(ANSWERS, "urn:rikuy:", R + "revision", 2),
    action=(ANSWERS, "urn:rikuy:", R + "action", "later"),
    option=(ANSWERS, "urn:rikuy:", R + "optionLabel", "No"),
    attestation=(ANSWERS, "urn:rikuy:", A + "attestedBy", None),
    attestation_type=(ANSWERS, "urn:quipu:", TYPE, Iri(R + "Decision")),
    signer=(ANSWERS, "urn:quipu:", A + "attestSigner", "fixture-retired"),
    actor=(ANSWERS, "urn:quipu:", A + "attestActor", "urn:fixture:other"),
    attest_graph=(ANSWERS, "urn:quipu:", A + "attestGraph", REQUESTS),
    recorded_at=(ANSWERS, "urn:quipu:", A + "attestRecordedAt", 1893456060),
    expect=(ANSWERS, "urn:quipu:", A + "attestExpect", None))


def changed_facts():
    """One answered Ask per (fact, change), and the quads of all of them. Each Ask is at revision 3."""
    asks = {}
    source = {s: o for g, s, p, o in quads if p == R + "seed"}
    decision = next(s for s, o in source.items() if o == PREFIX + "answered")
    link = next(o for g, s, p, o in quads if s == decision and p == A + "attestedBy")
    elsewhere = dict(attestation=link,
                     manifest=next(o for g, s, p, o in quads if s == "urn:fixture:request:answered#revision-1"),
                     expect=next(o for g, s, p, o in quads if s == link and p == A + "attestExpect"))

    def build():
        for fact, (graph, subject, predicate, other) in FACTS.items():
            other = elsewhere.get(fact, other)
            for change in ("missing", "twice", "wrong type", "from elsewhere", "IRI as text", "text as IRI"):
                name = f"{fact}-{change}".replace(" ", "-")
                start = len(quads)
                simple(name, "answered")
                at, = [n for n in range(start, len(quads)) if quads[n][0] == graph and quads[n][2] == predicate
                       and quads[n][1].startswith(subject)]
                value = quads[at][3]
                text_iri = not isinstance(value, Iri) and str(value).startswith(("urn:", "https:"))
                if (change == "IRI as text" and not isinstance(value, Iri)
                        or change == "text as IRI" and not text_iri):
                    del quads[start:]
                    continue
                new = {"missing": [], "twice": [value, other], "from elsewhere": [other], "IRI as text": [str(value)],
                       "text as IRI": [Iri(value)],
                       "wrong type": [str(value) if isinstance(value, int) else 5]}[change]
                request(name, 3, 2)  # so that request revision 2 exists too
                quads[at:at + 1] = [quads[at][:3] + (v,) for v in new]
                asks[PREFIX + name] = (fact, change)
    return extra(build), asks


def nquads(graph=None, source=None):
    def term(o):
        if isinstance(o, Iri):
            return f"<{o}>"
        return f'"{o}"^^<http://www.w3.org/2001/XMLSchema#integer>' if isinstance(o, int) else json.dumps(o)
    return "".join(f"<{s}> <{p}> {term(o)}" + (f" <{g}>" if graph is None else "") + " .\n"
                   for g, s, p, o in (quads if source is None else source) if graph in (None, g))
