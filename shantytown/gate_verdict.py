"""gate_verdict — signed review verdicts in Quipu, in place of GitHub approvals
(aegis-c01c.7).

WHY. Every crew PR and every review comes from ONE shared GitHub account, so a
GitHub "APPROVE by someone other than the author" can never exist and the login
cannot tell the author from the reviewer. The approval therefore lives in Quipu
as a record that names the reviewing AGENT, and the merge gate believes it only
when Quipu's own verifier path says the record is signed by a registered key.

WHAT IS WRITTEN (the chaski #49 contract, docs/github-routing.md there):

    <gate>    a aegis:GateApproval ;               camayoc agent-memory-entities 1.3
              aegis:aboutGitHubEntity <aegis:github.<PR node_id>> ;
              aegis:commitSha  "<40-hex head the reviewer read>" ;
              aegis:outcome    "approve" | "changes" ;
              aegis:by         "<reviewing agent>" ;
              aegis:recordedAt "<RFC 3339>" ;
              aegis:authorAgent "<PR author agent>" ;   (when known)
              aegis:evidence   "<link to the review comment>" ;
              aegis:evidenceHash "sha256:<digest of every field above>" .
    <verdict> a aegis:Verdict ;                    quipu governance.ttl VerdictShape
              aegis:predicateId PREDICATE_ID ; aegis:targetRef "<gate IRI>" ;
              aegis:outcome "satisfied" | "unsatisfied" ; aegis:tier "committed" ;
              aegis:evidenceHash (same) ; aegis:verifier SIGNER ; aegis:signature "<hex>" .

Two nodes, not one, because the vocabularies disagree on `aegis:outcome`: the
GateApproval/Decision shape wants approve|changes and chaski reads those words,
while `aegis:signature` has `rdfs:domain aegis:Verdict` and VerdictShape wants
satisfied|unsatisfied. The signed Verdict is ABOUT the GateApproval (its
targetRef), and its evidence hash covers every GateApproval field, so editing
any of them breaks the signature.

THE SIGNATURE is quipu's v1 verdict signature, byte for byte: ed25519 over
`signing::verdict_message` = `v1|predicate|target|outcome|evidence_hash|tier|verifier`
(quipu src/signing.rs). The merge gate re-derives the evidence hash from the
stored fields and requires BOTH (a) a valid signature under a key pinned in
/etc/shantytown/verdict-signers.json, a root-owned file only a human can write,
and (b) `trusted: true` from Quipu's POST /verdict/verify with the stored
verdict's IRI. Quipu alone is not enough: today any agent can write an
`aegis:VerifierRegistration` and self-enroll a key (review of #408). Records
are read from ONE configured graph, never any named graph. An unsigned, forged
or self-enrolled record is simply not an approval.

Legacy attended jobs retain the host PKCS#8 signer, created on first use and
untrusted until an operator registers its public key. Protected per-job UID
slots instead use their own pre-enrolled key and a version-2 operator pin for
one principal and exact PR/head/author. They never select or generate the host
key. The local scope check and Quipu's recorded signature verification both
apply (docs/ephemeral-agents.md).
"""
from __future__ import annotations

from . import publication_providers as providers
import hashlib
import json
import os
import re
import secrets
import threading
import time
import urllib.error
import urllib.request
from dataclasses import dataclass
from pathlib import Path

from .stable_vocabulary import aliases, pattern

from .deployment_values import ontology_base
#: What the signer's VerifierRegistration must `aegis:attests`.
PREDICATE_ID = "github-pr-gate-approval"
TIER = "committed"
CLASSES = ("GateApproval", "Decision")   # Decision read through the 1.3 migration
APPROVE_WORDS = {"approve", "approved", "accept", "accepted"}             # = chaski
CHANGES_WORDS = {"changes", "request-changes", "changes_requested", "reject", "rejected"}
SIGNED_OUTCOME = {"approve": "satisfied", "changes": "unsatisfied"}

_SHA = re.compile(r"[0-9a-f]{40}")
_NODE = re.compile(r"[A-Za-z0-9_-]+")
_AGENT = re.compile(r"[A-Za-z0-9][A-Za-z0-9_.-]*")
_REPO = re.compile(r"[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+")
_STAMP = re.compile(r"\d{4}-\d\d-\d\dT\d\d:\d\d:\d\dZ")


class VerdictError(Exception):
    """The record could not be built, written or read. Never an approval."""


# --- ed25519 (RFC 8032), so st signs without a dependency ----------------------
# Pure Python reference arithmetic: one signature per review, so speed is moot.
# Interoperates with quipu's `ring` verifier (RFC 8032 test vectors in tests).

_P = 2 ** 255 - 19
_L = 2 ** 252 + 27742317777372353535851937790883648493
_D = -121665 * pow(121666, _P - 2, _P) % _P
_SQRT_M1 = pow(2, (_P - 1) // 4, _P)


def _inv(x):
    return pow(x, _P - 2, _P)


def _add(a, b):
    x1, y1, z1, t1 = a
    x2, y2, z2, t2 = b
    aa = (y1 - x1) * (y2 - x2) % _P
    bb = (y1 + x1) * (y2 + x2) % _P
    cc = 2 * t1 * t2 * _D % _P
    dd = 2 * z1 * z2 % _P
    e, f, g, h = bb - aa, dd - cc, dd + cc, bb + aa
    return (e * f % _P, g * h % _P, f * g % _P, e * h % _P)


def _mul(s, p):
    q = (0, 1, 1, 0)
    while s > 0:
        if s & 1:
            q = _add(q, p)
        p = _add(p, p)
        s >>= 1
    return q


def _equal(a, b):
    return ((a[0] * b[2] - b[0] * a[2]) % _P == 0
            and (a[1] * b[2] - b[1] * a[2]) % _P == 0)


def _recover_x(y, sign):
    if y >= _P:
        return None
    x2 = (y * y - 1) * _inv(_D * y * y + 1)
    if x2 % _P == 0:
        return None if sign else 0
    x = pow(x2, (_P + 3) // 8, _P)
    if (x * x - x2) % _P != 0:
        x = x * _SQRT_M1 % _P
    if (x * x - x2) % _P != 0:
        return None
    if (x & 1) != sign:
        x = _P - x
    return x


_GY = 4 * _inv(5) % _P
_GX = _recover_x(_GY, 0)
_G = (_GX, _GY, 1, _GX * _GY % _P)


def _compress(p):
    zinv = _inv(p[2])
    x, y = p[0] * zinv % _P, p[1] * zinv % _P
    return int.to_bytes(y | ((x & 1) << 255), 32, "little")


def _decompress(raw):
    if len(raw) != 32:
        return None
    y = int.from_bytes(raw, "little")
    sign = y >> 255
    y &= (1 << 255) - 1
    x = _recover_x(y, sign)
    return None if x is None else (x, y, 1, x * y % _P)


def _h(data):
    return int.from_bytes(hashlib.sha512(data).digest(), "little")


def _expand(seed):
    if len(seed) != 32:
        raise VerdictError("an ed25519 seed is 32 bytes")
    digest = hashlib.sha512(seed).digest()
    a = int.from_bytes(digest[:32], "little")
    a &= (1 << 254) - 8
    a |= 1 << 254
    return a, digest[32:]


def public_key(seed: bytes) -> bytes:
    a, _prefix = _expand(seed)
    return _compress(_mul(a, _G))


def sign(seed: bytes, message: bytes) -> bytes:
    a, prefix = _expand(seed)
    pub = _compress(_mul(a, _G))
    r = _h(prefix + message) % _L
    rs = _compress(_mul(r, _G))
    s = (r + _h(rs + pub + message) * a) % _L
    return rs + int.to_bytes(s, 32, "little")


def verify(pub: bytes, message: bytes, signature: bytes) -> bool:
    """A local check, for tests and diagnostics. The merge gate never trusts
    this: trust needs the registry, which only Quipu holds."""
    if len(signature) != 64:
        return False
    a, r = _decompress(pub), _decompress(signature[:32])
    s = int.from_bytes(signature[32:], "little")
    if a is None or r is None or s >= _L:
        return False
    k = _h(signature[:32] + pub + message) % _L
    return _equal(_mul(s, _G), _add(r, _mul(k, a)))


def verdict_message(predicate_id, target_ref, outcome, evidence_hash, tier, verifier) -> bytes:
    """quipu src/signing.rs `verdict_message`, byte for byte."""
    return f"v1|{predicate_id}|{target_ref}|{outcome}|{evidence_hash}|{tier}|{verifier}".encode()


# --- key custody: quipu's v1 host file, in ring's PKCS#8 v2 layout --------------

_PKCS8_V2 = bytes.fromhex("3053020101300506032b657004220420")
_PKCS8_V1 = bytes.fromhex("302e020100300506032b657004220420")
_PKCS8_PUB = bytes.fromhex("a123032100")


def default_key_path() -> Path:
    if os.environ.get("ST_VERDICT_KEY"):
        return Path(os.environ["ST_VERDICT_KEY"])
    base = Path(os.environ.get("XDG_STATE_HOME") or Path.home() / ".local/state")
    return base / "shantytown" / "verdict-signer.pk8"


def _seed_of(raw: bytes) -> bytes:
    if raw.startswith(_PKCS8_V2) and len(raw) == 85 and raw[48:53] == _PKCS8_PUB:
        seed = raw[16:48]
        if raw[53:] != public_key(seed):
            raise VerdictError("signing key file is inconsistent (public half does not match)")
        return seed
    if raw.startswith(_PKCS8_V1) and len(raw) == 48:
        return raw[16:48]
    raise VerdictError("signing key file is not an ed25519 PKCS#8 key")


def load_or_generate(path: Path) -> bytes:
    """The signer's 32-byte seed. Generated (0600, O_EXCL) on first use, like
    quipu's verifier.pk8; useless to anyone until a human registers its public key."""
    path = Path(path)
    if path.is_symlink():
        raise VerdictError(f"signing key {path} is a symlink; refused")
    if not path.exists():
        path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
        seed = secrets.token_bytes(32)
        fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        with os.fdopen(fd, "wb") as fh:
            fh.write(_PKCS8_V2 + seed + _PKCS8_PUB + public_key(seed))
        return seed
    if path.stat().st_mode & 0o077:
        raise VerdictError(f"signing key {path} is readable by others; chmod 600 it")
    return _seed_of(path.read_bytes())


# --- the record -----------------------------------------------------------------

def pr_iri(node_id: str) -> str:
    """camayoc github_ingress.node_name: the same node chaski's facts are about."""
    if _NODE.fullmatch(node_id or ""):
        return f"{ontology_base()}github.{node_id}"
    return f"{ontology_base()}github.b" + hashlib.sha256((node_id or "").encode()).hexdigest()[:32]


def forgejo_pr_node(repo: str, number: int) -> str:
    """Forgejo's PR create and read return no GraphQL node_id, so authorship
    keyed only on node_id was never written for a Forgejo PR and every such
    publication reported "NOT recorded". (forge, repo, number) is what any
    Forgejo reader already holds; pr_iri hashes it like any non-GitHub key."""
    return f"forgejo:{repo}#{number}"


def review_node(info: dict, *, forge: str | None, repo: str, number: int) -> str:
    """The PR key a review verdict is recorded and read under: the forge's
    node_id when the reply carries one, else the same (forge, repo, number)
    key Forgejo authorship uses, so the author check and the reviewer's
    approval meet on one IRI. A Forgejo review wrote no verdict record while
    this was node_id only. Empty means a GitHub reply is malformed."""
    node = (info or {}).get("node_id")
    if isinstance(node, str) and node:
        return node
    return forgejo_pr_node(repo, number) if (provider := providers.lookup(forge)) and provider.synthetic_node else ""


def outcome_word(verdict: str | None) -> str | None:
    word = (verdict or "").strip().lower()
    return "approve" if word in APPROVE_WORDS else "changes" if word in CHANGES_WORDS else None


def now_stamp(now: float) -> str:
    return time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(now))


@dataclass(frozen=True)
class GateApproval:
    repo: str
    pr: int
    pr_node: str
    head: str
    outcome: str            # approve | changes
    by: str                 # the reviewing agent
    recorded_at: str        # YYYY-MM-DDTHH:MM:SSZ
    evidence: str = ""      # link to the review (the PR comment)
    author_agent: str | None = None

    def check(self) -> None:
        if not _REPO.fullmatch(self.repo or "") or not isinstance(self.pr, int) or self.pr < 1:
            raise VerdictError("repo must be owner/name and pr a positive number")
        if not _SHA.fullmatch(self.head or ""):
            raise VerdictError("head must be the full 40-hex SHA that was reviewed")
        if self.outcome not in SIGNED_OUTCOME:
            raise VerdictError("outcome must be approve or changes")
        if not _AGENT.fullmatch(self.by or ""):
            raise VerdictError("by must be an agent name")
        if self.author_agent is not None and not _AGENT.fullmatch(self.author_agent):
            raise VerdictError("author agent must be an agent name")
        if not self.pr_node:
            raise VerdictError("the PR's forge node id is required")
        if not _STAMP.fullmatch(self.recorded_at or ""):
            raise VerdictError("recorded_at must be YYYY-MM-DDTHH:MM:SSZ")
        if any(c in (self.evidence or "") for c in '\n\r"\\<>'):
            raise VerdictError("evidence must be a plain link")
        if self.author_agent and self.author_agent.lower() == self.by.lower():
            raise VerdictError("the PR's author agent cannot review it")

    @property
    def pr_iri(self) -> str:
        return pr_iri(self.pr_node)

    def _suffix(self) -> str:
        return hashlib.sha256(
            f"{self.pr_iri}|{self.head}|{self.by}|{self.recorded_at}".encode()).hexdigest()[:32]

    @property
    def iri(self) -> str:
        return f"{ontology_base()}gate_approval.{self._suffix()}"

    @property
    def verdict_iri(self) -> str:
        return f"{ontology_base()}gate_verdict.{self._suffix()}"

    def evidence_hash(self) -> str:
        """Every GateApproval field, so the signature over it seals them all."""
        fields = (("repo", self.repo), ("pr", str(self.pr)), ("pr_iri", self.pr_iri),
                  ("head", self.head), ("outcome", self.outcome), ("by", self.by),
                  ("author_agent", self.author_agent or ""), ("evidence", self.evidence or ""),
                  ("recorded_at", self.recorded_at))
        canon = "aegis-gate-approval-v1\n" + "".join(f"{k}={v}\n" for k, v in fields)
        return "sha256:" + hashlib.sha256(canon.encode()).hexdigest()

    def message(self, verifier: str) -> bytes:
        return verdict_message(PREDICATE_ID, self.iri, SIGNED_OUTCOME[self.outcome],
                               self.evidence_hash(), TIER, verifier)

    def turtle(self, verifier: str | None = None, signature: str | None = None) -> str:
        """Both nodes. Without a signature only the GateApproval is built: that
        is all a forger without the key can honestly write."""
        self.check()
        lit = json.dumps
        gate = ["a aegis:GateApproval", f"aegis:aboutGitHubEntity <{self.pr_iri}>",
                f"aegis:commitSha {lit(self.head)}", f"aegis:outcome {lit(self.outcome)}",
                f"aegis:by {lit(self.by)}", f"aegis:recordedAt {lit(self.recorded_at)}",
                f"aegis:evidenceHash {lit(self.evidence_hash())}"]
        if self.evidence:
            gate.append(f"aegis:evidence {lit(self.evidence)}")
        if self.author_agent:
            gate.append(f"aegis:authorAgent {lit(self.author_agent)}")
        out = f"@prefix aegis: <{ontology_base()}> .\n<{self.iri}> " + " ;\n    ".join(gate) + " .\n"
        if signature is not None:
            ver = ["a aegis:Verdict", f"aegis:predicateId {lit(PREDICATE_ID)}",
                   f"aegis:targetRef {lit(self.iri)}",
                   f"aegis:outcome {lit(SIGNED_OUTCOME[self.outcome])}",
                   f"aegis:evidenceHash {lit(self.evidence_hash())}", f"aegis:tier {lit(TIER)}",
                   f"aegis:verifier {lit(verifier)}", f"aegis:signature {lit(signature)}"]
            out += f"<{self.verdict_iri}> " + " ;\n    ".join(ver) + " .\n"
        return out


def signed_turtle(record: GateApproval, *, seed: bytes, verifier: str) -> str:
    record.check()
    if not verifier or any(c in verifier for c in '"\\\n|<>'):
        raise VerdictError("verifier must be a plain key id")
    return record.turtle(verifier, sign(seed, record.message(verifier)).hex())


# --- Quipu transport (injected in tests) ----------------------------------------

# aegis-n0wc R1: a slow verify must not read as "no approval". Quipu's
# /verdict/verify p90 reached 27 s under the writer-lock mix (11-27 18Z) and its
# top finite latency bucket is 30 s, so the old 15 s turned valid approvals into
# "verdict source unreadable" (the shantytown#808 merge). A timeout or any error
# is still NOT approved: only the wait changes, never the fail-closed reading.
VERIFY_TIMEOUT_S = 60.0


class Quipu:
    """The three calls this needs, over Quipu's public REST surface."""

    def __init__(self, server: str, *, timeout: float = VERIFY_TIMEOUT_S,
                 client: str = "st-gate-verdict"):
        self.server, self.timeout, self.client = server.rstrip("/"), timeout, client

    def _post(self, path: str, body: dict, headers: dict) -> dict:
        req = urllib.request.Request(self.server + path, data=json.dumps(body).encode(),
                                     headers={**headers, "X-Quipu-Client": self.client},
                                     method="POST")
        try:
            with urllib.request.urlopen(req, timeout=self.timeout) as resp:
                out = json.loads(resp.read(4_000_001))
        except (urllib.error.URLError, OSError, ValueError) as exc:
            raise VerdictError(f"quipu {path} failed: {exc}") from exc
        if not isinstance(out, dict) or out.get("error"):
            raise VerdictError(f"quipu {path} refused: {str(out)[:200]}")
        return out

    def query(self, sparql: str, *, graph: str | None = None) -> list[dict]:
        from .quipu import request_headers
        body = {"query": sparql, "verbose": True}
        if graph is not None:
            body["graph"] = graph
        out = self._post("/query", body, request_headers())
        if out.get("truncated") or not isinstance(out.get("rows"), list):
            raise VerdictError("quipu /query answer incomplete")
        return out["rows"]

    def knot(self, turtle: str, graph: str | None) -> None:
        from . import quipu_auth
        try:
            headers = quipu_auth.write_headers(self.server)
        except quipu_auth.CredentialRefused as exc:
            raise VerdictError(str(exc)) from None
        body = {"turtle": turtle, **({"graph": graph} if graph else {})}
        out = self._post("/knot", body, headers)
        if out.get("conforms") is False:   # a SHACL refusal has no "error" key (aegis-0v97)
            issues = "; ".join(f"{i.get('path', '?')}: {i.get('message', '?')}"
                               for i in (out.get("issues") or [])[:3])
            raise VerdictError(f"quipu refused the record (SHACL): {issues or out}")

    def verify(self, payload: dict) -> dict:
        from .quipu import request_headers
        return single_flight_verify(
            payload, lambda: self._post("/verdict/verify", payload, request_headers()))


# Quipu recycle #138: four st processes on one host each POSTed /verdict/verify
# at once, and every verify peaks at 0.7-1.4 GB on the server. An in-process
# mutex cannot see the other processes, so the host serialises on a flock under
# the st state dir. A waiter that gives up raises VerdictError, which every
# caller already reads as "not approved": queueing never skips a check and never
# turns into a trusted answer.
VERIFY_WAIT_S = 120.0
_METRICS_MAX_BYTES = 1_000_000


class _Flight:
    def __init__(self):
        self.done = threading.Event()
        self.answer: dict | None = None


# Identical verifies coalesce only inside one process, in memory. An earlier
# cut shared answers through files in the user-writable state dir, so any
# same-uid process could plant {"trusted": true} for a payload and skip Quipu's
# registration and revocation check. Nothing on disk stands in for a Quipu
# trust answer; across processes the flock only serialises.
_FLIGHTS: dict[str, _Flight] = {}
_FLIGHTS_GUARD = threading.Lock()


def verify_state_dir() -> Path:
    return Path(os.environ.get("XDG_STATE_HOME") or Path.home() / ".local/state") / "shantytown"


def _alive(pid: int) -> bool:
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except OSError:
        return True
    return True


def _waiters(tickets: Path, mine: Path) -> int:
    """Other live processes queued or in flight; a killed waiter's ticket is pruned."""
    count = 0
    for t in tickets.iterdir():
        if t == mine:
            continue
        try:
            pid = int(t.name.split("-", 1)[0])
        except ValueError:
            continue
        if _alive(pid):
            count += 1
        else:
            t.unlink(missing_ok=True)
    return count


def _record(state: Path, line: dict) -> None:
    import sys
    metrics = state / "verdict-verify.jsonl"
    try:
        if metrics.exists() and metrics.stat().st_size > _METRICS_MAX_BYTES:
            metrics.replace(metrics.with_suffix(".jsonl.1"))
        with metrics.open("a") as fh:
            fh.write(json.dumps(line, sort_keys=True) + "\n")
    except OSError:
        pass
    if line["waiters"] or line["outcome"] != "verified":
        print("st gate verdict: verify " + " ".join(f"{k}={line[k]}" for k in sorted(line)),
              file=sys.stderr)


def single_flight_verify(payload: dict, call, *, state: Path | None = None,
                         wait: float | None = None, clock=time.monotonic) -> dict:
    """Run `call` (one POST /verdict/verify) with at most one in flight per host.

    A byte-identical payload already in flight in this process waits for that
    answer instead of asking again. Raises VerdictError when the bounded wait
    expires: fail closed, like any other unreadable verify."""
    state = state or verify_state_dir()
    wait = VERIFY_WAIT_S if wait is None else wait
    key = hashlib.sha256(json.dumps(payload, sort_keys=True).encode()).hexdigest()
    started = clock()
    with _FLIGHTS_GUARD:
        flight = _FLIGHTS.get(key)
        leader = flight is None
        if leader:
            flight = _FLIGHTS[key] = _Flight()
    if not leader:
        # The leader's own wait and HTTP timeout bound it; a follower that
        # outlives both, or whose leader failed, asks for itself under the lock.
        if flight.done.wait(wait + VERIFY_TIMEOUT_S) and flight.answer is not None:
            state.mkdir(parents=True, exist_ok=True)
            _record(state, {"target": str(payload.get("target_ref", ""))[:200], "waiters": 0,
                            "wait_ms": int((clock() - started) * 1000), "outcome": "coalesced"})
            return flight.answer
        return _locked_verify(payload, call, state=state,
                              wait=max(0.0, wait - (clock() - started)), clock=clock)
    try:
        flight.answer = _locked_verify(payload, call, state=state, wait=wait, clock=clock)
        return flight.answer
    finally:
        with _FLIGHTS_GUARD:
            _FLIGHTS.pop(key, None)
        flight.done.set()


def _locked_verify(payload: dict, call, *, state: Path, wait: float, clock) -> dict:
    import fcntl
    state.mkdir(parents=True, exist_ok=True)
    tickets = state / "verdict-verify.waiters"
    tickets.mkdir(exist_ok=True)
    ticket = tickets / f"{os.getpid()}-{secrets.token_hex(4)}"
    ticket.touch()
    started = clock()
    line = {"target": str(payload.get("target_ref", ""))[:200], "waiters": 0}
    try:
        line["waiters"] = _waiters(tickets, ticket)
        with (state / "verdict-verify.lock").open("a") as lock:
            delay = 0.01
            while True:
                try:
                    fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
                    break
                except BlockingIOError:
                    if clock() - started >= wait:
                        line.update(outcome="timeout", wait_ms=int((clock() - started) * 1000))
                        _record(state, line)
                        raise VerdictError(
                            f"quipu /verdict/verify not attempted: another verify on this host "
                            f"held the single-flight lock past {wait:.0f}s") from None
                    time.sleep(min(delay, max(0.0, wait - (clock() - started))))
                    delay = min(delay * 2, 0.25)
            try:
                line["wait_ms"] = int((clock() - started) * 1000)
                try:
                    answer = call()
                except VerdictError:
                    line["outcome"] = "failed"
                    _record(state, line)
                    raise
                line["outcome"] = "verified"
                _record(state, line)
                return answer
            finally:
                fcntl.flock(lock, fcntl.LOCK_UN)
    finally:
        ticket.unlink(missing_ok=True)


def write(record: GateApproval, *, quipu, graph: str | None, seed: bytes, verifier: str) -> str:
    """Sign and store one verdict record; returns the GateApproval IRI."""
    quipu.knot(signed_turtle(record, seed=seed, verifier=verifier), graph)
    return record.iri


def write_authorship(*, quipu, graph: str | None, node_id: str, agent: str) -> str:
    """`<PR> aegis:authoredByAgent "<agent>"`: lets chaski and the merge gate
    tell the PR's author agent from its reviewer under one GitHub login."""
    if not _AGENT.fullmatch(agent or ""):
        raise VerdictError("author agent must be an agent name")
    iri = pr_iri(node_id)
    quipu.knot(f"@prefix aegis: <{ontology_base()}> .\n<{iri}> aegis:authoredByAgent {json.dumps(agent)} .\n",
               graph)
    return iri


# --- the trust root: human-pinned signer keys ------------------------------------
#
# Review #408: quipu's /verdict/verify trusts ANY `aegis:VerifierRegistration`
# in ROOT, and an agent can write one (measured: a reviewer enrolled its own key
# with one unsigned write and the gate approved). So Quipu's "trusted" is never
# enough here. The signer's public key must ALSO be pinned in a file only root
# can write (the advise-signing policy pattern): a human sets it with sudo, and
# no agent, author or reviewer, can add a key. The signature is checked locally
# against that pinned key, so a registration in Quipu cannot widen trust.

TRUSTED_SIGNERS_PATH = Path("/etc/shantytown/verdict-signers.json")
TRUSTED_SIGNERS_OWNER = 0
_HEX_KEY = re.compile(r"[0-9a-f]{64}")


def trusted_signers(path: Path | None = None, owner: int | None = None) -> dict:
    """Operator pins or {} on invalid/untrusted input. V1 retains legacy host
    public keys; V2 also permits scoped per-job pins validated below. A job key
    may not alias another signer in a V2 file. No registration is performed."""
    from .advise_signing import _read
    path = TRUSTED_SIGNERS_PATH if path is None else Path(path)
    owner = TRUSTED_SIGNERS_OWNER if owner is None else owner
    try:
        doc = json.loads(_read(path, owner, 1024 * 1024))
    except (OSError, ValueError):
        return {}
    signers = doc.get("signers") if isinstance(doc, dict) and doc.get("version") in (1, 2) else None
    if not isinstance(signers, dict) or len(signers) > 2048:
        return {}
    if doc['version'] == 1:
        return {k: v for k, v in signers.items()
                if isinstance(k, str) and k and isinstance(v, str) and _HEX_KEY.fullmatch(v)}
    checked = {}
    keys = set()
    for name, pin in signers.items():
        if not isinstance(name, str) or not name:
            return {}
        if isinstance(pin, str) and _HEX_KEY.fullmatch(pin) and not name.startswith('st-job-verifier.'):
            public = pin
        elif valid_job_pin(name, pin):
            public = pin['public_key']
        else:
            return {}
        if public in keys:
            return {}  # a job key must not acquire another signer's authority
        keys.add(public)
        checked[name] = pin
    return checked


def reconcile_signers(*, quipu, signers: dict, dry_run: bool = False) -> list[str]:
    """Publish operator-pinned public keys, without granting trust-root authority.

    A conflicting registration is an operator decision, never an automatic key
    rotation. Reads precede every write so a later invocation can reconcile a
    committed write whose reply was lost without duplicating it.
    """
    lines = []
    for signer, pin in sorted(signers.items()):
        public = pin.get("public_key") if isinstance(pin, dict) else pin
        if (not isinstance(signer, str) or not _AGENT.fullmatch(signer)
                or not isinstance(public, str) or not _HEX_KEY.fullmatch(public)
                or isinstance(pin, dict) and not valid_job_pin(signer, pin)):
            raise VerdictError("invalid pinned verdict signer")
        query = (f"PREFIX a: <{ontology_base()}> SELECT ?registration ?key ?predicate WHERE {{ "
                 f"?registration a a:VerifierRegistration ; a:verifier {json.dumps(signer)} . "
                 "OPTIONAL { ?registration a:publicKey ?key } "
                 "OPTIONAL { ?registration a:attests ?predicate } } LIMIT 4097")

        def matches(rows):
            if len(rows) >= 4097:
                raise VerdictError(f"{signer}: registration inventory incomplete")
            if rows and any(_cell(row, "key") != public for row in rows):
                raise VerdictError(f"{signer}: registered public key conflicts with operator pin")
            return any(_cell(row, "predicate") == PREDICATE_ID for row in rows)

        rows = quipu.query(query)
        if matches(rows):
            lines.append(f"{signer}: registration verified; trust-root endorsement unchanged")
            continue
        if rows:
            raise VerdictError(f"{signer}: existing registration does not attest {PREDICATE_ID}; operator action required")
        if dry_run:
            lines.append(f"{signer}: would register operator-pinned public key")
            continue
        # The identity includes the pin so a later rotation cannot silently
        # modify a registration that a human has already endorsed.
        digest = hashlib.sha256(f"{signer}|{public}".encode()).hexdigest()
        iri = ontology_base() + "verdict-signer-registration-" + digest
        turtle = (f"@prefix a: <{ontology_base()}> .\n"
                  "@prefix xsd: <http://www.w3.org/2001/XMLSchema#> .\n"
                  f"<{iri}> a a:VerifierRegistration ; "
                  f"a:verifier {json.dumps(signer)} ; a:publicKey {json.dumps(public)} ; "
                  f"a:attests {json.dumps(PREDICATE_ID)} ; a:validFrom {json.dumps(now_stamp(time.time()))}^^xsd:dateTime .\n")
        quipu.knot(turtle, None)  # ROOT, through the bearer/provenance/SHACL write path.
        if not matches(quipu.query(query)):
            raise VerdictError(f"{signer}: registration write acknowledged but read-back unproved")
        lines.append(f"{signer}: registration created and verified; human trust-root endorsement remains separate")
    return lines


def valid_job_pin(name, pin):
    """A registered per-job key is authority for one reviewer and PR head only."""
    return (isinstance(pin, dict) and set(pin) == {'public_key', 'principal', 'repo', 'pr', 'pr_node', 'head', 'author_agent'}
            and isinstance(pin['principal'], str) and _is_job_name(pin['principal'], 'review')
            and name == 'st-job-verifier.' + pin['principal']
            and isinstance(pin['public_key'], str) and _HEX_KEY.fullmatch(pin['public_key'])
            and isinstance(pin['repo'], str) and _REPO.fullmatch(pin['repo'])
            and type(pin['pr']) is int and pin['pr'] > 0
            and isinstance(pin['pr_node'], str) and _NODE.fullmatch(pin['pr_node'])
            and isinstance(pin['head'], str) and _SHA.fullmatch(pin['head'])
            and isinstance(pin['author_agent'], str) and _AGENT.fullmatch(pin['author_agent'])
            and pin['author_agent'].lower() != pin['principal'].lower())


# --- reading: the merge gate's approval source ----------------------------------

def _cell(row: dict, key: str) -> str | None:
    value = row.get(key)
    if isinstance(value, dict):
        value = value.get("value")
    return None if value is None else str(value)


def _local(value: str | None) -> str | None:
    if value is None:
        return None
    if value.startswith("http"):
        value = value.rstrip("/").rsplit("/", 1)[-1].rsplit("#", 1)[-1]
    elif value.startswith("aegis:"):
        value = value[len("aegis:"):]
    return value.lower() or None


def _graph(graph: str) -> str:
    if not graph or any(c in graph for c in ' <>"{}|\\^`\n'):
        raise VerdictError("verdict records are read from ONE configured graph IRI")
    return graph


def gates_query(pr: str, head: str, graph: str) -> str:
    # GateApproval is now published (quipu ns), so a record typed with either
    # spelling is read. aboutGitHubEntity, recordedAt, authorAgent and evidence
    # have no published w3id term yet: they stay exact historical reads.
    classes = ", ".join("<" + iri + ">" for iri in (*aliases("GateApproval"), *aliases("Decision")))
    return (f"SELECT (STR(?v) AS ?gate) ?outcome ?by ?at ?author ?evidence WHERE {{ GRAPH <{_graph(graph)}> {{ "
            f"?v a ?t ; <{ontology_base()}aboutGitHubEntity> <{pr}> ; <{ontology_base()}recordedAt> ?at . "
            + pattern("?v", "commitSha", json.dumps(head)) + pattern("?v", "outcome", "?outcome")
            + pattern("?v", "by", "?by")
            + f"OPTIONAL {{ ?v <{ontology_base()}authorAgent> ?author }} OPTIONAL {{ ?v <{ontology_base()}evidence> ?evidence }} "
            + f"FILTER(?t IN ({classes})) }} }}")


#: More heads than this with verdict records cannot be read as one history.
HISTORY_HEADS = 32


def heads_query(pr: str, graph: str) -> str:
    """Every head that has a verdict record about the PR."""
    classes = ", ".join("<" + iri + ">" for iri in (*aliases("GateApproval"), *aliases("Decision")))
    return (f"SELECT DISTINCT ?head WHERE {{ GRAPH <{_graph(graph)}> {{ "
            f"?v a ?t ; <{ontology_base()}aboutGitHubEntity> <{pr}> . "
            + pattern("?v", "commitSha", "?head")
            + f"FILTER(?t IN ({classes})) }} }} LIMIT {HISTORY_HEADS + 1}")


def history(quipu, *, repo: str, pr: int, node_id: str, graph: str, signers: dict,
            current: str | None = None, current_state: dict | None = None) -> list[dict]:
    """Each counted verdict on the PR at ANY head: {verdict, head, at, by}.

    Every head is read through approval(), so the rules for trust, vetoes and
    the author agent are the same as for the current head; `current_state`, the
    caller's approval() of `current`, is reused rather than verified twice.
    Raises VerdictError when the heads cannot be listed completely."""
    heads = sorted({_cell(r, "head") for r in quipu.query(heads_query(pr_iri(node_id), graph))} - {None})
    if len(heads) > HISTORY_HEADS:
        raise VerdictError(f"more than {HISTORY_HEADS} heads carry verdicts; history is unproved")
    rows = []
    for head in heads:
        if not _SHA.fullmatch(head):
            continue
        state = (current_state if head == current and current_state is not None else
                 approval(quipu, repo=repo, pr=pr, node_id=node_id, head=head, graph=graph,
                          signers=signers))
        # A superseded veto stays in the history: ruling B orders it itself.
        for word in (*state["approvals"], *state["blocking"], *state.get("superseded", ())):
            rows.append({"verdict": word["verdict"], "head": head, "at": word["at"], "by": word["by"]})
    return rows


def verdicts_query(gates: list[str], graph: str) -> str:
    values = " ".join(json.dumps(g) for g in gates)
    return (f"SELECT (STR(?ver) AS ?verdict) ?target ?verifier ?sig WHERE {{ VALUES ?target {{ {values} }} "
            f"GRAPH <{_graph(graph)}> {{ " + pattern("?ver", "targetRef", "?target")
            + pattern("?ver", "predicateId", json.dumps(PREDICATE_ID))
            + pattern("?ver", "verifier", "?verifier") + pattern("?ver", "signature", "?sig") + "} }")


def authors_query(pr: str, graph: str) -> str:
    return ("PREFIX aegis: <%s> SELECT ?agent WHERE { GRAPH <%s> { <%s> aegis:authoredByAgent ?agent } }"
            % (ontology_base(), _graph(graph), pr))


def author_agent(quipu, node_id: str, *, graph: str) -> str | None:
    """The PR's declared author agent, from the configured graph only; None
    when absent OR ambiguous."""
    agents = {_local(_cell(r, "agent"))
              for r in quipu.query(authors_query(pr_iri(node_id), graph))}
    agents.discard(None)
    return next(iter(agents)) if len(agents) == 1 else None


# Rollback switch for the supersession rule in approval(). On by the lead's
# ruling: a later trusted non-author approval of a head supersedes another
# reviewer's earlier REQUEST CHANGES on it. Off restores "any reviewer's
# veto blocks", the rule that held #1419's approved head forever.
SUPERSEDE_ENV = "SHANTY_VERDICT_APPROVAL_SUPERSEDES"


def approval_supersedes() -> bool:
    """SUPERSEDE_ENV, on unless explicitly 0/off/false/no. Read from the
    environment only: every st command already carries deployment [env] into
    it (deployment.command_environment), and approval() is also called inside
    sandboxed adapters that must not load or resolve a deployment root."""
    value = (os.environ.get(SUPERSEDE_ENV) or "").strip().lower()
    return value not in ("0", "off", "false", "no")


def approval(quipu, *, repo: str, pr: int, node_id: str, head: str, graph: str,
             signers: dict, supersede: bool | None = None) -> dict:
    """The verified agent-verdict approval state of exactly `head`.

    The rules are chaski #49's (`github_routes.approval`), plus the signature:
    only records Quipu reports `trusted` can approve; valid `changes` records
    veto regardless of signer trust so attended approvals cannot bypass them.
    A verdict by the PR's author agent never counts; each other agent's
    latest word on the head
    counts; an approval with no `changes` approves; an unknown author agent
    approves nothing (fail closed). Raises VerdictError when Quipu cannot be
    read, which the caller treats as "not approved". With `supersede` (default
    approval_supersedes()), a `changes` recorded strictly before the newest
    trusted approval of the head no longer blocks; it is listed as superseded.

    Trust is BOTH Quipu's `trusted` and a valid signature under a key pinned in
    `signers` (trusted_signers()), whose id is not an agent in this PR. Every
    record is read from the one configured `graph`, never any named graph."""
    if not _SHA.fullmatch(head or ""):
        raise VerdictError("head must be the full 40-hex SHA")
    gates = {}
    for r in quipu.query(gates_query(pr_iri(node_id), head, graph)):
        gate = _cell(r, "gate")
        if gate:
            if gate in gates and gates[gate] != r:
                raise VerdictError("gate has conflicting canonical/legacy evidence")
            gates[gate] = r
    signed: dict[str, list[dict]] = {}
    if gates:
        for r in quipu.query(verdicts_query(sorted(gates), graph)):
            signed.setdefault(_cell(r, "target") or "", []).append(r)
    declared = author_agent(quipu, node_id, graph=graph)
    ignored, words, stated_authors = [], {}, set()
    for gate, r in sorted(gates.items()):
        author = _cell(r, "author")
        record = GateApproval(repo=repo, pr=pr, pr_node=node_id, head=head,
                              outcome=outcome_word(_cell(r, "outcome")) or "",
                              by=_cell(r, "by") or "", recorded_at=_cell(r, "at") or "",
                              evidence=_cell(r, "evidence") or "", author_agent=author)
        try:
            record.check()
        except VerdictError as exc:
            ignored.append({"record": gate, "why": f"malformed: {exc}"})
            continue
        if record.iri != gate:
            ignored.append({"record": gate, "why": "its IRI does not match its fields"})
            continue
        trusted, why_not = False, "no trusted signature (unsigned, forged, or the signer is not registered)"
        for v in signed.get(gate, []):
            verifier, sig = _cell(v, "verifier") or "", _cell(v, "sig") or ""
            pinned = signers.get(verifier)
            if pinned is None:
                why_not = f"signer {verifier!r} is not pinned in {TRUSTED_SIGNERS_PATH}"
                continue
            if verifier.lower() in {record.by.lower(), (author or "").lower(), (declared or "")}:
                why_not = "the signer id is an agent of this PR"
                continue
            try:
                if isinstance(pinned, dict):
                    if (not valid_job_pin(verifier, pinned) or declared != pinned['author_agent'].lower()
                            or any(pinned[key] != getattr(record, field) for key, field in
                                   (('principal', 'by'), ('repo', 'repo'), ('pr', 'pr'),
                                    ('pr_node', 'pr_node'), ('head', 'head'), ('author_agent', 'author_agent')))):
                        why_not = 'job signer is outside its pinned reviewer/PR/head scope'
                        continue
                    public = pinned['public_key']
                elif verifier.startswith('st-job-verifier.'):
                    why_not = 'job signer requires an explicit scoped pin'
                    continue
                else:
                    public = pinned
                ok = verify(bytes.fromhex(public), record.message(verifier), bytes.fromhex(sig))
            except ValueError:
                ok = False
            if not ok:
                why_not = "signature does not verify under the pinned key"
                continue
            answer = quipu.verify({
                "predicate_id": PREDICATE_ID, "target_ref": gate,
                "outcome": SIGNED_OUTCOME[record.outcome],
                "evidence_hash": record.evidence_hash(), "tier": TIER,
                "verifier": verifier, "signature": sig,
                "verdict": _cell(v, "verdict") or ""})
            if answer.get("trusted") is True:
                trusted = True
                break
            reason = answer.get("untrusted_reason")
            # Only expose a bounded reason code, never arbitrary server payloads.
            suffix = (f" ({reason})" if isinstance(reason, str)
                      and re.fullmatch(r"[a-z][a-z0-9-]{0,79}", reason) else "")
            why_not = "quipu does not report the recorded signature as trusted" + suffix
        if not trusted:
            ignored.append({"record": gate, "why": why_not})
            # Attended approvals can arm without signer trust. Apply the same
            # trust posture to vetoes or an unregistered reviewer disappears.
            if record.outcome != "changes":
                continue
        if author:
            stated_authors.add(author.lower())
        key = record.by.lower()
        if key not in words or record.recorded_at >= words[key]["at"]:
            words[key] = {"by": key, "verdict": record.outcome, "at": record.recorded_at,
                          "record": gate}
    the_author = declared or (next(iter(stated_authors)) if len(stated_authors) == 1 else None)
    if the_author and the_author in words:
        ignored.append({"record": words.pop(the_author)["record"], "why": "by the PR's author agent"})
    approvals = [w for w in words.values() if w["verdict"] == "approve"]
    # The newest word on this head wins across reviewers, as ruling B already
    # reads verdicts (outstanding_change_request). Each review job signs under
    # its own name, so per-reviewer latest words left an earlier job's REQUEST
    # CHANGES vetoing a later job's APPROVE of the same head forever (#1419).
    # Only a trusted, non-author approval reaches `approvals`, and a tie keeps
    # the veto. SUPERSEDE_ENV off: every veto blocks.
    if supersede is None:
        supersede = approval_supersedes()
    newest_approval = max((w["at"] for w in approvals), default="") if supersede else ""
    changes = [w for w in words.values() if w["verdict"] == "changes"]
    blocking = [w for w in changes if w["at"] >= newest_approval]
    return {"approved": bool(approvals) and not blocking and the_author is not None,
            "approvals": approvals, "blocking": blocking,
            "superseded": [w for w in changes if w not in blocking],
            "author_agent": the_author,
            "author_agent_unknown": the_author is None, "ignored": ignored}


def lane_release_argv(base: list[str], request_id: str, outcome: str) -> list[str]:
    """chaski-github-work's `lane release` (chaski #49), for a merge job that
    ended without merging. `base` is the configured command prefix."""
    if not re.fullmatch(r"[0-9a-f]{64}", request_id or ""):
        raise VerdictError("lane release needs the work request's 64-hex request_id")
    if outcome not in ("blocked", "failed", "stopped", "closed", "merged"):
        raise VerdictError(f"unknown lane outcome {outcome!r}")
    return [*base, "lane", "release", "--request", request_id, "--outcome", outcome]


def work_request(description: str | None) -> dict | None:
    """The chaski work request JSON a routed seeds item carries in its body
    (chaski #49 handoff contract), or None."""
    if not description:
        return None
    start = description.find("{")
    while start != -1:
        try:
            obj, _end = json.JSONDecoder().raw_decode(description[start:])
        except ValueError:
            obj = None
        if isinstance(obj, dict) and obj.get("schema") == "chaski.github.work-request/v1":
            return obj
        start = description.find("{", start + 1)
    return None


def _is_job_name(name, *kinds):
    """The shared allocated-job-name rule (aegis-j91); imported lazily, no cycle."""
    from .ephemeral import is_job_name
    return is_job_name(name, *kinds)
