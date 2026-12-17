"""Declare ONE Chaski scheduled job as one ``quipu:ScheduledJob`` node.

Chaski (``quipu_scheduled_jobs.py``, docs/quipu-scheduled-jobs.md) fires a job
only when the operator pinned its label to ``job_digest`` of the canonical
fields and an unambiguous ``enabled true`` is served. This module writes the
node with ``enabled false``, prints that digest for the operator to pin, and
reads the node back with Chaski's own loader query, so the pin is computed from
what Quipu serves rather than from what we meant to write. Enabling a job is a
separate, reviewed change; nothing here enables or fires anything.

The terms and the digest are copied from Chaski, not imported: Chaski is not a
dependency of this package. ``tests/test_jobs_scheduled_declare.py`` pins a
vector computed by Chaski's own ``job_digest``, so a drift on either side fails
there instead of producing a pin that never matches.
"""
from __future__ import annotations

import hashlib
import json
import re
import urllib.error
import urllib.request
from dataclasses import dataclass
from datetime import datetime
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from .quipu import request_headers, resolve_server
from .quipu_jobs import (MAX_BYTES, JobRefused, JobsUnavailable, _http_error_detail,
                         _turtle_string)

CORE = "https://w3id.org/intigraph/camayoc/core/ns#"
QUIPU = "https://w3id.org/intigraph/quipu/ns#"
SCHEMA = "https://schema.org/"
RDF_TYPE = "http://www.w3.org/1999/02/22-rdf-syntax-ns#type"
RDFS_LABEL = "http://www.w3.org/2000/01/rdf-schema#label"
SCHEDULED_JOB = QUIPU + "ScheduledJob"
JOB_PREFIX = "urn:shantytown:scheduled-job:"

# Field -> predicate, exactly Chaski's DEFAULT_TERMS for the declaration.
TERMS = {
    "label": RDFS_LABEL,
    "owner": QUIPU + "owner",
    "repeatFrequency": SCHEMA + "repeatFrequency",
    "startDate": SCHEMA + "startDate",
    "timezone": SCHEMA + "scheduleTimezone",
    "nextDeadline": CORE + "nextDeadline",
    "graceSeconds": CORE + "graceSeconds",
    "host": CORE + "hostScope",
    "workflow": CORE + "assignsWorkflow",
    "workflowVersion": CORE + "workflowVersion",
    "workflowDigest": CORE + "workflowDigest",
    "focus": CORE + "focus",
    "params": CORE + "params",
    "enabled": CORE + "enabled",
    "shadow": CORE + "shadow",
}
# A change to any of these changes the digest, so the operator must re-pin.
DIGEST_FIELDS = ("label", "owner", "repeatFrequency", "startDate", "timezone", "nextDeadline",
                 "graceSeconds", "host", "workflow", "workflowVersion", "workflowDigest",
                 "focus", "params")
IRI_FIELDS = {"focus"}

_IRI = re.compile(r"[A-Za-z][A-Za-z0-9+.-]*:[^\s<>\"{}|^`\\]+")
_SHA256 = re.compile(r"[0-9a-f]{64}")
_NAME = re.compile(r"[a-z0-9][a-z0-9_-]{0,63}")
_HOST = re.compile(r"[A-Za-z0-9][A-Za-z0-9_.-]{0,63}")
_PARAM = re.compile(r"[A-Za-z_][A-Za-z0-9_]{0,63}")
_WORKFLOW = re.compile(r"[A-Za-z0-9][A-Za-z0-9_.-]{0,127}")
_DURATION = re.compile(r"P(?:(\d+)W)?(?:(\d+)D)?(?:T(?:(\d+)H)?(?:(\d+)M)?(?:(\d+)S)?)?")
MIN_PERIOD_S = 60
MAX_GRACE_S = 7 * 86400
MAX_ROWS = 2000


def job_digest(fields: dict) -> str:
    """Chaski's job_digest, byte for byte: the pin the operator sets."""
    canon = {k: fields.get(k, "") for k in DIGEST_FIELDS}
    raw = json.dumps(canon, sort_keys=True, separators=(",", ":"), ensure_ascii=True)
    return hashlib.sha256(raw.encode("ascii")).hexdigest()


def period_seconds(text: str) -> int:
    """Chaski's accepted ISO 8601 duration: weeks..seconds, no months or years.
    Whole days are counted as 86400s here only to check the 60s floor."""
    m = _DURATION.fullmatch(text or "")
    if not m or text in ("P", "PT") or text.endswith("T"):
        raise JobRefused(f"--every {text!r}: an ISO 8601 duration in weeks, days, hours, "
                         "minutes or seconds (no months or years), e.g. P7D or PT6H")
    w, d, h, mi, s = (int(g or 0) for g in m.groups())
    total = (w * 7 + d) * 86400 + h * 3600 + mi * 60 + s
    if total < MIN_PERIOD_S:
        raise JobRefused(f"--every {text!r} is shorter than {MIN_PERIOD_S}s")
    return total


def _timestamp(flag: str, text: str) -> str:
    try:
        datetime.fromisoformat((text or "").replace("Z", "+00:00"))
    except ValueError:
        raise JobRefused(f"{flag} {text!r} is not an ISO 8601 date-time") from None
    return text


def _iri(flag: str, value: str) -> str:
    if not _IRI.fullmatch(value or ""):
        raise JobRefused(f"{flag} {str(value)[:80]!r} is not an absolute IRI")
    return value


@dataclass(frozen=True)
class ScheduledJobDeclaration:
    iri: str
    fields: dict        # every digest field, "" when absent, plus enabled/shadow
    digest: str
    turtle: str


def declare(name: str, *, owner: str, host: str, tz: str, workflow: str, digest: str,
            every: str | None = None, start: str | None = None, deadline: str | None = None,
            grace: int | None = None, focus: str | None = None,
            params: list[str] | tuple[str, ...] = (), shadow: bool = False
            ) -> ScheduledJobDeclaration:
    """A pure function of its arguments, so the --dry-run output IS the write."""
    if not _NAME.fullmatch(name or ""):
        raise JobRefused(f"job name {name!r}: lowercase letters, digits, - and _ only")
    if not isinstance(owner, str) or not owner.strip() or owner != owner.strip():
        raise JobRefused("a job needs an owner (--owner)")
    if not _HOST.fullmatch(host or ""):
        raise JobRefused(f"--host {host!r} is not a host name")
    if not tz:
        # Chaski reads a time without an offset in the job's zone, and keeps
        # whole-day periods on the wall clock across DST only with one named.
        raise JobRefused("--tz is required (an IANA zone such as Europe/Berlin)")
    try:
        ZoneInfo(tz)
    except (ZoneInfoNotFoundError, ValueError):
        raise JobRefused(f"--tz {tz!r} is not a known IANA timezone") from None
    wf_name, sep, wf_version = (workflow or "").rpartition("@")
    if not sep or not _WORKFLOW.fullmatch(wf_name) or not _WORKFLOW.fullmatch(wf_version):
        raise JobRefused(f"--workflow {workflow!r} must be name@version")
    if not _SHA256.fullmatch(digest or ""):
        raise JobRefused("--digest must be the workflow's SHA-256 (64 lowercase hex)")
    if (every is None) == (deadline is None):
        raise JobRefused("pick exactly one of --every or --deadline")
    fields = {k: "" for k in DIGEST_FIELDS}
    if every is not None:
        period_seconds(every)
        if not start:
            raise JobRefused("--every needs --start, the first due time it repeats from")
        fields.update(repeatFrequency=every, startDate=_timestamp("--start", start))
    else:
        if start:
            raise JobRefused("--start anchors --every; a --deadline job fires once")
        fields["nextDeadline"] = _timestamp("--deadline", deadline)
    if grace is not None:
        if isinstance(grace, bool) or not 0 <= grace <= MAX_GRACE_S:
            raise JobRefused(f"--grace must be 0..{MAX_GRACE_S} seconds")
        fields["graceSeconds"] = str(grace)
    if focus:
        fields["focus"] = _iri("--focus", focus)
    named: dict[str, str] = {}
    for item in params or ():
        key, sep, value = item.partition("=")
        if not sep or not _PARAM.fullmatch(key) or key == "focus":
            raise JobRefused(f"--param {item!r} must be name=IRI (name not 'focus')")
        if key in named:
            raise JobRefused(f"--param {key} given twice")
        named[key] = _iri(f"--param {key}", value)
    if named:
        fields["params"] = json.dumps(named, sort_keys=True, separators=(",", ":"))
    fields.update(label=name, owner=owner, timezone=tz, host=host, workflow=wf_name,
                  workflowVersion=wf_version, workflowDigest=digest)
    iri = f"{JOB_PREFIX}{host}:{name}"
    pinned = job_digest(fields)
    # Plain string literals throughout: Chaski hashes the served value, and a
    # typed literal could come back in a different lexical spelling than it was
    # written, giving a pin that never matches.
    lines = [f"<{iri}> <{RDF_TYPE}> <{SCHEDULED_JOB}> ."]
    for key in DIGEST_FIELDS:
        if fields[key]:
            obj = f"<{fields[key]}>" if key in IRI_FIELDS else _turtle_string(fields[key])
            lines.append(f"<{iri}> <{TERMS[key]}> {obj} .")
    # Default off: enabling is the operator's separate, reviewed step.
    lines.append(f'<{iri}> <{TERMS["enabled"]}> "false" .')
    if shadow:
        lines.append(f'<{iri}> <{TERMS["shadow"]}> "true" .')
    full = {**fields, "enabled": "false", "shadow": "true" if shadow else ""}
    return ScheduledJobDeclaration(iri, full, pinned, "\n".join(lines) + "\n")


def loader_query(graph: str) -> str:
    """Chaski's load_jobs query, so the read-back sees what Chaski will see."""
    values = " ".join(f"(<{iri}> {json.dumps(key)})" for key, iri in TERMS.items())
    return (f"SELECT ?j ?k ?v WHERE {{ GRAPH <{graph}> {{ ?j a <{SCHEDULED_JOB}> . "
            f"VALUES (?p ?k) {{ {values} }} ?j ?p ?v }} }} LIMIT {MAX_ROWS + 1}")


def served_jobs(rows) -> dict[str, dict[str, set[str]]]:
    if not isinstance(rows, list) or len(rows) > MAX_ROWS:
        raise JobsUnavailable("scheduled job read missing or truncated")
    found: dict[str, dict[str, set[str]]] = {}
    for row in rows:
        try:
            found.setdefault(str(row["j"]), {}).setdefault(str(row["k"]), set()).add(str(row["v"]))
        except (KeyError, TypeError):
            raise JobsUnavailable("scheduled job read returned a malformed row") from None
    return found


def served_digest(values: dict[str, set[str]]) -> str:
    ambiguous = sorted(k for k in DIGEST_FIELDS if len(values.get(k, ())) > 1)
    if ambiguous:
        raise JobRefused(f"served node is ambiguous in {ambiguous}")
    return job_digest({k: next(iter(values[k])) if values.get(k) else "" for k in DIGEST_FIELDS})


class ScheduledJobGraph:
    def __init__(self, graph: str, *, root=None, server=None, timeout=10):
        self.graph = _iri("--graph", graph)
        self.server = resolve_server(server, root).rstrip("/")
        self.timeout = timeout

    def read(self) -> dict[str, dict[str, set[str]]]:
        req = urllib.request.Request(
            self.server + "/query",
            data=json.dumps({"query": loader_query(self.graph)}).encode(),
            headers={**request_headers(), "X-Quipu-Client": "st-jobs"})
        try:
            with urllib.request.urlopen(req, timeout=self.timeout) as response:
                raw = response.read(MAX_BYTES + 1)
            if len(raw) > MAX_BYTES:
                raise JobsUnavailable("scheduled job response exceeds byte bound")
            body = json.loads(raw)
        except urllib.error.HTTPError as exc:
            raise JobsUnavailable(f"could not read scheduled job graph "
                                  f"({_http_error_detail(exc, req)})") from None
        except (urllib.error.URLError, OSError, ValueError) as exc:
            raise JobsUnavailable(f"could not read scheduled job graph ({exc})") from exc
        if not isinstance(body, dict) or body.get("error") or body.get("truncated"):
            raise JobsUnavailable(f"scheduled job read failed: {str(body)[:200]}")
        return served_jobs(body.get("rows"))

    def write(self, decl: ScheduledJobDeclaration) -> str:
        """Write one NEW node and return the digest Quipu serves for it.
        Refuses to replace an existing node or label: a change is a new review
        and a new pin. Any failure after the POST is an unknown outcome."""
        for iri, values in self.read().items():
            if iri == decl.iri or decl.fields["label"] in values.get("label", ()):
                raise JobRefused(f"{decl.fields['label']} is already declared ({iri}); "
                                 "not replacing it")
        from . import quipu_auth
        try:
            headers = quipu_auth.write_headers(self.server)
        except quipu_auth.CredentialRefused as exc:
            raise JobRefused(str(exc)) from None
        req = urllib.request.Request(
            self.server + "/knot",
            data=json.dumps({"turtle": decl.turtle, "graph": self.graph}).encode(),
            headers={**headers, "X-Quipu-Client": "st-jobs"}, method="POST")
        try:
            with urllib.request.urlopen(req, timeout=self.timeout) as response:
                out = json.loads(response.read(MAX_BYTES))
        except urllib.error.HTTPError as exc:
            raise JobsUnavailable(f"write outcome unknown ({_http_error_detail(exc, req)}); "
                                  "read back before retrying") from None
        except (urllib.error.URLError, OSError, ValueError) as exc:
            raise JobsUnavailable(f"write outcome unknown ({exc}); read back before retrying") from exc
        if not isinstance(out, dict) or out.get("error"):
            raise JobsUnavailable(f"quipu answered the write with an error, outcome unknown: "
                                  f"{str(out)[:200]}; read back before retrying")
        if out.get("conforms") is False:
            issues = "; ".join(f"{i.get('path', '?')}: {i.get('message', '?')}"
                               for i in (out.get("issues") or [])[:3])
            raise JobRefused(f"quipu refused the declaration (SHACL): {issues or out}")
        try:
            values = self.read().get(decl.iri)
            if values is None:
                raise JobsUnavailable(f"{decl.iri} did not read back")
            served = served_digest(values)
        except (JobRefused, JobsUnavailable) as exc:
            raise JobsUnavailable(f"wrote {decl.iri} but could not verify it ({exc}); "
                                  "read back before retrying") from exc
        if served != decl.digest:
            raise JobsUnavailable(f"{decl.iri} reads back with digest {served}, not "
                                  f"{decl.digest}; do not pin either until resolved")
        if values.get("enabled") != {"false"}:
            raise JobsUnavailable(f"{decl.iri} reads back with enabled "
                                  f"{sorted(values.get('enabled', ()))}, not false")
        return served
