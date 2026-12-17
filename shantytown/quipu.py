"""quipu — identity from the graph. The source of truth.

The operator: "quipu should be the source of truth." The hierarchy is a **query, not a
thing to store**: the graph holds `aegis:reports_to` edges, and role
(worker / lead / administrator) is *derived* from the shape of those edges — it
is a projection, never a stored field. See `docs/agent-card.md`.

This is the first-class identity backend; `FilesRegistry` (shantytown 1) is the
second impl, and it exists to prove quipu has not leaked into the core — the
same `roles.check()` runs over both.

The load-bearing property (and the reason `roles --check` has an exit-2 path):
`all()` **raises** when quipu is unreachable. It never returns `[]` on failure.
"nobody exists" and "I could not look" are DIFFERENT ANSWERS — collapsing them
is exactly the "reported CLEAR when it couldn't reach its target" bug
. An errored query is not a zero-result; it is NO result.
"""

from __future__ import annotations

import json
import os
import re
import urllib.error
import urllib.request
import warnings
from dataclasses import replace

# Shared ancestor for every "I could not look" (see shantytown/answer.py).
from shantytown.answer import Answer, CouldNotLook

from .protocols import Agent


def request_headers() -> dict:
    """Headers for every quipu request: JSON, plus `Authorization: Bearer` when
    the environment carries `QUIPU_AUTH_TOKEN`.

    Quipu gates its WRITE endpoints behind a bearer once the server's
    `auth_token` is set (reads stay open). This is the client half, shipped
    ahead of the server flip so the flip is config-only: with the env set every
    request carries the bearer (harmless on reads, required on writes); unset
    or empty — an empty value must not become a wrong credential — nothing
    changes against today's open server.
    """
    from . import quipu_provenance
    headers = {"Content-Type": "application/json", **quipu_provenance.headers()}
    from . import quipu_auth
    try:
        token = quipu_auth.token()
    except (OSError, UnicodeError, ValueError):
        token = ""  # A broken writer credential must not disable public reads.
    if token:
        headers["Authorization"] = f"Bearer {token}"
    return headers


def _http_error_detail(e: urllib.error.HTTPError) -> str:
    """The engine's own message out of a 4xx/5xx body (aegis-nbtr). Quipu
    answers a bad query with a JSON `{"error": "..."}`; surface that exact text
    ('unsupported FILTER expression: ...') so the operator's next move is
    obvious. Falls back to the raw body, then the reason phrase — reading the
    body must never itself raise (a broken error path hiding the real error is
    the failure this whole fix is about)."""
    try:
        raw = e.read().decode("utf-8", "replace")
    except Exception:
        return getattr(e, "reason", "") or "(no body)"
    try:
        parsed = json.loads(raw)
        if isinstance(parsed, dict) and parsed.get("error"):
            return str(parsed["error"])
    except ValueError:
        pass
    return raw.strip()[:500] or (getattr(e, "reason", "") or "(no body)")


def safe_write_diagnostic(text: str) -> str:
    """Keep the refusal useful without echoing credentials or URL authorities."""
    from .jobs import mask_secrets
    text = mask_secrets(text)
    text = re.sub(r"(?i)https?://[^/\s<>\"']+", "[authority]", text)
    text = "".join(char if char.isprintable() else " " for char in text)
    return text[:1024]


def _write_http_detail(error, request) -> str:
    # The jobs path already bounds reads and masks reflected bearer fragments
    # even when the byte limit cuts through the credential.
    from .quipu_jobs import _http_error_detail as bounded_detail
    return safe_write_diagnostic(bounded_detail(error, request))


def _token_from_file() -> str:
    """The bearer token from its file, or "" — the file-first half of the
    distribution.

    Env-only distribution has a coverage hole: a process launched BEFORE the
    token existed keeps its environment forever, so the moment the server
    starts enforcing, every pre-flip session 401s. A file is read at REQUEST
    time, so distribution reaches running sessions too. Env still wins above —
    it is the per-invocation override, not the transport.

    Path: `QUIPU_AUTH_TOKEN_FILE` if set, else `~/.config/quipu/token`.
    Unreadable/absent is "" (no auth configured), matching the open-server
    default.
    """
    path = os.environ.get("QUIPU_AUTH_TOKEN_FILE") or os.path.expanduser(
        "~/.config/quipu/token"
    )
    try:
        with open(path, encoding="utf-8") as f:
            return f.read().strip()
    except (OSError, UnicodeError):
        return ""

# The ontology IRI base. THIS IS DATA IDENTITY, NOT COSMETICS: every triple in a
# graph is keyed under it, so a deployment that changes this value stops joining
# its own existing facts — new entities land beside the old ones instead of on
# them, and nothing errors. Set SHANTY_ONTO_NS once, per graph, and never again.
# Read at import time because the SPARQL below is built at class-definition time.
ONTO = os.environ.get("SHANTY_ONTO_NS") or "http://shantytown.example/ontology/"

# THE VOCABULARY, and it is a SEAM rather than a constant (GitHub #10). The class
# local-names below were baked into the SPARQL at class-definition time, so a
# consumer whose graph says `Agent`/`supervisor` — or any word other than ours —
# could not point st at their own ontology at all. The IRI base was already
# configurable; the terms under it were not, which made the configurability
# half-useful: you could pick your namespace and then had to adopt our nouns.
#
# Local names only, never full IRIs: they are resolved under ONTO, which is the
# one identity decision a deployment must make exactly once.
CREW_CLASS = os.environ.get("SHANTY_ONTO_CREW_CLASS") or "CrewMember"
REPORTS_PRED = os.environ.get("SHANTY_ONTO_REPORTS_PRED") or "reports_to"
STATUS_PRED = os.environ.get("SHANTY_ONTO_STATUS_PRED") or "crewStatus"
# WHICH RIG HOST a member runs on (aegis-5du1bz). A local name resolved under
# ONTO like every other predicate here; the object is the host entity (a:host-example),
# and its LOCAL NAME is what cards and `[host] name` carry.
HOST_PRED = os.environ.get("SHANTY_ONTO_HOST_PRED") or "runsOn"
# The composable-role vocabulary (GitHub #37). Same seam and the same reason as the
# three above: a deployment picks its own local names, st does not impose nouns.
ROLE_CLASS = os.environ.get("SHANTY_ONTO_ROLE_CLASS") or "CrewRole"
HAS_ROLE_PRED = os.environ.get("SHANTY_ONTO_HAS_ROLE_PRED") or "hasRole"
ROLE_NAME_PRED = os.environ.get("SHANTY_ONTO_ROLE_NAME_PRED") or "crewRoleName"
# One predicate per trait axis: `traitAttachment`, `traitWorkIntake`, ... The
# prefix is configurable as a whole rather than axis-by-axis — six env vars to
# rename one convention would be a seam nobody could hold in their head.
TRAIT_PREFIX = os.environ.get("SHANTY_ONTO_TRAIT_PREFIX") or "trait"
# The precedence rows that make a stacked single-valued axis resolvable.
TRAIT_VALUE_CLASS = os.environ.get("SHANTY_ONTO_TRAIT_VALUE_CLASS") or "TraitValue"


class QuipuUnreachable(CouldNotLook):
    """quipu could not be reached or returned an error. NOT 'nobody exists' —
    'I could not look'. Callers must surface this as cannot-tell / exit 2, never
    swallow it into an empty registry."""


class QuipuTransportUnavailable(QuipuUnreachable):
    """POSITIVE outage: no answer was ever received.

    Raised only when the connection failed before any response (refused, reset,
    DNS, timeout before a status line), or when quipu itself shed the read with a
    retry time ("not now"). A body that could not be decoded, a 200 that is not a
    query answer, or any other protocol failure is NOT this class: those are
    answers, so a caller that may bridge an outage must refuse them. A subclass
    of QuipuUnreachable, so every existing `except QuipuUnreachable` arm is
    unchanged."""


class QuipuWriteRejected(Exception):
    """quipu REACHED, understood, and REFUSED the write — a SHACL violation.

    Distinct from QuipuUnreachable on purpose: "I could not look" and "I looked,
    and the graph told me no" are different answers, and the caller's remedy
    differs (retry/escalate vs fix the payload). Both used to be invisible: /knot
    reports a refusal as {"conforms": false} with NO "error" key, so the write
    path swallowed it and reported success."""


class QuipuNotQuipu(QuipuUnreachable):
    """We REACHED a server, it ANSWERED, and it is not a quipu.

    A SUBCLASS of QuipuUnreachable on purpose. The VERDICT was never wrong — a
    wrong service is still "I could not look", so every existing
    `except QuipuUnreachable` arm (roles --check's exit 2, `st project`,
    `st ops subscribe`) keeps behaving correctly with no edit. What was wrong is the
    MESSAGE, and therefore the operator's next move: they were sent to check the
    network, or to rewrite a perfectly good query, when the remedy is to fix
    QUIPU_SERVER.

    WHY THIS HAD TO EXIST (measured). quipu-server's own default bind is
    127.0.0.1:3030, and bobbin's HTTP default is 3030 too; whichever starts first
    owns the port, so the default below can resolve to an entirely different
    daemon. Then `_query` ended with

        return body.get("rows", []) if isinstance(body, dict) else []

    which turns ANY 200 that is not a query answer into ZERO ROWS. `all()`
    returned [], `roles.check` built an empty Report, and an empty Report's
    verdict is OK — so `st fleet roles --check --registry quipu` printed a clean bill of
    health for a graph it had never spoken to. That is the "reported CLEAR when it
    couldn't reach its target" failure this module's docstring is written against,
    arriving through the one door nobody had nailed shut: a reachable stranger.
    """


class QuipuQueryRejected(Exception):
    """quipu REACHED, understood, and REJECTED the QUERY — a 4xx / error body,
    not a connection failure (aegis-nbtr).

    The read-side twin of QuipuWriteRejected. It exists because the query path
    conflated two facts the operator must act on differently: a real
    connection failure means "check the network / restart the service", while a
    400 'unsupported FILTER expression' means "rewrite the query". Both used to
    raise QuipuUnreachable, so a SPARQL feature the engine does not support
    (property paths under NOT EXISTS) surfaced to the operator as
    QuipuUnreachable — sending them to the wrong remedy entirely. `urllib`
    makes this a trap: HTTPError is a SUBCLASS of URLError, so a 4xx caught by
    `except URLError` reads as unreachable without the body ever being looked
    at."""


def _local(iri: str) -> str:
    """The local name of an aegis IRI (`…/ontology/ian` -> `ian`)."""
    return iri.rsplit("/", 1)[-1] if iri.startswith("http") else iri


def derive_agents(rows: list[dict],
                  declared: dict[str, tuple[str, ...]] | None = None) -> list[Agent]:
    """Project `[{s, rt?}]` crew rows into Agents, DECLARED role first (aegis-nyce0l).

    Pure function (no I/O), so the projection is testable without a live graph.

    A DECLARED role wins over the shape. `declared` maps member -> the roles it
    asserts via `hasRole`; shape is consulted only where nothing is declared, so a
    graph that has not been migrated projects EXACTLY as it did before — that
    equivalence is pinned by test_shape_is_unchanged_when_nothing_is_declared.

    WHY DECLARATION IS REQUIRED AND NOT MERELY TIDIER: a solo administrator (no
    lead, no reports) and an ORPHAN (no lead, no reports) are THE SAME SHAPE. The
    old docstring returned `worker` for both so `roles.check` could flag BROKEN,
    which means the projection could not tell "legitimately alone at the root"
    from "wrongly attached to nothing" — not through carelessness, but because the
    fact is not in the shape. hammond derives as `worker` for exactly this reason.

    ONLY AN UNAMBIGUOUS DECLARATION IS HONOURED — exactly one declared role. A
    STACK IS DELIBERATELY NOT REDUCED TO ONE NAME HERE: aegis-cqgq1 landed
    precedence as PER-AXIS-VALUE ranking and explicitly rejected per-role ranking
    ("option (a), which misranks multi-axis roles"), so electing a primary from
    {worker, keeper, escalation-target} would re-introduce the tie-break that
    decision refused. A stacked member keeps its shape-derived TREE POSITION in
    `role`; its set lives in `roles` and is resolved per axis by traits.Catalog.

    Shape, unchanged, as the fallback:

      - has reports (someone reports to it) + no lead      -> administrator (root)
      - has reports + a lead                               -> lead
      - no reports + a lead                                -> worker
      - no reports + no lead                               -> worker  (an ORPHAN;
            role stays worker so `roles.check` flags it BROKEN, since only an
            `administrator` may legitimately report to nobody)
    """
    reports_to: dict[str, str | None] = {}
    hosts: dict[str, str | None] = {}
    for r in rows:
        name = _local(r["s"])
        reports_to.setdefault(name, None)
        rt = r.get("rt")
        if rt:
            reports_to[name] = _local(rt)
        # OPTIONAL over a multi-valued predicate yields one row per value; a
        # member on two hosts is a graph fault set() prevents, so first wins.
        h = r.get("h")
        if h and not hosts.get(name):
            hosts[name] = _local(str(h)) or None
    has_reports = {rt for rt in reports_to.values() if rt is not None}

    agents: list[Agent] = []
    for name, lead in sorted(reports_to.items()):
        if lead is None and name in has_reports:
            role = "administrator"
        elif name in has_reports:
            role = "lead"
        else:
            role = "worker"
        # DECLARED WINS. One asserted role is an unambiguous statement of fact and
        # replaces the guess; a stack is not reduced here (see the docstring).
        asserted = tuple(declared.get(name, ()) if declared else ())
        if len(asserted) == 1:
            role = asserted[0]
        # The host rides the roster row (`?h`, OPTIONAL). Absent = None, which
        # every consumer reads as UNSCOPED — a member nobody has placed — and
        # never as the local host (aegis-5du1bz).
        agents.append(Agent(name=name, role=role, reports_to=lead,
                            roles=asserted, host=hosts.get(name)))
    return agents


DEFAULT_SERVER = "http://localhost:3030"

# The ontology IRI base — DATA IDENTITY, NOT COSMETICS. Every triple in a graph is
# keyed under it, so a client using the wrong one stops joining the deployment's
# existing facts: reads match nothing and writes land BESIDE the real entities
# instead of on them, and nothing errors either way. Set SHANTY_ONTO_NS once, per
# graph, and never again.
#
# The default is a documentation namespace, because a public repo carries no
# deployment's identity. Note what that makes it: unlike DEFAULT_SERVER, this guess
# is NOT made safe by detection. A wrong ADDRESS either fails to answer or answers
# unlike a quipu, and QuipuNotQuipu names the remedy. A wrong NAMESPACE is answered
# by the REAL quipu, correctly, with zero rows — there is no wrong service to
# detect, and "nobody exists" is a truthful reply to a query about a namespace
# holding nothing. Resolution (resolve_onto) is therefore the WHOLE of the safety
# here, not half of it.
DEFAULT_ONTO = "http://shantytown.example/ontology/"

# Statuses meaning "this server has no such endpoint" rather than "your request
# was bad". That distinction IS the diagnosis: 404/405 on /query says the thing
# you are talking to has never heard of SPARQL, while 400/401/500 say you reached
# a quipu that disliked the query, the caller, or its own day.
_ENDPOINT_MISSING = (404, 405, 410, 501)


def resolve_server(server: str | None = None, root=None) -> str:
    """The quipu address, in the one order that puts the deployment's answer first.

        explicit arg  ->  deployment_default  ->  DEFAULT_SERVER

    (deployment_default is [env] in shantytown.toml, then $QUIPU_SERVER — one
    resolver, so this cannot drift from the launcher's.)

    Reading deployment config is the point. Before this the address came from the ambient
    environment or nowhere, so the deployed value survived only as long as some
    shell kept exporting it: a cron entry, a hook the harness re-exec'd outside
    the settings env, or a bare `st` from a non-crew shell all fell back to
    DEFAULT_SERVER. On a host where another service owns that port — see
    `QuipuNotQuipu` — "fell back" meant "silently queried the wrong daemon". The
    deployment writes its address down ONCE, in the same [env] table the settings
    emitter and the CLI already read, and every entry point inherits it.
    """
    from .deployment import deployment_default  # ONE reader (deployment.py)
    return server or deployment_default(root, "QUIPU_SERVER") or DEFAULT_SERVER


class NamespaceUnconfigured(ValueError):
    """The CLI must never query or write under an example identity."""


def resolve_onto(onto: str | None = None, root=None) -> str:
    """The ontology namespace, in the same order and out of the same file as the
    address — so "where deployment config lives" keeps having ONE answer.

        explicit arg  ->  deployment_default  ->  DEFAULT_ONTO

    THIS USED TO BE A MODULE-LEVEL CONSTANT, read once at import from the ambient
    environment only — sitting a few lines above `resolve_server` and left behind
    when that grew its deployment reader. So a deployment could write SHANTY_ONTO_NS
    into the very same config the address comes from and the clients would
    not see it, while the invocations least likely to have inherited the variable
    are the usual suspects: a cron entry, a hook the harness re-exec'd outside the
    settings env, a bare `st` from a non-crew shell.

    And this one fails SILENTLY where the address bug at least fell over. Falling
    back to DEFAULT_ONTO means asking the REAL graph for
    `<http://shantytown.example/ontology/CrewMember>`, which nothing in any real
    fleet is typed as — so quipu answers `{"rows": []}`, honestly, and `all()`
    reports "nobody exists" at exit 0. `QuipuNotQuipu` cannot help here: the server
    was right, the query was well-formed, and zero rows is a truthful answer to it.
    Measured on this fleet's graph before the fix: 12 CrewMembers, `all() -> []`.
    See DEFAULT_ONTO.

    Resolved PER CLIENT rather than per interpreter, which is the property a
    constant cannot have: `st` is a library as well as a CLI, so a process-wide
    namespace means the SECOND workspace a process touches gets read under the
    FIRST one's identity.

    The value is carried VERBATIM — no separator appended, trimmed or normalised.
    Hash (`…/ontology#`) and slash (`…/ontology/`) namespaces are both legal RDF,
    a real deployment uses the hash form, and "helpfully" repairing a namespace is
    itself a way to stop joining the facts you were pointed at.
    """
    from .deployment import cli_active, deployment_default
    resolved = onto or deployment_default(root, "SHANTY_ONTO_NS")
    if cli_active() and (not resolved or resolved == DEFAULT_ONTO):
        raise NamespaceUnconfigured(
            "refused: configure SHANTY_ONTO_NS under [env] in shantytown.toml "
            "with the graph's real namespace; the documentation-only namespace "
            "is not a deployment identity. No graph request was sent.")
    if resolved:
        return resolved
    warnings.warn(
        "SHANTY_ONTO_NS is unset; using the documentation-only fallback "
        f"namespace <{DEFAULT_ONTO}>. Reads can look empty and writes will create "
        "disconnected identities. Pass an explicit namespace or configure "
        "SHANTY_ONTO_NS under [env].",
        RuntimeWarning,
        stacklevel=2,
    )
    return DEFAULT_ONTO


def _body_shape(body) -> str:
    """A SHORT description of a body we are rejecting, so the operator can see
    WHAT answered instead of only being told that it was wrong."""
    if isinstance(body, dict):
        return f"a JSON object with {', '.join(sorted(body)[:6]) or 'no keys'}"
    return f"a JSON {type(body).__name__}"


def not_quipu(server: str, path: str, evidence: str) -> str:
    """The operator-facing text for "that is not a quipu".

    Shared by both clients (registry + events) so the two cannot drift into
    describing one misconfiguration two different ways. It names the env var,
    because the remedy is the only part of a diagnosis anybody acts on, and it
    names the collision, because that is the cause every time it is not a typo.
    """
    return (f"{server}{path} answered, but not like quipu: {evidence}. "
            f"Check QUIPU_SERVER — another service probably owns that port "
            f"(quipu-server and bobbin both default to port 3030).")


def catalog_query(onto: str = None) -> str:
    """Every declared role and its trait values (GitHub #37).

    NAMES THE AXIS PREDICATES, generated from traits.AXES. Two rejected shapes,
    both measured against the live graph (~14k triples) rather than reasoned about:

        FILTER(STRSTARTS(STR(?p), "…trait"))    5.1s — over the client's 5s timeout
        ?r ?p ?v, filtered in the client        5.1s — the open predicate IS the cost
        OPTIONAL per named axis (this)          0.1s

    The first two look more general: a deployment could add a seventh axis and be
    read with no code change. That generality is FALSE — `traits.Traits` has six
    fields, so a seventh axis has nowhere to land whatever the query returns. So the
    open form bought extensibility the rest of the code cannot use, at 50x the
    latency, on the path `st fleet roles set` validates against. Generating from AXES puts
    the coupling where it already was and says so: to add an axis, add it to AXES.
    """
    from .traits import AXES
    o = onto or ONTO
    opts = " ".join(
        f"OPTIONAL {{ ?r a:{TRAIT_PREFIX}{ax[0].upper()}{ax[1:]} ?{ax} }}"
        for ax in AXES)
    vs = " ".join(f"?{ax}" for ax in AXES)
    return (f"PREFIX a: <{o}> "
            f"SELECT ?n {vs} WHERE {{ ?r a a:{ROLE_CLASS} . "
            f"?r a:{ROLE_NAME_PRED} ?n . {opts} }}")


def precedence_query(onto: str = None) -> str:
    """The declared rank of each (axis, value). Higher wins.

    Without these a stacked role set with a single-axis conflict REFUSES rather
    than being resolved by a tie-break in code — see traits.AmbiguousTrait. This
    query is how a deployment answers the question instead.
    """
    o = onto or ONTO
    return (f"PREFIX a: <{o}> "
            f"SELECT ?ax ?v ?rank WHERE {{ ?t a a:{TRAIT_VALUE_CLASS} ; "
            f"a:axis ?ax ; a:traitValue ?v ; a:precedence ?rank }}")


def roles_query(onto: str = None, crew_class: str = None,
                has_role: str = None) -> str:
    """Which roles each crew member STACKS. `hasRole` is multi-valued — that is the
    whole difference from the single `role` this supplements."""
    return (f"PREFIX a: <{onto or ONTO}> "
            f"SELECT ?s ?r WHERE {{ ?s a a:{crew_class or CREW_CLASS} . "
            f"?s a:{has_role or HAS_ROLE_PRED} ?r }}")


def derive_catalog(rows: list[dict], precedence_rows: list[dict] | None = None):
    """Project catalog + precedence rows into a traits.Catalog. Pure.

    One row per COMBINATION of the multi-valued axes (that is what OPTIONAL over a
    multi-valued predicate yields), so values accumulate across rows and repeats are
    dropped. A role that declares NO value on an axis simply has none — the live
    `escalation-target` declares a work intake and no attachment, because attachment
    is not what that role is about. Filling one in would put an agent in the
    reporting tree on the strength of a role that never mentioned it.
    """
    from .traits import AXES, Catalog
    roles: dict[str, dict[str, list[str]]] = {}
    for r in rows:
        name = str(r.get("n") or "")
        if not name:
            continue
        got = roles.setdefault(name, {})
        for axis in AXES:
            val = r.get(axis)
            if val is None or val == "":
                continue
            bucket = got.setdefault(axis, [])
            if str(val) not in bucket:
                bucket.append(str(val))
    prec: dict[tuple[str, str], int] = {}
    for r in precedence_rows or []:
        try:
            prec[(str(r["ax"]), str(r["v"]))] = int(r["rank"])
        except (KeyError, TypeError, ValueError):
            continue                           # a malformed rank ranks nothing
    return Catalog(roles, prec)


def all_query(onto: str = None, crew_class: str = None,
              reports: str = None, status: str = None,
              host: str = None, *, include_inactive: bool = False) -> str:
    """The roster SPARQL, over a configurable vocabulary (GitHub #10).

    Carries the member's HOST as an OPTIONAL third column (aegis-5du1bz): a graph
    written before hosts existed answers `?h` unbound, which derive_agents reads
    as "nobody said" — never as "here".
    """
    return (
        f"PREFIX a: <{onto or ONTO}> "
        f"SELECT ?s ?rt ?h{' ?cs' if include_inactive else ''} WHERE {{ ?s a a:{crew_class or CREW_CLASS} . "
        f"OPTIONAL {{ ?s a:{status or STATUS_PRED} ?cs }} "
        + ('' if include_inactive else 'FILTER(!bound(?cs)) ')
        +
        f"OPTIONAL {{ ?s a:{reports or REPORTS_PRED} ?rt }} "
        f"OPTIONAL {{ ?s a:{host or HOST_PRED} ?h }} }}")


class QuipuRegistry:
    """Identity from the quipu graph. get / all / set over `aegis:CrewMember`.

    NON-LIVE MEMBERS ARE EXCLUDED AT THE QUERY (aegis-wxrm): the graph keeps
    retired / never-instantiated CrewMembers for history, marked with
    `a:crewStatus` (SHACL-enforced value set; ABSENCE of the property = active —
    the failure asymmetry is deliberate: forgetting to mark a retiree leaves a
    harmless extra row, while forgetting to mark someone active would erase a
    real agent). Without the filter, `st project` would mint cards for mayor /
    strider / walker — and a mayor card recreates the black-hole dispatch
    recipient this fleet retired (aegis-rvhn). One resolver: every consumer of
    all()/get() inherits the exclusion.

    THE FORM IS `OPTIONAL … FILTER(!bound(…))`, NOT `FILTER NOT EXISTS`,
    because quipu's engine REJECTS the latter ("unsupported FILTER
    expression") — and _query raises on an error body, so the modern form
    would have turned every all() call into QuipuUnreachable fleet-wide.
    Found only by running the query against the live engine; the injected
    test backend was green throughout (aegis-wxrm). Verify any future edit
    to this query against a real quipu before shipping it.
    """

    # Built from the vocabulary seam, not from literals — and by a PURE function,
    # so the seam is testable without reloading this module (a reload swaps the
    # exception classes out from under every other test holding a reference).
    # Assembled once here rather than per-call: the terms are process-wide
    # configuration, and a query that could change shape between two calls in one
    # command would be a worse problem than the one this fixes.
    _ALL = None      # set below, from all_query()

    def __init__(self, server: str | None = None, timeout: float = 5.0,
                 root=None, onto: str | None = None, client_label: str | None = None,
                 read_operation: str | None = None):
        # ONE resolver, shared with QuipuEvents: explicit -> [env] in toml ->
        # $QUIPU_SERVER -> DEFAULT_SERVER. Reading deployment config is the point — the
        # address survived only as long as some shell kept exporting it, so a cron
        # entry or a re-exec'd hook fell back to the stock port, which on this host
        # another service owns. "Fell back" meant "queried a stranger".
        self.server = resolve_server(server, root).rstrip("/")
        self.root = root
        self.timeout = timeout
        self.client_label = client_label
        self.read_operation = read_operation
        # The NAMESPACE comes from the deployment too. A wrong one cannot be caught
        # by any wrong-service check: it asks the real quipu about entities that do
        # not exist, and gets a truthful empty answer.
        # Stored, not just consumed: the empty_note and the write path both need
        # to NAME the namespace they used — "queried <this IRI> and got nothing"
        # is the whole diagnosis for a wrong-namespace read.
        self.onto = resolve_onto(onto, root)
        self._all = all_query(onto=self.onto)

    def _query(self, sparql: str) -> list[dict]:
        """POST a SPARQL query; return its rows.

        FOUR outcomes, because collapsing any two of them has already cost this
        repo a bug:

          rows (maybe [])     the graph answered. [] means NOBODY MATCHED — real.
          QuipuQueryRejected  a quipu refused THIS query (400 / error body / auth
                              / 5xx).                  Remedy: fix the query.
          QuipuNotQuipu       something answered and it is not a quipu.
                                                       Remedy: fix QUIPU_SERVER.
          QuipuUnreachable    nothing answered.        Remedy: start the service.
        """
        req = urllib.request.Request(
            self.server + "/query",
            # Registry projections consume namespace-expanded identities. Quipu
            # returns CURIEs by default, which makes `_local` preserve `aegis:`
            # and silently corrupts crew names and hierarchy edges.
            data=json.dumps({"query": sparql, "verbose": True}).encode(),
            headers={**request_headers(), **(
                {"X-Quipu-Client": self.client_label} if self.client_label else {}),
                **({"X-Quipu-Operation": self.read_operation} if self.read_operation else {})},
        )
        from .quipu_read_budget import open_read, ReadBudgetRefused
        answered = False  # a response began: later failures are not an outage
        try:
            with open_read(self.server, req, timeout=self.timeout,
                           opener=urllib.request.urlopen) as resp:
                answered = True
                body = json.loads(resp.read())
        except ReadBudgetRefused as error:
            raise QuipuQueryRejected(f"local read refused: {error}") from error
        except urllib.error.HTTPError as e:
            # The server ANSWERED with a 4xx/5xx — it is reachable; the query (or
            # server state) is the problem. Read the body for the engine's own
            # message ('unsupported FILTER expression: ...') rather than reporting
            # a reachable server as unreachable. MUST precede the URLError arm:
            # HTTPError is a subclass of URLError, and catching the parent first
            # is exactly the conflation this fix removes.
            if e.code in _ENDPOINT_MISSING:
                # No /query endpoint AT ALL — not a quipu with an opinion about
                # our SPARQL, but a server that has never heard of SPARQL.
                # Reporting this as "quipu rejected the query (HTTP 404)" is what
                # sent an operator to debug a query that was never the problem.
                raise QuipuNotQuipu(not_quipu(
                    self.server, "/query",
                    f"HTTP {e.code} — no query endpoint here")) from e
            from . import quipu_busy
            if e.code in quipu_busy.BUSY_CODES:
                # A shed read (aegis-69x) is quipu saying "not now", not "fix
                # your query": the remedy is to wait, so it is a could-not-look
                # with its retry time, never a rejection or an empty answer.
                quipu_busy.observe(self.server, e)
                seconds = quipu_busy.retry_after_seconds(e.headers.get("Retry-After")
                                                         if e.headers is not None else None)
                raise QuipuTransportUnavailable(
                    f"quipu busy (HTTP {e.code}); retry after {seconds}s") from e
            detail = _http_error_detail(e)
            raise QuipuQueryRejected(
                f"quipu rejected the query (HTTP {e.code}): {detail}") from e
        except (urllib.error.URLError, OSError, ValueError) as e:
            if not answered and not isinstance(e, ValueError):
                raise QuipuTransportUnavailable(f"quipu at {self.server} unreachable: {e}") from e
            raise QuipuUnreachable(f"quipu at {self.server} unreachable: {e}") from e
        if isinstance(body, dict) and body.get("error"):
            # A 200 carrying an error body is still a query rejection, not
            # unreachability — the server plainly answered.
            raise QuipuQueryRejected(f"quipu rejected the query: {body['error']}")
        # THE ROWS KEY MUST BE PRESENT. This line used to be
        #     return body.get("rows", []) if isinstance(body, dict) else []
        # and that `.get(..., [])` is the whole bug: a 200 from any other service
        # became zero rows, `all()` reported nobody exists, and roles.check built
        # an empty Report whose verdict is OK. "Nobody matched" and "you are not
        # talking to quipu" arrived as the SAME VALUE, and the safer-looking one
        # won. Absence of the key is a diagnosis now, not a default.
        if not isinstance(body, dict) or "rows" not in body:
            raise QuipuNotQuipu(not_quipu(
                self.server, "/query",
                f'a 200 with no "rows" key ({_body_shape(body)})'))
        rows = body["rows"]
        if not isinstance(rows, list):
            raise QuipuNotQuipu(not_quipu(
                self.server, "/query",
                f'"rows" is a {type(rows).__name__}, not a list'))
        self._last_query_truncated = bool(body.get("truncated"))
        return rows

    def _query_answer(self, sparql: str) -> Answer[list[dict]]:
        """Wrap `_query` without bypassing injected test/offline implementations."""
        self._last_query_truncated = False
        rows = self._query(sparql)
        how = f"QuipuRegistry: POST {self.server}/query in namespace <{self.onto}>"
        if self._last_query_truncated:
            return Answer.capped(
                rows, how=how,
                caveat="quipu reported that the query result was truncated")
        return Answer.complete_read(rows, how=how)

    def all(self) -> Answer[list[Agent]]:
        """Every crew member, roles derived. RAISES `QuipuUnreachable` if quipu
        cannot be read — never returns `[]` on failure.

        Each member also carries its STACKED role set from `hasRole` when the graph
        declares one (GitHub #37). Two properties, both deliberate:

        A MEMBER WITH NO `hasRole` KEEPS AN EMPTY SET, not a one-element one. The
        migration is partial by design — st had to read the field BEFORE members
        were bulk-migrated to it, or the migration would write data no consumer
        used — so "declared a set" and "has not been migrated" must stay
        distinguishable. Agent.effective_roles() is where the fallback lives.

        A FAILED ROLE-SET READ DOES NOT FAIL THE ROSTER. The tree position is what
        every existing surface needs; the stack is an enrichment. Losing the
        enrichment costs a capability, while losing the roster costs the fleet —
        so this degrades in the direction that keeps `crew`, `tend` and the drain
        working on a graph that has not been migrated at all.
        """
        # THE ROSTER QUERY STAYS FIRST; only the DERIVATION is deferred until the
        # declared stack is in hand (aegis-nyce0l). Reading the stack first looked
        # equivalent and was not: it made `all()`'s first query the role-set one,
        # which carries no `crewStatus` filter, unpinning the aegis-wxrm exclusion
        # that every consumer of all()/get() inherits from the ROSTER query — and
        # it inverted the degradation contract below, so a failed ROSTER read
        # started raising where a failed ENRICHMENT read used to degrade. Both
        # were caught by tests/test_quipu_registry.py; keep this order.
        rows_answer = self._query_answer(self._all)
        try:
            stacks = self.role_sets()
        except QuipuUnreachable:
            roster = rows_answer.map(derive_agents)
            return Answer.capped(
                roster.at_least(),
                how=roster.how,
                caveat="crew roster was read but stacked-role enrichment was unavailable",
            )
        stack_values = stacks.at_least()
        roster = rows_answer.map(lambda rows: derive_agents(rows, stack_values))
        enriched = roster.at_least()
        if not roster.complete:
            return Answer.capped(enriched, how=roster.how,
                                 caveat=roster.caveat or "roster query was incomplete")
        if not stacks.complete:
            return Answer.capped(enriched, how=stacks.how,
                                 caveat=stacks.caveat or "role-set query was incomplete")
        if not enriched:
            return Answer.capped(enriched, how=roster.how, caveat=self.empty_note())
        return Answer.complete_read(enriched, how=roster.how)

    def catalog(self):
        """The deployment's ROLE CATALOG, from the graph (GitHub #37).

        RAISES QuipuUnreachable rather than degrading to the built-in three. The
        caller decides what an unreadable graph means, and here the two answers are
        very different: falling back silently would tell an operator that the
        advisor they declared "does not exist", which reads as a config error in
        the file they just wrote rather than as a graph they cannot reach.
        """
        return derive_catalog(self._query(catalog_query(self.onto)),
                              self._query(precedence_query(self.onto)))

    def role_sets(self) -> Answer[dict[str, tuple[str, ...]]]:
        """{member: (role, ...)} from `hasRole` — the STACK, where the single
        derived `role` is only the tree position.

        Members with no `hasRole` are simply absent from the mapping rather than
        given a one-element default: the migration is deliberately partial (the
        graph carries the stack for the members that have been migrated and the
        single role for everyone), and inventing an entry here would make an
        un-migrated member indistinguishable from a migrated one.
        """
        out: dict[str, list[str]] = {}
        rows = self._query_answer(roles_query(self.onto))
        for r in rows.at_least():
            member, role = _local(r.get("s") or ""), _local(r.get("r") or "")
            if member and role and role not in out.setdefault(member, []):
                out[member].append(role)
        return rows.map(lambda _rows: {
            k: tuple(sorted(v)) for k, v in out.items()
        })

    def empty_note(self) -> str | None:
        """A graph CANNOT vouch for its own empty answer, so this never returns None.

        Every other honesty guard in this client keys on the SERVER being wrong:
        unreachable raises, a non-quipu answer raises QuipuNotQuipu, a refused query
        raises QuipuQueryRejected. Zero rows slips past all three because none of
        them is happening — the server is right, the query is well-formed, and an
        empty result is the truthful answer to it.

        What the guards cannot see is that the QUESTION may have been asked in the
        wrong place. Which entities are typed `a:CrewMember` depends entirely on
        `self.onto`, which is deployment config (resolve_onto). Under a namespace
        holding none of this fleet's facts the query matches nothing, and there is
        no "absent" state to fall back on the way FilesRegistry has one: a graph is
        always present.

        Measured on the live graph: 12 CrewMembers, and `all() -> []` under the
        library's example namespace — reported by `roles --check` as "0 agents,
        every one reports somewhere." at exit 0. Naming the namespace is the whole
        value of this string: it is the one fact that distinguishes the two cases,
        and the operator has to compare it against the one their facts are keyed
        under, because nothing here can do it for them.
        """
        return (f"an empty crew from a REACHABLE graph is usually the wrong "
                f"namespace, not an empty fleet: queried <{self.onto}> at "
                f"{self.server}. Compare that against the namespace this fleet's "
                f"facts are keyed under (SHANTY_ONTO_NS under [env] in "
                f"<root>/shantytown.toml)")

    def get(self, name: str) -> Agent:
        """One agent by name. Raises `LookupError` if absent (a real answer),
        `QuipuUnreachable` if quipu can't be read (not an answer)."""
        for a in self.all().exact():
            if a.name == name:
                return a
        raise LookupError(f"no such agent in quipu: {name}")

    def get_for_lifecycle(self, name: str) -> Agent:
        """Explicit lifecycle lookup only; normal dispatch still excludes retirees."""
        try:
            return self.get(name)
        except LookupError:
            rows = self._query_answer(all_query(onto=self.onto, include_inactive=True)).exact()
            matching = [r for r in rows if _local(r['s']) == name]
            statuses = {r.get('cs') for r in matching}
            if not matching or statuses != {'retired'}:
                raise LookupError(f'{name}: no uniquely retired crew identity to restore')
            members = derive_agents(rows, self.role_sets().exact())
            member = next(a for a in members if a.name == name)
            if self.root is None:
                raise ValueError('lifecycle restoration requires the declared local root')
            from pathlib import Path
            from .files import FilesRegistry
            local = FilesRegistry(Path(self.root) / 'crew').get(name)
            # Placement remains graph-owned; only launch configuration comes
            # from the existing local card, as in role creation.
            return replace(local, role=member.role, reports_to=member.reports_to,
                           host=member.host, roles=member.roles, retired=True)

    def set_retirement(self, card: Agent, retired: bool) -> None:
        """Change only crewStatus, with exact receipt and registry read-back."""
        from . import quipu_auth
        headers = quipu_auth.write_headers(self.server)
        payload = dict(entity=self.onto + card.name, predicate=self.onto + STATUS_PRED,
                       value='retired')
        route = '/set' if retired else '/retract'
        request = urllib.request.Request(self.server + route,
            data=json.dumps(payload).encode(), headers=headers)
        try:
            with urllib.request.urlopen(request, timeout=self.timeout) as response:
                result = json.loads(response.read())
        except urllib.error.HTTPError as exc:
            if exc.code == 401:
                raise QuipuWriteRejected(str(quipu_auth.refuse(self.server, 'rejected (HTTP 401)'))) from None
            raise QuipuWriteRejected(f'crew lifecycle HTTP {exc.code}') from None
        except (OSError, ValueError) as exc:
            raise QuipuUnreachable(f'crew lifecycle outcome UNKNOWN ({type(exc).__name__})') from None
        if (not isinstance(result, dict) or result.get('error')
                or type(result.get('tx_id')) is not int
                or result['tx_id'] <= 0 or result.get('conforms') is False
                or (not retired and result.get('retracted') != 1)):
            raise QuipuWriteRejected('crew lifecycle receipt unverified; read before retry')
        if retired:
            rows = self._query_answer(all_query(onto=self.onto, include_inactive=True)).exact()
            observed = {r.get('cs') for r in rows if _local(r['s']) == card.name}
            if observed != {'retired'}:
                raise QuipuUnreachable('retirement did not read back exactly')
        else:
            observed = self.get(card.name)
            if (observed.role, observed.reports_to, observed.host) != (
                    card.role, card.reports_to, card.host):
                raise QuipuUnreachable('restored identity placement changed on read-back')

    def set(self, agent: Agent) -> None:
        """Write the identity to the graph — the source of truth. Refuses an
        ORPHAN (no lead, not an administrator) and a self-cycle AT WRITE TIME, so
        the invalid state never enters the graph a projection would then copy.

        RE-PARENTING IS A RETRACT, THEN AN ASSERT (aegis-0v97). `_knot` only ADDS
        turtle, and `reports_to` is not functional in the store, so asserting a
        new lead without retracting the old one leaves BOTH edges in the graph.
        The agent then has two supervisors, and `derive_agents` sees a shape that
        cannot occur in a real org.

        This is not a hypothetical: it is almost certainly why the graph and the
        cards diverged in the first place. Every role change had to be made on the
        card, because making it in the graph would have corrupted the graph — so
        the "source of truth" became the one place nobody could safely write, and
        drifted for it. A source of truth you cannot update is a document.
        """
        if agent.reports_to == agent.name:
            raise ValueError(f"refused: {agent.name} would report to itself (cycle)")
        if agent.reports_to is None and agent.role != "administrator":
            raise ValueError(
                f"refused: {agent.name} has no lead and is not an administrator (orphan)"
            )
        # reports_to is a graph edge; role is derived, so we assert the edge, not
        # a role literal. Administrators (root) carry no reports_to edge.
        # Retract any EXISTING reports_to edge first, so a re-parent replaces the
        # supervisor instead of adding a second one. Done before the cycle check
        # below reads the graph, so the check sees the shape we are actually
        # heading for rather than the stale one.
        try:
            current = self.get(agent.name)
        except LookupError:
            current = None
        if current is not None and current.reports_to not in (None, agent.reports_to):
            self._retract(agent.name, "reports_to", current.reports_to)
        # A host MOVE is a retract-then-assert for the same reason reports_to is:
        # `runsOn` is not functional in the store, and two hosts on one member
        # would make host-scoped sync claim it on both (aegis-5du1bz).
        if (agent.host is not None and current is not None
                and current.host not in (None, agent.host)):
            self._retract(agent.name, HOST_PRED, current.host)

        # rdfs:label is REQUIRED by the graph's SHACL shape for a CrewMember
        # (MinCount(1)). Omitting it is why every identity write this registry ever
        # made was refused — silently, because /knot answers a refusal without an
        # "error" key. The label is the agent's name: that is what the shape asks
        # for and what every hand-written crew episode already carries.
        triples = [
            f"a:{agent.name} a a:{CREW_CLASS} .",
            f'a:{agent.name} rdfs:label "{agent.name}" .',
        ]
        if agent.host is not None:
            triples.append(f"a:{agent.name} a:{HOST_PRED} a:{agent.host} .")
        if agent.reports_to is not None:
            # cycle guard beyond the trivial self-edge: refuse if the new lead
            # already reaches back to this agent through the existing graph.
            if self._reaches(agent.reports_to, agent.name):
                raise ValueError(
                    f"refused: {agent.name} -> {agent.reports_to} closes a reporting cycle"
                )
            triples.append(
                f"a:{agent.name} a:{REPORTS_PRED} a:{agent.reports_to} .")
        turtle = (f"@prefix a: <{self.onto}> .\n"
                  '@prefix rdfs: <http://www.w3.org/2000/01/rdf-schema#> .\n'
                  + "\n".join(triples) + "\n")
        self._knot(turtle)

    def _retract(self, subject: str, predicate: str, obj: str) -> None:
        """Retract exactly one triple (quipu /retract, entity+predicate+value =
        triple-level). Anything coarser would take unrelated facts with it."""
        from . import quipu_auth
        try:
            headers = quipu_auth.write_headers(self.server)
        except quipu_auth.CredentialRefused as error:
            raise QuipuWriteRejected(str(error)) from None
        req = urllib.request.Request(
            self.server + "/retract",
            data=json.dumps({
                "entity": self.onto + subject,
                "predicate": self.onto + predicate,
                "value": self.onto + obj,
            }).encode(),
            headers=headers,
        )
        try:
            with urllib.request.urlopen(req, timeout=self.timeout) as resp:
                body = json.loads(resp.read())
        except urllib.error.HTTPError as e:
            if e.code == 401:
                raise QuipuWriteRejected(str(quipu_auth.refuse(self.server, "rejected (HTTP 401)"))) from None
            detail = _write_http_detail(e, req)
            if 400 <= e.code < 500:
                raise QuipuWriteRejected(f"quipu refused the write: {detail}") from None
            raise QuipuUnreachable(f"quipu write outcome unknown: {detail}; read back before retrying") from None
        except (urllib.error.URLError, OSError, ValueError) as e:
            raise QuipuUnreachable(f"quipu at {self.server} unreachable: {e}") from e
        if isinstance(body, dict) and body.get("error"):
            raise QuipuUnreachable(f"quipu retract error: {body['error']}")
        # SILENT NO-OP #2, same shape as the SHACL one above. Triple-level retract
        # (entity+predicate+value) answers {"retracted": 0, "tx_id": 0} with NO
        # "error" key when it removes nothing — and MEASURED against the live
        # server on 2026-07-20, it removes nothing for a reports_to edge every
        # time. Only ENTITY-level retraction actually deletes.
        #
        # So the graph currently has no way to change one edge: you can add facts
        # and you can destroy a whole entity, and nothing in between. That is the
        # standing reason an agent cannot be re-parented in the graph, and why the
        # cards became the de-facto tier. Refusing loudly here is the honest
        # behaviour — the alternative is set() leaving TWO supervisors and
        # reporting success, which is how this stayed invisible.
        if isinstance(body, dict) and not body.get("retracted"):
            raise QuipuWriteRejected(
                f"quipu retracted NOTHING for {subject} {predicate} {obj} "
                f"(retracted=0). Triple-level retraction does not remove "
                f"reports_to edges on this server; only entity-level does. "
                f"Re-parenting {subject} in the graph is therefore not possible "
                f"without destroying and rebuilding the entity — refusing rather "
                f"than leaving it with two supervisors."
            )

    def _reaches(self, start: str, target: str) -> bool:
        """Does `start` reach `target` by following reports_to (cycle check)?"""
        seen: set[str] = set()
        agents = {a.name: a for a in self.all().exact()}
        cur: str | None = start
        while cur is not None and cur not in seen:
            if cur == target:
                return True
            seen.add(cur)
            a = agents.get(cur)
            cur = a.reports_to if a else None
        return False

    def _knot(self, turtle: str, *, graph: str | None = None) -> None:
        from . import quipu_auth
        try:
            headers = quipu_auth.write_headers(self.server)
        except quipu_auth.CredentialRefused as error:
            raise QuipuWriteRejected(str(error)) from None
        if getattr(self, "client_label", None):
            headers["X-Quipu-Client"] = self.client_label
        req = urllib.request.Request(
            self.server + "/knot",
            data=json.dumps({"turtle": turtle, **({"graph": graph} if graph else {})}).encode(),
            headers=headers,
        )
        try:
            with urllib.request.urlopen(req, timeout=self.timeout) as resp:
                body = json.loads(resp.read())
        except urllib.error.HTTPError as e:
            if e.code == 401:
                raise QuipuWriteRejected(str(quipu_auth.refuse(self.server, "rejected (HTTP 401)"))) from None
            detail = _write_http_detail(e, req)
            if 400 <= e.code < 500:
                raise QuipuWriteRejected(f"quipu refused the write: {detail}") from None
            raise QuipuUnreachable(f"quipu write outcome unknown: {detail}; read back before retrying") from None
        except (urllib.error.URLError, OSError, ValueError) as e:
            raise QuipuUnreachable(f"quipu at {self.server} unreachable: {e}") from e
        if isinstance(body, dict) and body.get("error"):
            raise QuipuUnreachable(f"quipu write error: {body['error']}")
        # A SHACL REJECTION IS NOT AN ERROR KEY (aegis-0v97). /knot answers a
        # refused write with {"conforms": false, "violations": N, "issues": [...]}
        # and NO "error" field — so the check above waved it through and set()
        # reported success while writing precisely nothing.
        #
        # That is the whole reason the identity graph froze and the cards became
        # the de-facto truth: every graph write silently no-opped, so every role
        # change had to be made on a card. A write path that cannot fail is not a
        # write path, and this one had never once told anybody it had failed.
        if isinstance(body, dict) and body.get("conforms") is False:
            issues = body.get("issues") or []
            detail = "; ".join(
                f"{i.get('path', '?')}: {i.get('message', '?')}" for i in issues[:3]
            ) or f"{body.get('violations', '?')} violation(s)"
            raise QuipuWriteRejected(f"quipu refused the write (SHACL): {detail}")

# The vocabulary is process-wide config, so this is resolved once, at import.
QuipuRegistry._ALL = all_query()
