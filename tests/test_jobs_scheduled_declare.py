"""`st work jobs declare`: one Chaski quipu:ScheduledJob node, default off.

The pin the operator sets in Chaski must equal the digest Chaski computes from
the served node. The vectors below were computed by Chaski's own
`quipu_scheduled_jobs.job_digest`; if either side changes its canonical form,
this file fails instead of handing out pins that never match.
"""
import io
import json
import re

import pytest

from shantytown import cli, quipu_auth
from shantytown import quipu_scheduled_job as qsj

GRAPH = "urn:example:scheduled-jobs"
WF_DIGEST = "c" * 64

# Chaski test_quipu_scheduled_jobs.FIELDS and its job_digest.
CHASKI_FIELDS = {"label": "weekly-digest", "owner": "operator", "repeatFrequency": "P7D",
                 "startDate": "2026-12-01T14:00:00Z", "timezone": "", "nextDeadline": "",
                 "graceSeconds": "600", "host": "host-a", "workflow": "weekly-digest-v1",
                 "workflowVersion": "3", "workflowDigest": WF_DIGEST,
                 "focus": "urn:x:digest-feed", "params": ""}
CHASKI_DIGEST = "be551fb2c8f7210e40ef6489be7d497ea7ecd2be6ee7588896aa66f7faa8c757"
# The same fields with a zone, a wall-clock start, no grace and one param, as
# the CLI below declares them; digest also computed by Chaski.
CLI_DIGEST = "3088973cb0fd2ad568196fd28409c1b42fe57a4b3a8724dbb97833c391172bc0"

ARGS = ["weekly-digest", "--owner", "operator", "--every", "P7D",
        "--start", "2026-12-01T09:00:00", "--tz", "Europe/Berlin",
        "--workflow", "weekly-digest-v1@3", "--digest", WF_DIGEST, "--host", "host-a",
        "--focus", "urn:x:digest-feed", "--param", "feed=urn:x:feed"]


def _kw(**over):
    kw = dict(owner="operator", host="host-a", tz="Europe/Berlin",
              workflow="weekly-digest-v1@3", digest=WF_DIGEST, every="P7D",
              start="2026-12-01T09:00:00", focus="urn:x:digest-feed",
              params=["feed=urn:x:feed"])
    kw.update(over)
    return kw


def test_digest_is_chaskis_job_digest_for_the_shared_vector():
    assert qsj.job_digest(CHASKI_FIELDS) == CHASKI_DIGEST


def test_the_digest_check_can_fail():
    assert qsj.job_digest({**CHASKI_FIELDS, "repeatFrequency": "P1D"}) != CHASKI_DIGEST


def test_declaration_digest_matches_chaski_for_the_cli_fields():
    decl = qsj.declare("weekly-digest", **_kw())
    assert decl.digest == CLI_DIGEST
    assert decl.iri == "urn:shantytown:scheduled-job:host-a:weekly-digest"


def test_terms_are_chaskis():
    decl = qsj.declare("weekly-digest", **_kw())
    for term in ("<https://w3id.org/intigraph/quipu/ns#ScheduledJob>",
                 "<https://w3id.org/intigraph/quipu/ns#owner>",
                 "<https://schema.org/repeatFrequency>", "<https://schema.org/startDate>",
                 "<https://schema.org/scheduleTimezone>",
                 "<https://w3id.org/intigraph/camayoc/core/ns#hostScope>",
                 "<https://w3id.org/intigraph/camayoc/core/ns#assignsWorkflow>",
                 "<https://w3id.org/intigraph/camayoc/core/ns#workflowVersion>",
                 "<https://w3id.org/intigraph/camayoc/core/ns#workflowDigest>",
                 "<https://w3id.org/intigraph/camayoc/core/ns#focus> <urn:x:digest-feed>",
                 "<http://www.w3.org/2000/01/rdf-schema#label>"):
        assert term in decl.turtle, term
    assert '<https://w3id.org/intigraph/camayoc/core/ns#params> "{\\"feed\\":\\"urn:x:feed\\"}"' \
        in decl.turtle


def test_written_disabled_and_shadow_only_when_asked():
    plain = qsj.declare("weekly-digest", **_kw())
    assert '#enabled> "false" .' in plain.turtle and "#shadow>" not in plain.turtle
    shadow = qsj.declare("weekly-digest", **_kw(), shadow=True)
    assert '#shadow> "true" .' in shadow.turtle
    assert "enabled> \"true\"" not in shadow.turtle
    # enabled/shadow are not digest fields: the pin survives the shadow step.
    assert shadow.digest == plain.digest


@pytest.mark.parametrize("every", ["P1M", "P1Y", "PT59S", "P", "PT", "P1DT", "6h", "", "PT1.5H"])
def test_bad_durations_are_refused(every):
    with pytest.raises(qsj.JobRefused, match="--every"):
        qsj.declare("j", **_kw(every=every))


@pytest.mark.parametrize("tz, match", [("", "--tz is required"), ("Mars/Olympus", "not a known")])
def test_missing_or_unknown_tz_is_refused(tz, match):
    with pytest.raises(qsj.JobRefused, match=match):
        qsj.declare("j", **_kw(tz=tz))


@pytest.mark.parametrize("over, match", [
    (dict(start=None), "--start"),
    (dict(every=None, deadline=None, start=None), "exactly one"),
    (dict(deadline="2026-12-24T18:00:00"), "exactly one"),
    (dict(every=None, deadline="2026-12-24T18:00:00"), "fires once"),
    (dict(every=None, start=None, deadline="tomorrow"), "--deadline"),
    (dict(workflow="weekly-digest-v1"), "name@version"),
    (dict(digest="C" * 64), "SHA-256"),
    (dict(owner=""), "owner"),
    (dict(host="host a"), "--host"),
    (dict(focus="not an iri"), "--focus"),
    (dict(params=["focus=urn:x:y"]), "--param"),
    (dict(params=["feed=urn:x:a", "feed=urn:x:b"]), "twice"),
    (dict(grace=7 * 86400 + 1), "--grace"),
])
def test_invalid_fields_are_refused(over, match):
    with pytest.raises(qsj.JobRefused, match=match):
        qsj.declare("j", **_kw(**over))


def test_deadline_job_digest_has_no_repeat():
    decl = qsj.declare("once", **_kw(every=None, start=None, deadline="2026-12-24T18:00:00"))
    assert decl.fields["nextDeadline"] == "2026-12-24T18:00:00"
    assert decl.fields["repeatFrequency"] == "" and "repeatFrequency" not in decl.turtle


_LINE = re.compile(r'^<([^>]+)> <([^>]+)> (?:<([^>]+)>|"((?:[^"\\]|\\.)*)") \.$')


class _Quipu:
    """Stores written triples and answers Chaski's loader query from them."""

    def __init__(self, *, persist=True, tamper=None):
        self.triples, self.writes, self.persist, self.tamper = [], [], persist, tamper

    def __call__(self, req, timeout=None):
        body = json.loads(req.data)
        if req.full_url.endswith("/knot"):
            assert body["graph"] == GRAPH
            self.writes.append(body["turtle"])
            if self.persist:
                for line in body["turtle"].splitlines():
                    s, p, iri, lit = _LINE.match(line).groups()
                    value = iri if iri is not None else json.loads(f'"{lit}"')
                    self.triples.append((s, p, self.tamper(p, value) if self.tamper else value))
            return io.BytesIO(json.dumps({"ok": True}).encode())
        assert f"GRAPH <{GRAPH}>" in body["query"]
        keys = {iri: key for key, iri in qsj.TERMS.items()}
        typed = {s for s, p, o in self.triples if p == qsj.RDF_TYPE and o == qsj.SCHEDULED_JOB}
        rows = [{"j": s, "k": keys[p], "v": o} for s, p, o in self.triples
                if s in typed and p in keys]
        return io.BytesIO(json.dumps({"rows": rows, "truncated": False}).encode())


def _run(tmp_path, monkeypatch, fake, *extra):
    monkeypatch.setenv("QUIPU_SERVER", "http://quipu.example.invalid")
    monkeypatch.setattr(quipu_auth, "write_headers", lambda server: {})
    monkeypatch.setattr(qsj.urllib.request, "urlopen", fake)
    return cli.main(["--root", str(tmp_path), "work", "jobs", "declare", *ARGS,
                     "--graph", GRAPH, *extra])


def test_dry_run_prints_node_and_digest_and_writes_nothing(tmp_path, monkeypatch, capsys):
    fake = _Quipu()
    monkeypatch.setattr(qsj.urllib.request, "urlopen",
                        lambda *a, **k: pytest.fail("dry run touched Quipu"))
    assert cli.main(["--root", str(tmp_path), "work", "jobs", "declare", *ARGS,
                     "--graph", GRAPH, "--dry-run"]) == cli.OK
    out = capsys.readouterr().out
    assert f"job_digest {CLI_DIGEST}" in out and "dry run: nothing written" in out
    assert "<urn:shantytown:scheduled-job:host-a:weekly-digest>" in out
    assert fake.writes == []


def test_declare_writes_one_node_reads_back_and_prints_the_pin(tmp_path, monkeypatch, capsys):
    fake = _Quipu()
    assert _run(tmp_path, monkeypatch, fake) == cli.OK
    (written,) = fake.writes
    assert written.count(f"<{qsj.RDF_TYPE}> <{qsj.SCHEDULED_JOB}>") == 1
    out = capsys.readouterr().out
    assert f"declared and read back: urn:shantytown:scheduled-job:host-a:weekly-digest " \
           f"job_digest {CLI_DIGEST}" in out
    assert written in out       # the reviewed node is the written node


def test_declare_refuses_to_replace_an_existing_node(tmp_path, monkeypatch, capsys):
    fake = _Quipu()
    assert _run(tmp_path, monkeypatch, fake) == cli.OK
    assert _run(tmp_path, monkeypatch, fake) == cli.REFUSED
    assert len(fake.writes) == 1 and "already declared" in capsys.readouterr().err


def test_a_write_that_does_not_read_back_is_unknown_not_success(tmp_path, monkeypatch, capsys):
    assert _run(tmp_path, monkeypatch, _Quipu(persist=False)) == cli.CANNOT_TELL
    assert "did not read back" in capsys.readouterr().err


def test_a_served_digest_mismatch_is_unknown_not_success(tmp_path, monkeypatch, capsys):
    # Quipu re-spells a value on the way back (a typed literal would do this):
    # the operator must not be told to pin a digest Chaski will never compute.
    fake = _Quipu(tamper=lambda p, v: v + ":00" if p == qsj.TERMS["startDate"] else v)
    assert _run(tmp_path, monkeypatch, fake) == cli.CANNOT_TELL
    assert "do not pin" in capsys.readouterr().err


def test_a_bad_duration_on_the_cli_is_refused_before_any_read(tmp_path, monkeypatch, capsys):
    monkeypatch.setattr(qsj.urllib.request, "urlopen",
                        lambda *a, **k: pytest.fail("refusal touched Quipu"))
    argv = [a if a != "P7D" else "P1M" for a in ARGS]
    assert cli.main(["--root", str(tmp_path), "work", "jobs", "declare", *argv,
                     "--graph", GRAPH]) == cli.REFUSED
    assert "no months" in capsys.readouterr().err
