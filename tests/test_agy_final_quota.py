"""Offline integration checks for the isolated launch candidates."""
from dataclasses import replace
import json
import subprocess

import pytest

from shantytown import agy_headless, agy_job, agy_usage, ephemeral as eph

agy_isolation = pytest.importorskip("shantytown.agy_isolation")
from test_agy_headless import pane, review  # noqa: F401, E402

MODEL = "gemini-3.8-flash-low"


@pytest.mark.parametrize("route", ["pane", "headless", "review"])
@pytest.mark.parametrize("quota", ["missing-weekly", "expired", "fresh"])
def test_final_quota(pane, review, tmp_path, monkeypatch, route, quota):
    root, card, binary, _ = pane
    _, _, rec, reports = review
    card = replace(card, model=MODEL)
    rec["model"] = MODEL
    eph.write(root, rec)
    (root / "shantytown.toml").write_text(f"""
[ephemeral.model_by_harness]
agy = "{MODEL}"
[governor.by_harness.agy]
source = "agy_usage"
limit_id = "Gemini Models"
""")
    events = []
    original = agy_usage.AgyUsageReader._read

    def read(reader):
        def usage(argv, **kwargs):
            assert argv[1:] == ["-p", "/usage", "--output-format", "json"]
            events.append(state)
            bucket = dict(window="5h" if state == "missing-weekly" else "weekly",
                          remaining_fraction=0.8, reset_time=(
                              "2000-01-01T00:00:00Z" if state == "expired"
                              else "2099-01-01T00:00:00Z"))
            group = dict(name="Gemini Models", buckets=[bucket])
            data = dict(status="SUCCESS", num_turns=0,
                        command=dict(name="usage", data=dict(groups=[group])))
            return subprocess.CompletedProcess(argv, 0, json.dumps(data))

        reader.run = usage
        return original(reader)

    monkeypatch.setattr(agy_usage.AgyUsageReader, "_read", read)
    state = "admission"
    assert not agy_usage.ephemeral_refusal(root, MODEL)
    assert events == ["admission"]
    events.clear()
    state = quota

    def start(argv, **kwargs):
        events.append("start")
        raise ValueError("synthetic stop before model execution")

    run = subprocess.run

    def guarded(argv, **kwargs):
        if argv[-1] in ("--version", "--st-unknown-isolation-control"):
            return run(argv, **kwargs)
        return start(argv, **kwargs)

    monkeypatch.setattr(subprocess, "run", guarded)
    with pytest.raises(ValueError) as error:
        if route == "pane":
            with agy_isolation.interactive(root, card, binary=binary) as (argv, cwd, env):
                start(argv, cwd=cwd, env=env)
        elif route == "headless":
            agy_headless.run(root, card.name, binary=binary, isolated=True)
        else:
            auth = tmp_path / "auth"
            auth.write_text("fixture")
            auth.chmod(0o600)
            monkeypatch.setattr(agy_job.shutil, "which", lambda name: str(binary))
            monkeypatch.setattr(subprocess, "Popen", start)
            agy_job.run_review("fixture", MODEL, tmp_path / "out", auth=auth,
                               lock_root=tmp_path / "locks")
    assert not reports
    assert events == ([quota, "start"] if quota == "fresh" else [quota])
    assert ("synthetic stop" if quota == "fresh" else "quota") in str(error.value)
