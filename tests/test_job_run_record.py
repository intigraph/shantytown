import hashlib
import json
import subprocess
from types import SimpleNamespace

import pytest

from shantytown import ephemeral as eph, job_runs, job_run_record as recorder
from test_job_runs import FakeSigner, published_definitions  # noqa: F401


HELP = ["cy", "record", "workflow-run", "--help"]


@pytest.fixture
def job(tmp_path, monkeypatch, published_definitions):
    monkeypatch.setenv("SHUTTLE_STATE_DIR", str(tmp_path))
    monkeypatch.delenv("SHUTTLE_ENTITY_NS", raising=False)
    monkeypatch.delenv("SHANTY_RECORD_JOB_RUNS", raising=False)
    signer = FakeSigner()
    monkeypatch.setattr(job_runs, "signer_for", lambda _: signer)
    rec = dict(name="eph-task-abc123", job="task", item="example-1", repo="owner/repo",
               head=None, end_publication={"head": "a"*40}, turns=2, terminal_turns=3,
               agent_type={"agentType":"st:task"}, spawned_at=1.25,
               result=dict(at=3.75, verdict="done", summary="private"))
    entry = rec["shuttle_run"] = job_runs.begin(rec, signer)
    job_runs.step(rec, "claim", signer)
    eph.write(tmp_path, rec)
    common = {k:entry[k] for k in ("definition", "run", "definition_digest", "definition_version")}
    common.update(signature="fixture", at="2026-10-31T23:59:59Z")
    events = [dict(common, type="start", state="spawned", extra={"note": "private-start"})]
    for step, src, dst in (("claim","spawned","claimed"),("work","claimed","worked"),
                            ("report","worked","reported")):
        events.append(dict(common, type="transition", step=step, **{"from":src, "to":dst}))
    payload = "".join(json.dumps(event) + "\n" for event in events)
    (tmp_path / "runs.jsonl").write_text('{"run":"unrelated"}\n' + payload)
    calls = []
    def run(args, **kwargs):
        calls.append(args)
        if args == HELP:
            return SimpleNamespace(stdout="  --pinned-start JSON\n")
        assert eph.read(tmp_path, rec["name"])["shuttle_run"]["workflow_record"] == "unconfirmed"
        assert kwargs["timeout"] == 5 and kwargs["check"]
        return SimpleNamespace(stdout=json.dumps({"iri":"urn:shuttle:run:"+rec["name"],"status":"recorded"}))
    monkeypatch.setattr(recorder.subprocess, "run", run)
    return rec, payload, calls


def test_disabled_never_reads_log_or_calls_cy(tmp_path, job):
    rec, _, calls = job
    (tmp_path / "runs.jsonl").unlink()
    end = eph.run_end(tmp_path, rec["name"], "done")
    assert end["state"] == "reported" and "workflow_record" not in end and not calls


def test_finished_run_uses_first_result_and_one_governed_write(tmp_path, job, monkeypatch):
    rec, payload, calls = job
    monkeypatch.setenv("SHANTY_RECORD_JOB_RUNS", "1")
    for verdict in ("done", "failed"):
        end = eph.run_end(tmp_path, rec["name"], verdict)
        assert end["workflow_record"] == "recorded"
    probe, args = calls
    assert probe == HELP
    assert args[:4] == ["cy", "record", "workflow-run", "--json"]
    assert dict(arg[2:].split("=",1) for arg in args[4:]) == {
        "pinned-start":payload.splitlines()[0],
        "job-kind":"task", "agent-type":"st:task", "item":"example-1", "repo":"owner/repo",
        "run-id":"urn:shuttle:run:eph-task-abc123", "workflow":"st-ephemeral-task-v1",
        "workflow-version":"1", "definition-digest":end["definition_digest"],
        "state":"reported", "verdict":"done", "turns":"3", "duration":"2.50",
        "head-sha":"a"*40, "started-at":"2026-10-31T23:59:59Z",
        "shuttle-digest":"sha256:"+hashlib.sha256(payload.encode()).hexdigest()}


@pytest.mark.parametrize("failure", [FileNotFoundError(), subprocess.TimeoutExpired("cy", 5),
                                     subprocess.CalledProcessError(2, "cy", stderr="private")])
def test_failed_writer_never_breaks_or_repeats_finish(tmp_path, job, monkeypatch, caplog, failure):
    rec, _, calls = job
    monkeypatch.setenv("SHANTY_RECORD_JOB_RUNS", "1")
    def fail(args, **kwargs):
        if args == HELP:
            return SimpleNamespace(stdout="--pinned-start JSON")
        calls.append(args)
        if isinstance(failure, subprocess.CalledProcessError):
            failure.cmd = args
        raise failure
    monkeypatch.setattr(recorder.subprocess, "run", fail)
    for _ in range(2):
        entry = eph.run_end(tmp_path, rec["name"], "done")
        assert entry["state"] == "reported" and entry["workflow_record"] == "unconfirmed"
    assert any("private-start" in arg for arg in calls[0])
    assert len(calls) == 1 and "unconfirmed" in caplog.text and "private" not in caplog.text


def test_incomplete_evidence_does_not_publish(tmp_path, job, monkeypatch, caplog):
    rec, _, calls = job
    monkeypatch.setenv("SHANTY_RECORD_JOB_RUNS", "1")
    (tmp_path / "runs.jsonl").write_text("")
    assert eph.run_end(tmp_path, rec["name"], "done")["state"] == "reported"
    assert not calls and "unconfirmed" in caplog.text


def test_old_writer_keeps_digest_only(tmp_path, job, monkeypatch):
    rec, _, calls = job
    monkeypatch.setenv("SHANTY_RECORD_JOB_RUNS", "1")
    run = recorder.subprocess.run

    def old(args, **kwargs):
        if args == HELP:
            calls.append(args)
            return SimpleNamespace(stdout="--definition-digest HEX")
        return run(args, **kwargs)

    monkeypatch.setattr(recorder.subprocess, "run", old)
    end = eph.run_end(tmp_path, rec["name"], "done")
    probe, write = calls
    assert probe == HELP and end["workflow_record"] == "recorded"
    assert "--definition-digest=" + end["definition_digest"] in write
    assert not any(arg.startswith("--pinned-start") for arg in write)


def test_unpinned_needs_no_probe(tmp_path, job, monkeypatch):
    rec, payload, calls = job
    entry = eph.run_end(tmp_path, rec["name"], "done")
    del entry["definition_digest"]
    events = [json.loads(line) for line in payload.splitlines()]
    for event in events:
        del event["definition_digest"]
    (tmp_path / "runs.jsonl").write_text("".join(json.dumps(e) + "\n" for e in events))
    monkeypatch.setenv("SHANTY_RECORD_JOB_RUNS", "1")
    recorder.observe(rec, entry, lambda value: eph._store_run(tmp_path, rec["name"], value))
    write, = calls
    assert entry["workflow_record"] == "recorded"
    assert not any(arg.startswith(("--definition-digest", "--pinned-start")) for arg in write)


def test_oversized_start_skips_without_disclosure(tmp_path, job, monkeypatch, caplog):
    rec, payload, calls = job
    start, rest = payload.split("\n", 1)
    start = start.replace("private-start", "private-start" + "x" * (131073 - len(start)))
    (tmp_path / "runs.jsonl").write_text(start + "\n" + rest)
    monkeypatch.setenv("SHANTY_RECORD_JOB_RUNS", "1")
    end = eph.run_end(tmp_path, rec["name"], "done")
    assert end["state"] == "reported" and not calls
    assert "131072" in caplog.text and "private-start" not in caplog.text
