"""Offline integration checks for the isolated launch candidates."""
from dataclasses import replace
import json
import subprocess

import pytest

from shantytown import agy_headless, agy_job, agy_usage, ephemeral as eph, agy_isolation

from test_agy_headless import pane, review, source_home  # noqa: F401, E402
from test_ephemeral import store  # noqa: F401, E402

MODEL = "gemini-3.8-flash-low"


@pytest.mark.parametrize("route", ["pane", "headless", "review"])
@pytest.mark.parametrize("quota", ["empty", "missing-weekly", "expired", "fresh"])
def test_final_quota(pane, review, source_home, tmp_path, monkeypatch, route, quota):
    root, card, binary, _ = pane
    _, _, _, reports = review
    # Provisioning pins the generated settings and hooks in the stored record.
    rec = eph.read(root, card.name)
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
            group = dict(name="Gemini Models", buckets=[] if state == "empty" else [bucket])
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
            with agy_isolation.interactive(root, card, binary=binary, source_home=source_home) as (argv, cwd, env):
                start(argv, cwd=cwd, env=env)
        elif route == "headless":
            agy_headless.run(root, card.name, binary=binary, isolated=True, source_home=source_home)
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


@pytest.mark.parametrize("job", ["task", "review"])
@pytest.mark.parametrize("quota", ["missing", "expired", "fresh"])
def test_spawn_final_read(store, monkeypatch, job, quota):
    from shantytown import cli, governor
    from test_ephemeral import _agy_quota, _st

    root, panes, launched = store
    readings = _agy_quota(root, monkeypatch)
    weekly = readings[0][governor.SEVEN_DAY]
    if quota == "missing":
        readings[1] = {governor.FIVE_HOUR: weekly}
    elif quota == "expired":
        readings[1] = {governor.SEVEN_DAY: replace(weekly, reset_at=weekly.at)}
    calls = []

    def read(reader):
        calls.append(reader.limit_id)
        return readings.pop(0)

    monkeypatch.setattr(agy_usage.AgyUsageReader, "read_all", read)
    args = ["--pr", "3"] if job == "review" else []
    rc = _st(root, "--ephemeral", "--job", job, "--item", "it-1",
             "--harness", "agy", "--repo", "o/n", *args)
    assert calls == ["Gemini Models"] * 2
    if quota == "fresh":
        assert rc == cli.OK and [card.harness for card in launched] == ["agy"]
    else:
        assert rc == cli.REFUSED
        assert not launched and not panes._live and not eph.live(root)
