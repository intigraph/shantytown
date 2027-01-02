"""Whether an Ask has a current signed answer, kept apart from its status.

A signed answer counts from the moment it is recorded, while the item's status
moves later or not at all. Reading status as the answer hid a decision that
already stood. The reverse is as wrong: an answer closes nothing and proves
nothing was carried out, so this module never reports either.

The graph read is one shared stored query, `ask_signed_answers_v1`, owned
outside st. st loads its definition from a configured file and holds no copy: a
second query could disagree with the brief and the tracker about the same Ask.
Returned rows cannot vouch for themselves, so signer, actor and graphs are
compared with a deployment settings file. Without one the feature is off.

The query also returns records that are no signed decision, so that they can read
as unknown instead of staying invisible. The checks are those of the query's own
contract; one that is left out here turns such a record into an answer.
"""
from __future__ import annotations

from dataclasses import asdict, dataclass
import json
from pathlib import Path
import re
import time
import tomllib
from urllib.parse import quote, urlencode
from urllib.request import Request

from .seeds_plate import SCHEMA, SEEDS

ANSWERED, UNANSWERED, UNKNOWN = "answered", "unanswered", "unknown"
SETTING = "SHANTY_SIGNED_ANSWERS"
QUERY = "ask_signed_answers_v1"
RIKUY = "https://intigraph.github.io/rikuy/ns#"
TYPE = "http://www.w3.org/1999/02/22-rdf-syntax-ns#type"
MAX_ASKS = 50               # places in one call; the control Ask takes one
MAX_ROWS = 501              # the query's own LIMIT: reaching it means cut short
MAX_BYTES = 8 * 1024 * 1024
SECONDS = 5.0               # for all requests behind one answer
_DECISION = re.compile(r"urn:rikuy:operation:[0-9a-f]{64}")
_RECEIPT = re.compile(r"urn:quipu:attest:([0-9a-f]{64})")
_IRI = re.compile(r'[A-Za-z][A-Za-z0-9+.-]*:[^\s<>"{}|^`\\]+')
_INTS = {"ask_revision", "request_revision", "recorded_at"}
_PINNED: set = set()        # settings whose answers graph this process has checked


class Unproven(ValueError):
    """Evidence that does not add up. The message is safe to show."""


@dataclass(frozen=True)
class Control:
    """An Ask whose signed choice is known. A reply without it did not read the answers."""
    ask: str
    option: str
    revision: int
    attestation: str


@dataclass(frozen=True)
class Settings:
    endpoint: str
    template: str
    defaults: tuple          # ((name, value), ...) for the optional parameters
    project: str
    requests: str
    answers: str
    open_status: str
    admitted: tuple          # ((signer, actor), ...); a retired key stays listed
    answers_g: int
    answers_creation: tuple  # (actor, timestamp)
    control: Control
    evidence: tuple          # the operator's two proofs, which no reply can show
    attested_type: str


@dataclass(frozen=True)
class Choice:
    option: str | None       # None for "later"
    revision: int            # the ASK revision that was signed
    decision: str


@dataclass(frozen=True)
class Answer:
    state: str
    revision: int | None = None
    reason: str | None = None
    choice: Choice | None = None
    history: tuple = ()      # replies that are not the current answer


@dataclass(frozen=True)
class _Signed:
    choice: Choice
    ask: str
    request: str
    request_revision: int
    recorded_at: int
    nonce: str
    signer: str
    actor: str


def _refuse(value):
    raise ValueError("not strict JSON")


def _members(pairs):
    found = dict(pairs)
    return found if len(found) == len(pairs) else _refuse(pairs)


def _parse(text):
    """Strict JSON. json.loads keeps the last of two equal keys without a word, which
    would hide evidence that contradicts itself."""
    return json.loads(text, object_pairs_hook=_members, parse_constant=_refuse, parse_float=_refuse)


def settings(root) -> Settings | None:
    """The deployment's trust settings, or None when it declares none.

    Read from the deployment file only. A stray shell variable must not be able
    to name another signer.
    """
    from .config import load_or_default
    from .deployment_values import ontology_base
    path = load_or_default(root)[0].env.get(SETTING) if root is not None else None
    if not path:
        return None
    path = Path(path).expanduser()
    data = tomllib.loads(path.read_text(encoding="utf-8"))
    definition = _parse((path.parent / data["definition"]).read_text(encoding="utf-8"))
    if definition["name"] != QUERY:
        raise ValueError("wrong query definition")
    control = data["control"]
    result = Settings(
        endpoint=data["endpoint"].rstrip("/"), template=definition["template"],
        defaults=tuple((p["name"], p["default"]) for p in definition["params"]
                       if not p.get("required")),
        project=data["project"], requests=data["requests"], answers=data["answers"],
        open_status=data["open_status"],
        admitted=tuple((pair["signer"], pair["actor"]) for pair in data["admitted"]),
        answers_g=data["answers_g"],
        answers_creation=(data["answers_creation"]["actor"], data["answers_creation"]["timestamp"]),
        control=Control(control["ask"], control["option"], control["signed_revision"],
                        control["attestation"]),
        evidence=(data["evidence"]["attested_only"], data["evidence"]["reader_scope"]),
        attested_type=ontology_base(root) + "AttestedWrite")
    names = (result.endpoint, result.project, result.requests, result.answers, result.open_status,
             result.control.ask)
    if (not all(isinstance(v, str) and _IRI.fullmatch(v) for v in names)
            or not result.endpoint.startswith(("http://", "https://"))
            or type(result.answers_g) is not int or not result.admitted
            or not _revision(result.control.revision)
            or not _RECEIPT.fullmatch(result.control.attestation)
            or not all(isinstance(v, str) and v for v in
                       (*result.answers_creation, *result.evidence, result.control.option,
                        *(v for pair in result.admitted for v in pair)))):
        raise ValueError("incomplete signed-answer settings")
    return result


def _http(url, body, timeout):
    from .quipu_provenance import headers
    from .seeds_reader import open_query      # refuses redirects
    data = None if body is None else json.dumps(body).encode()
    request = Request(url, data=data, headers={**headers(), "Content-Type": "application/json"})
    with open_query(request, timeout=timeout) as response:
        raw = response.read(MAX_BYTES + 1)
    if len(raw) > MAX_BYTES:
        raise Unproven("the answer read was too large")
    return _parse(raw)


def _render(template, params):
    return re.sub(r"\{(\w+)\}", lambda m: params.get(m[1], m[0]), template)


def _count(count, found):
    return type(count) is int and isinstance(found, list) and count == len(found)


def _check_graph(cfg, http, left):
    # The server gives no rows and no error for a graph it does not know, so a
    # wrong or missing answers graph would look exactly like "unanswered".
    if cfg in _PINNED:
        return
    got = http(f"{cfg.endpoint}/graphs?{urlencode({'graph': cfg.answers})}", None, left())
    graphs, (actor, timestamp) = got["graphs"], cfg.answers_creation
    if (not _count(got["count"], graphs) or len(graphs) != 1 or graphs[0]["iri"] != cfg.answers
            or graphs[0]["class"] != "committed"
            or type(graphs[0]["g"]) is not int or graphs[0]["g"] != cfg.answers_g
            or graphs[0]["creation"] != {"actor": actor, "timestamp": timestamp}):
        raise Unproven("the answers graph is not the admitted one")
    _PINNED.add(cfg)


def _rows(cfg, asks, http, left):
    params = {"project": cfg.project, "requests": cfg.requests, "answers": cfg.answers,
              **{f"ask{n}": ask for n, ask in enumerate(asks, 1)}}
    got = http(cfg.endpoint + "/ask", {"name": QUERY, "params": params}, left())
    rows = got["rows"]
    if got.get("error") or got["query"] != QUERY or got["sparql"] != _render(cfg.template, dict(cfg.defaults) | params):
        raise Unproven("the server ran a different query")
    if (got["truncated"] is not False or not _count(got["count"], rows) or len(rows) >= MAX_ROWS
            or any(row["ask"] not in asks for row in rows)):
        raise Unproven("the answer read was incomplete")
    return rows


def _revision(value):
    return type(value) is int and value > 0


def _check_types(row):
    """Every column has its type. A row holds a whole decision or no part of one."""
    if (not all(type(v) is int if k in _INTS else isinstance(v, str) for k, v in row.items())
            or "decision" not in row and set(row) != {"ask", "ask_revision"}):
        raise Unproven("the answer read is malformed")


def _condition(expect, graph, subject, predicate):
    """What the signature expected there; None where it expected nothing to exist."""
    found = [c["o"] for c in expect if (c["graph"], c["s"], c["p"]) == (graph, subject, predicate)]
    if len(found) != 1:
        raise Unproven("a decision does not bind this Ask")
    return found[0]


def _is_int(term, value=None):
    """`term` is an integer term, and this one where a value is given. True equals 1 and is none."""
    return (isinstance(term, dict) and set(term) == {"kind", "value"} and term["kind"] == "int"
            and type(term["value"]) is int and value in (None, term["value"]))


def _offered(values):
    # On a plain text `in` would find a part of it: "Yes" does not offer "Y".
    if not isinstance(values, list) or not values or not all(isinstance(v, str) for v in values):
        raise Unproven("the request does not list its choices")
    return values


def _signed(cfg, ask, current, row) -> _Signed:
    """One decision, checked against the settings and its own signed conditions."""
    receipt = _RECEIPT.fullmatch(row.get("attestation", ""))
    if not receipt or not _DECISION.fullmatch(row["decision"]):
        raise Unproven("a decision has no valid receipt")
    if ((row.get("decision_type"), row.get("attestation_type"), row.get("seed"))
            != (RIKUY + "Decision", cfg.attested_type, ask)):
        raise Unproven("a record that points at this Ask is not a signed decision")
    if (row["signer"], row["actor"]) not in cfg.admitted or row["attest_graph"] != cfg.answers:
        raise Unproven("a decision is not from an admitted signer")
    expect, manifest = _parse(row["expect"]), _parse(row["manifest"])
    request, revision = row["request"], row["request_revision"]
    # These two name the decision that was signed. Without them the conditions of
    # one decision would carry another.
    if (_condition(expect, cfg.answers, row["decision"], TYPE) is not None
            or _condition(expect, cfg.answers, f"{request}#revision-{revision}",
                          RIKUY + "decided") is not None):
        raise Unproven("the signature is for another decision")
    # The request numbers its own revisions. Request 1 can carry version 12 of
    # an Ask, so only the signed version condition names the Ask revision.
    version = _condition(expect, cfg.project, ask, SCHEMA + "version")
    if (not _is_int(version) or not _revision(version["value"])
            or _condition(expect, cfg.project, ask, SCHEMA + "actionStatus")
            != {"kind": "iri", "value": cfg.open_status}
            or not _is_int(_condition(expect, cfg.requests, request, RIKUY + "currentRevision"), revision)
            or type(manifest["revision"]) is not int or type(manifest["itemRevision"]) is not int
            or (manifest["id"], manifest["revision"], manifest["seed"], manifest["itemRevision"])
            != (request, revision, ask, version["value"])):
        raise Unproven("a decision does not bind this Ask")
    signed = version["value"]
    if signed > current:
        raise Unproven("a decision names a newer revision than this read")
    action, option = row["action"], row.get("option")
    actions, options = _offered(manifest["actions"]), _offered(manifest["options"])
    if (action not in ("choose", "later") or action not in actions
            or (option not in options if action == "choose" else option is not None)):
        raise Unproven("a decision does not name an offered choice")
    return _Signed(Choice(option, signed, row["decision"]), ask, request, revision,
                   row["recorded_at"], receipt[1], row["signer"], row["actor"])


def _classify(cfg, ask, seen, rows) -> tuple[Answer, _Signed | None]:
    """`seen` is the revision st read for the item itself."""
    rows = [row for row in rows if row["ask"] == ask]
    if not rows:
        raise Unproven("the read did not cover this Ask")
    for row in rows:
        _check_types(row)
    current = rows[0]["ask_revision"]
    if not _revision(current) or any(row["ask_revision"] != current for row in rows):
        raise Unproven("the Ask has no single current revision")
    if type(seen) is not int or seen != current:
        raise Unproven("the Ask changed between reads")
    if len(rows) == 1 and "decision" not in rows[0]:
        return Answer(UNANSWERED, current), None
    # An unproven decision is neither an answer nor proof that there is none, so
    # one refuses the whole Ask and never appears as history.
    signed = [_signed(cfg, ask, current, row) for row in rows]
    if len({s.choice.decision for s in signed}) != len(signed):
        raise Unproven("a decision has more than one receipt")
    signed.sort(key=lambda s: (s.choice.revision, s.recorded_at, s.choice.decision))
    now = [s for s in signed if s.choice.revision == current]
    chosen = [s for s in now if s.choice.option is not None]
    if len(chosen) > 1:
        raise Unproven("more than one choice on the current revision")
    if chosen and any(s.recorded_at >= chosen[0].recorded_at for s in now if s is not chosen[0]):
        raise Unproven('"later" was recorded after the choice')
    history = tuple(s.choice for s in signed if s not in chosen)
    if chosen:
        return Answer(ANSWERED, current, choice=chosen[0].choice, history=history), chosen[0]
    return Answer(UNANSWERED, current, "later" if now else None, history=history), None


def _check_control(cfg, rows):
    """An answers graph that this reader may not see gives rows without decisions and no
    error, so a choice that is known to exist must be there and pass every check."""
    known = cfg.control
    try:
        mine = [row for row in rows if row["ask"] == known.ask]
        answer, _ = _classify(cfg, known.ask, mine[0]["ask_revision"], mine)
        decision, = (row["decision"] for row in mine if row.get("attestation") == known.attestation)
        found = Choice(known.option, known.revision, decision) in (answer.choice, *answer.history)
    except Exception:
        found = False
    if not found:
        raise Unproven("the control choice is not in this read")


def _check_receipt(cfg, signed, http, left):
    got = http(cfg.endpoint + "/attest/receipt", {"nonce": signed.nonce}, left())
    if got["found"] is not True or got["verified"] is not True:
        raise Unproven("the receipt did not verify")
    challenge = got["receipt"]["challenge"]
    if ((challenge["nonce"], challenge["actor"], challenge["proposal"]["signer"],
         challenge["proposal"]["graph"]) != (signed.nonce, signed.actor, signed.signer, cfg.answers)):
        raise Unproven("the receipt names another signer")
    # expect does not hold the option, so only the receipt can show which one was signed.
    # The others must repeat the row: a receipt that verifies but names another request or
    # Ask does not vouch for this answer.
    for predicate, kind, value in (
            (TYPE, "iri", RIKUY + "Decision"), (RIKUY + "seed", "iri", signed.ask),
            (RIKUY + "request", "iri", signed.request),
            (RIKUY + "revision", "int", signed.request_revision),
            (RIKUY + "action", "str", "choose"), (RIKUY + "optionLabel", "str", signed.choice.option)):
        found = [d["o"] for d in challenge["proposal"]["datums"]
                 if (d["s"], d["p"]) == (signed.choice.decision, predicate)]
        # The type of the value as well: True and 1.0 equal the revision 1.
        if found != [{"kind": kind, "value": value}] or type(found[0]["value"]) is not type(value):
            raise Unproven("the receipt is for another answer")


def _unknown(exc) -> Answer:
    # Other errors show their type only: a server reply may carry private text.
    return Answer(UNKNOWN, reason=str(exc) if isinstance(exc, Unproven)
                  else f"answer read failed ({type(exc).__name__})")


def read(asks: dict, cfg: Settings, *, receipts: bool, http=_http) -> dict[str, Answer]:
    """Answers for Ask IDs mapped to the revisions st read for them.

    One read serves up to MAX_ASKS with the control; one per Ask would not scale to a list.
    `receipts` also re-verifies each answer's signature, for single-item views.
    """
    if not asks:
        return {}
    iris = {item_id: SEEDS + "item/" + quote(item_id, safe="") for item_id in asks}
    places = tuple(dict.fromkeys((*iris.values(), cfg.control.ask)))
    if len(places) > MAX_ASKS:
        raise ValueError(f"at most {MAX_ASKS - 1} Asks beside the control in one answer read")
    end = time.monotonic() + SECONDS

    def left():
        remaining = end - time.monotonic()
        if remaining <= 0:
            raise TimeoutError
        return remaining

    try:
        _check_graph(cfg, http, left)
        rows = _rows(cfg, places, http, left)
        _check_control(cfg, rows)
    except Exception as exc:
        return dict.fromkeys(asks, _unknown(exc))
    result = {}
    for item_id, seen in asks.items():
        try:
            answer, signed = _classify(cfg, iris[item_id], seen, rows)
            if signed and receipts:
                _check_receipt(cfg, signed, http, left)
        except Exception as exc:
            answer = _unknown(exc)
        result[item_id] = answer
    return result


def for_item(item, root) -> Answer | None:
    """One Ask's answer, or None where the deployment has not turned this on."""
    try:
        cfg = settings(root)
    except Exception as exc:
        return Answer(UNKNOWN, reason=f"signed-answer settings are unreadable ({type(exc).__name__})")
    if cfg is None:
        return None
    return read({item.id: item.revision}, cfg, receipts=True)[item.id]


def fields(answer: Answer) -> dict:
    """The JSON shape, beside the item's own fields. Signer, actor and receipt contents stay out of it."""
    return asdict(answer) | {"history": [asdict(choice) for choice in answer.history]}


def _said(choice: Choice) -> str:
    option = " ".join((choice.option or "later").split())   # one line, whatever the card held
    return f"{option} (signed at revision {choice.revision}; record: {choice.decision})"


def lines(answer: Answer) -> list[str]:
    if answer.state == ANSWERED:
        text = _said(answer.choice)
    elif answer.state == UNANSWERED:
        text = (f"none at the current revision {answer.revision}"
                + (f" ({answer.reason})" if answer.reason else ""))
    else:
        text = f"UNKNOWN ({answer.reason}); this is not an unanswered Ask"
    return ["signed answer: " + text,
            *("  history, not the current answer: " + _said(choice) for choice in answer.history)]
