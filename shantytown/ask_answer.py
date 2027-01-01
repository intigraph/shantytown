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
MAX_ASKS = 50
MAX_ROWS = 501              # the query's own LIMIT: reaching it means cut short
MAX_BYTES = 8 * 1024 * 1024
SECONDS = 5.0               # for all requests behind one answer
_DECISION = re.compile(r"urn:rikuy:operation:[0-9a-f]{64}")
_RECEIPT = re.compile(r"urn:quipu:attest:([0-9a-f]{64})")
_IRI = re.compile(r'[A-Za-z][A-Za-z0-9+.-]*:[^\s<>"{}|^`\\]+')
_PINNED: set = set()        # settings whose answers graph this process has checked


class Unproven(ValueError):
    """Evidence that does not add up. The message is safe to show."""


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
    recorded_at: int
    nonce: str
    signer: str
    actor: str


def settings(root) -> Settings | None:
    """The deployment's trust settings, or None when it declares none.

    Read from the deployment file only. A stray shell variable must not be able
    to name another signer.
    """
    from .config import load_or_default
    path = load_or_default(root)[0].env.get(SETTING) if root is not None else None
    if not path:
        return None
    path = Path(path).expanduser()
    data = tomllib.loads(path.read_text(encoding="utf-8"))
    definition = json.loads((path.parent / data["definition"]).read_text(encoding="utf-8"))
    if definition["name"] != QUERY:
        raise ValueError("wrong query definition")
    result = Settings(
        endpoint=data["endpoint"].rstrip("/"), template=definition["template"],
        defaults=tuple((p["name"], p["default"]) for p in definition["params"]
                       if not p.get("required")),
        project=data["project"], requests=data["requests"], answers=data["answers"],
        open_status=data["open_status"],
        admitted=tuple((pair["signer"], pair["actor"]) for pair in data["admitted"]),
        answers_g=data["answers_g"],
        answers_creation=(data["answers_creation"]["actor"], data["answers_creation"]["timestamp"]))
    names = (result.endpoint, result.project, result.requests, result.answers, result.open_status)
    if (not all(isinstance(v, str) and _IRI.fullmatch(v) for v in names)
            or not result.endpoint.startswith(("http://", "https://"))
            or type(result.answers_g) is not int or not result.admitted
            or not all(isinstance(v, str) and v for v in
                       (*result.answers_creation, *(v for pair in result.admitted for v in pair)))):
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
    return json.loads(raw)


def _render(template, params):
    return re.sub(r"\{(\w+)\}", lambda m: params.get(m[1], m[0]), template)


def _check_graph(cfg, http, left):
    # The server gives no rows and no error for a graph it does not know, so a
    # wrong or missing answers graph would look exactly like "unanswered".
    if cfg in _PINNED:
        return
    got = http(f"{cfg.endpoint}/graphs?{urlencode({'graph': cfg.answers})}", None, left())
    graphs = got["graphs"]
    if (got["count"] != 1 or len(graphs) != 1 or graphs[0]["iri"] != cfg.answers
            or graphs[0]["class"] != "committed" or graphs[0]["g"] != cfg.answers_g
            or (graphs[0]["creation"]["actor"], graphs[0]["creation"]["timestamp"])
            != cfg.answers_creation):
        raise Unproven("the answers graph is not the admitted one")
    _PINNED.add(cfg)


def _rows(cfg, asks, http, left):
    params = {"project": cfg.project, "requests": cfg.requests, "answers": cfg.answers,
              **{f"ask{n}": ask for n, ask in enumerate(asks, 1)}}
    got = http(cfg.endpoint + "/ask", {"name": QUERY, "params": params}, left())
    rows = got["rows"]
    if got["query"] != QUERY or got["sparql"] != _render(cfg.template, dict(cfg.defaults) | params):
        raise Unproven("the server ran a different query")
    if (got["truncated"] is not False or got["count"] != len(rows) or len(rows) >= MAX_ROWS
            or any(row["ask"] not in asks for row in rows)):
        raise Unproven("the answer read was incomplete")
    return rows


def _revision(value):
    return type(value) is int and value > 0


def _condition(expect, graph, subject, predicate, kind):
    found = [c for c in expect if (c["s"], c["p"]) == (subject, predicate)]
    if len(found) != 1 or found[0]["graph"] != graph or (found[0]["o"] or {}).get("kind") != kind:
        raise Unproven("a decision does not bind this Ask")
    return found[0]["o"]["value"]


def _signed(cfg, ask, current, row) -> _Signed:
    """One decision, checked against the settings and its own signed conditions."""
    receipt = _RECEIPT.fullmatch(row.get("attestation", ""))
    if not receipt or not _DECISION.fullmatch(row["decision"]):
        raise Unproven("a decision has no valid receipt")
    if ((row["signer"], row["actor"]) not in cfg.admitted or row["attest_graph"] != cfg.answers
            or type(row["recorded_at"]) is not int):
        raise Unproven("a decision is not from an admitted signer")
    expect, manifest = json.loads(row["expect"]), json.loads(row["manifest"])
    # The request numbers its own revisions. Request 1 can carry version 12 of
    # an Ask, so only the signed version condition names the Ask revision.
    signed = _condition(expect, cfg.project, ask, SCHEMA + "version", "int")
    if (_condition(expect, cfg.project, ask, SCHEMA + "actionStatus", "iri") != cfg.open_status
            or _condition(expect, cfg.requests, row["request"], RIKUY + "currentRevision", "int")
            != row["request_revision"]
            or (manifest["id"], manifest["revision"], manifest["seed"], manifest["itemRevision"])
            != (row["request"], row["request_revision"], ask, signed)
            or not _revision(signed)):
        raise Unproven("a decision does not bind this Ask")
    if signed > current:
        raise Unproven("a decision names a newer revision than this read")
    action, option = row["action"], row.get("option")
    if (action not in ("choose", "later") or action not in manifest["actions"]
            or (option not in manifest["options"] if action == "choose" else option is not None)):
        raise Unproven("a decision does not name an offered choice")
    return _Signed(Choice(option, signed, row["decision"]), row["recorded_at"], receipt[1],
                   row["signer"], row["actor"])


def _classify(cfg, ask, seen, rows) -> tuple[Answer, _Signed | None]:
    """`seen` is the revision st read for the item itself."""
    rows = list({json.dumps(row, sort_keys=True): row for row in rows if row["ask"] == ask}.values())
    if not rows:
        raise Unproven("the read did not cover this Ask")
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


def _check_receipt(cfg, signed, http, left):
    got = http(cfg.endpoint + "/attest/receipt", {"nonce": signed.nonce}, left())
    if got["found"] is not True or got["verified"] is not True:
        raise Unproven("the receipt did not verify")
    challenge = got["receipt"]["challenge"]
    if ((challenge["nonce"], challenge["actor"], challenge["proposal"]["signer"],
         challenge["proposal"]["graph"]) != (signed.nonce, signed.actor, signed.signer, cfg.answers)):
        raise Unproven("the receipt names another signer")


def _unknown(exc) -> Answer:
    # Other errors show their type only: a server reply may carry private text.
    return Answer(UNKNOWN, reason=str(exc) if isinstance(exc, Unproven)
                  else f"answer read failed ({type(exc).__name__})")


def read(asks: dict, cfg: Settings, *, receipts: bool, http=_http) -> dict[str, Answer]:
    """Answers for Ask IDs mapped to the revisions st read for them.

    One read serves up to MAX_ASKS; one read per Ask would not scale to a list.
    `receipts` also re-verifies each answer's signature, for single-item views.
    """
    if len(asks) > MAX_ASKS:
        raise ValueError(f"at most {MAX_ASKS} Asks in one answer read")
    if not asks:
        return {}
    end = time.monotonic() + SECONDS

    def left():
        remaining = end - time.monotonic()
        if remaining <= 0:
            raise TimeoutError
        return remaining

    iris = {item_id: SEEDS + "item/" + quote(item_id, safe="") for item_id in asks}
    try:
        _check_graph(cfg, http, left)
        rows = _rows(cfg, tuple(iris.values()), http, left)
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
