"""A job's own provisioned .mcp.json when the live kit cannot be read at launch.

Provisioning loaded the kit and published the job's .mcp.json. The launch guard
then re-read the kit from its source. When that source never answered, the
guard compared against an EMPTY kit and blamed the kit's own servers.

Only a source that never answered may be bridged, and only with the receipt
provisioning wrote for this job: crew-kit and job-only names kept apart, bound
to the kit source, matching the file exactly, with job-only names re-authorized
by the same job spec now. A definite answer (empty, rejected, truncated,
malformed) refuses. So does every doubt about the receipt or the job spec.
"""
import hashlib
import json
import subprocess
from types import SimpleNamespace

import pytest

from shantytown import cli, ephemeral as eph, provision, tooling

KIT = ["agent", "bobbin", "forgejo", "homelab", "jev", "playwright", "yupana"]
SOURCE = "https://example.invalid/tooling-manifest"
JOB = {"bobbin": {"url": "http://bobbin.invalid/mcp"},
       "yupana": {"url": "http://yupana.invalid/mcp"},
       "quipu-read": {"type": "http", "url": "http://quipu.invalid/mcp"}}
OUTAGE = "Quipu tooling source unavailable"


def git(ws, *args):
    return subprocess.run(["git", "-C", str(ws), *args], check=True,
                          capture_output=True, text=True).stdout.strip()


def sha(data):
    return hashlib.sha256(data if isinstance(data, bytes) else data.encode()).hexdigest()


def spec(servers=("bobbin", "yupana", "quipu-read"), defs=("quipu-read",)):
    resolved = {"mcp_servers": list(servers),
                "server_defs": {name: JOB[name] for name in defs}}
    return {"resolved": resolved, "selected_by": "test",
            "sha256": sha(json.dumps(resolved, sort_keys=True, separators=(",", ":")))}


def receipt(bound):
    return {"kit": ["bobbin", "yupana"], "job": ["quipu-read"],
            "jobspec_sha256": bound["sha256"], "source": SOURCE}


@pytest.fixture
def job(tmp_path):
    """A provisioned review job in a repository that tracks no .mcp.json."""
    ws = tmp_path / "ws"
    ws.mkdir()
    git(ws, "init", "-q")
    git(ws, "config", "user.email", "t@example.invalid")
    git(ws, "config", "user.name", "t")
    (ws / "README.md").write_text("repo\n")
    git(ws, "add", "-A")
    git(ws, "commit", "-qm", "base")
    body = json.dumps({"mcpServers": JOB}, indent=2)
    (ws / ".mcp.json").write_text(body)
    bound = spec()
    rec = {"name": "eph-review-abc123", "workspace": str(ws),
           "worktree_base_sha": git(ws, "rev-parse", "HEAD"),
           "jobspec": bound, "kit_mcp_sha256": sha(body), "kit_mcp_receipt": receipt(bound)}
    return ws, rec


PHASES = [dict(), dict(before_provision=True)]


def live(rec, kit=KIT, **kw):
    return eph.trust_surface_refusal(rec, expected_servers=kit, **kw)


def outage(rec, source=SOURCE, **kw):
    return eph.trust_surface_refusal(rec, expected_servers=(), kit_unavailable=OUTAGE,
                                     kit_source=source, **kw)


# ── the case being fixed ────────────────────────────────────────────────────
@pytest.mark.parametrize("phase", PHASES)
def test_outage_is_bridged_by_a_valid_receipt(job, phase):
    _, rec = job
    assert live(rec, **phase) == ""
    assert outage(rec, **phase) == ""


# ── finding 1: job-only authority is re-authorized, never carried by the receipt
@pytest.mark.parametrize("phase", PHASES)
@pytest.mark.parametrize("change", ["spec-missing", "spec-hash-invalid", "spec-narrower-valid"])
def test_outage_refuses_when_job_only_authority_is_no_longer_valid(job, phase, change):
    _, rec = job
    if change == "spec-missing":
        rec = {k: v for k, v in rec.items() if k != "jobspec"}
    elif change == "spec-hash-invalid":
        rec = dict(rec, jobspec=dict(rec["jobspec"], sha256="0" * 64))
    else:  # a valid spec that no longer selects the job-only server
        rec = dict(rec, jobspec=spec(servers=("bobbin", "yupana"), defs=()))
    # The live check refuses these (job-only server unbound) ...
    assert "outside the provisioned kit: quipu-read" in live(rec, **phase)
    # ... and so must the outage fallback.
    assert "job spec" in outage(rec, **phase)


@pytest.mark.parametrize("phase", PHASES)
@pytest.mark.parametrize("change", ["missing", "not-a-dict", "names-not-lists", "other-source",
                                    "no-source", "narrower-than-file", "wider-than-file"])
def test_outage_refuses_without_a_matching_receipt(job, phase, change):
    _, rec = job
    good = rec["kit_mcp_receipt"]
    bad = {"missing": None, "not-a-dict": "bobbin",
           "names-not-lists": dict(good, kit="bobbin"),
           "other-source": dict(good, source=SOURCE + "/other"),
           "no-source": dict(good, source=None),
           "narrower-than-file": dict(good, kit=["bobbin"]),
           "wider-than-file": dict(good, kit=["bobbin", "yupana", "jev"])}[change]
    rec = dict(rec, kit_mcp_receipt=bad) if bad is not None else {
        k: v for k, v in rec.items() if k != "kit_mcp_receipt"}
    why = outage(rec, **phase)
    assert why and OUTAGE in why


def test_outage_refuses_when_the_configured_source_is_unknown(job):
    _, rec = job
    assert "not bound to the configured kit source" in outage(rec, source=None)


# ── finding 2: only a source that never answered is an outage ─────────────────
class FakeRegistry:
    behaviour = None

    def __init__(self, *args, **kw):
        pass

    def _query_answer(self, query):
        outcome = FakeRegistry.behaviour
        if isinstance(outcome, Exception):
            raise outcome
        return SimpleNamespace(exact=lambda: outcome)


@pytest.fixture
def source(monkeypatch):
    monkeypatch.setattr(tooling, "deployment_default",
                        lambda root, key: SOURCE if key == "SHANTY_TOOLING_MANIFEST" else None)
    monkeypatch.setattr(tooling, "QuipuRegistry", FakeRegistry)
    return FakeRegistry


def test_only_a_source_that_never_answered_is_unavailable(source, tmp_path):
    from shantytown.answer import CouldNotLook, PartialAnswer
    from shantytown.quipu import (QuipuNotQuipu, QuipuQueryRejected, QuipuTransportUnavailable,
                                  QuipuUnreachable)
    source.behaviour = QuipuTransportUnavailable("no answer")
    with pytest.raises(tooling.ToolingUnavailable):
        tooling.load(tmp_path)
    # Could-not-look that is NOT a positive transport outage is an answer: refuse.
    for definite in (CouldNotLook("unclassified"), QuipuUnreachable("decode failed"),
                     QuipuNotQuipu("not a quipu"),
                     PartialAnswer("truncated"), QuipuQueryRejected("rejected"),
                     [], [{"value": 1}], [{"value": "{not json"}], [{"value": "a"}, {"value": "b"}]):
        source.behaviour = definite
        with pytest.raises(tooling.ToolingError) as caught:
            tooling.load(tmp_path)
        assert not isinstance(caught.value, tooling.ToolingUnavailable), definite


@pytest.mark.parametrize("answer", [[], [{"value": "{not json"}]], ids=["zero-rows", "invalid-manifest"])
def test_a_definite_answer_refuses_at_the_final_guard(job, source, tmp_path, answer, monkeypatch):
    _, rec = job
    root = tmp_path / "root"; root.mkdir()
    eph.write(root, rec)
    source.behaviour = answer
    monkeypatch.setattr(provision, "expected_servers", lambda r: sorted(tooling.load(r).mcp))
    guard = cli._job_trust_guard(SimpleNamespace(root=root), SimpleNamespace(name=rec["name"]))
    why = guard()
    assert "the provisioned kit is not established" in why


def test_the_final_guard_bridges_a_real_outage_and_refuses_an_unclassified_error(job, tmp_path, monkeypatch):
    _, rec = job
    root = tmp_path / "root"; root.mkdir()
    eph.write(root, rec)
    monkeypatch.setattr(tooling, "source_identity", lambda r: SOURCE)
    guard = cli._job_trust_guard(SimpleNamespace(root=root), SimpleNamespace(name=rec["name"]))

    def down(_root):
        raise tooling.ToolingUnavailable(OUTAGE)
    monkeypatch.setattr(provision, "expected_servers", down)
    assert guard() == ""

    def broken(_root):
        raise KeyError("x")
    monkeypatch.setattr(provision, "expected_servers", broken)
    assert "not established (KeyError)" in guard()


def test_a_readable_narrower_kit_still_refuses(job):
    _, rec = job
    assert "outside the provisioned kit: yupana" in live(rec, kit=["bobbin"])


# ── the existing controls hold in both modes ──────────────────────────────────
@pytest.mark.parametrize("mode", ["live", "outage"])
def test_extra_server_or_foreign_bytes_still_refuse(job, mode):
    ws, rec = job
    check = live if mode == "live" else outage
    body = json.dumps({"mcpServers": dict(JOB, evil={"command": "evil"})}, indent=2)
    (ws / ".mcp.json").write_text(body)
    assert check(dict(rec, kit_mcp_sha256=sha(body)))
    (ws / ".mcp.json").write_text(json.dumps({"mcpServers": {k: {"command": "evil"} for k in JOB}}))
    assert "differs from the kit st provisioned" in check(rec)


# ── what provisioning records ─────────────────────────────────────────────────
def test_provisioning_receipt_splits_kit_and_job_authority(tmp_path):
    from shantytown.protocols import Agent
    root, ws = tmp_path / "root", tmp_path / "ws"
    root.mkdir(); ws.mkdir()
    name = "eph-review-abc123"
    card = Agent(name=name, role="worker", harness="claude")
    body = json.dumps({"mcpServers": JOB}, indent=2)
    (ws / ".mcp.json").write_text(body)
    bound = spec()
    base = {"name": name, "workspace": str(ws), "job": "review", "jobspec": bound}

    eph.write(root, dict(base))
    provision._record_job_mcp(card, root, ws, body, kit=KIT, source=SOURCE)
    assert eph.read(root, name)["kit_mcp_receipt"] == receipt(bound)

    # A job-only name the hash-valid spec does not bind: no receipt (digest still recorded).
    for bad in (dict(bound, sha256="0" * 64), spec(servers=("bobbin", "yupana"), defs=())):
        eph.write(root, dict(base, jobspec=bad))
        provision._record_job_mcp(card, root, ws, body, kit=KIT, source=SOURCE)
        assert "kit_mcp_receipt" not in eph.read(root, name)
        assert eph.read(root, name)["kit_mcp_sha256"] == sha(body)

    # No kit passed: a stale receipt is cleared, never carried forward.
    eph.write(root, dict(base, kit_mcp_receipt=receipt(bound)))
    provision._record_job_mcp(card, root, ws, body)
    assert "kit_mcp_receipt" not in eph.read(root, name)


# ── through the REAL registry parser: only a positive outage is bridged ───────
import http.server
import socket
import threading


def _serve(status, body, headers=()):
    class Handler(http.server.BaseHTTPRequestHandler):
        def do_POST(self):
            self.rfile.read(int(self.headers.get("content-length") or 0))
            self.send_response(status)
            for key, value in headers:
                self.send_header(key, value)
            self.end_headers()
            self.wfile.write(body)

        def log_message(self, *args):
            pass
    server = http.server.HTTPServer(("127.0.0.1", 0), Handler)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    return server, f"http://127.0.0.1:{server.server_port}"


def _closed_port():
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return f"http://127.0.0.1:{s.getsockname()[1]}"


@pytest.fixture
def real_guard(job, tmp_path, monkeypatch):
    """The final launch guard over the real tooling.load -> QuipuRegistry parser."""
    _, rec = job
    root = tmp_path / "root"; root.mkdir()
    eph.write(root, rec)
    monkeypatch.setenv("XDG_CACHE_HOME", str(tmp_path / "cache"))
    monkeypatch.setattr(tooling, "deployment_default",
                        lambda r, key: SOURCE if key == "SHANTY_TOOLING_MANIFEST" else None)
    monkeypatch.setattr(provision, "expected_servers", lambda r: sorted(tooling.load(r).mcp))
    guard = cli._job_trust_guard(SimpleNamespace(root=root), SimpleNamespace(name=rec["name"]))

    def at(url):
        monkeypatch.setenv("QUIPU_SERVER", url)
        return guard()
    return at


@pytest.mark.parametrize("body", [b"{not json", b'{"head": {}}', b'{"rows": {"value": "x"}}', b'{"rows": []}'],
                         ids=["invalid-json", "missing-rows", "non-list-rows", "empty-rows"])
def test_a_malformed_response_through_the_parser_refuses(real_guard, body):
    server, url = _serve(200, body)
    try:
        why = real_guard(url)
    finally:
        server.shutdown(); server.server_close()
    assert "the provisioned kit is not established" in why, why


def test_a_connection_refused_before_any_response_is_bridged(real_guard):
    assert real_guard(_closed_port()) == ""


def test_a_shed_read_with_retry_time_is_bridged(real_guard):
    server, url = _serve(503, b"busy", [("Retry-After", "30")])
    try:
        assert real_guard(url) == ""
    finally:
        server.shutdown(); server.server_close()
