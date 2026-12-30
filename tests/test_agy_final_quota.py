"""Offline integration checks for the isolated launch candidates."""
from dataclasses import replace
from datetime import datetime, timezone
import json
from pathlib import Path
import subprocess
import time

import pytest

from shantytown import agy_headless, agy_job, agy_usage, ephemeral as eph, agy_isolation

from test_agy_headless import pane, review, source_home  # noqa: F401, E402
from test_ephemeral import store  # noqa: F401, E402
from test_launch_survival import quiet  # noqa: F401, E402

MODEL = "gemini-3.8-flash-low"


@pytest.fixture
def configured(pane):
    root, card, binary, _ = pane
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
    return root, card, binary


@pytest.mark.parametrize("route", ["pane", "headless", "review"])
@pytest.mark.parametrize("quota", ["empty", "missing-weekly", "expired", "fresh"])
def test_final_quota(configured, review, source_home, tmp_path, monkeypatch, route, quota):
    root, card, binary = configured
    _, _, _, reports = review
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
@pytest.mark.parametrize("quota", ["missing", "expired", "policy-removed", "model-switched", "fresh"])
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
        if len(calls) == 2:
            path = root / "shantytown.toml"
            if quota == "policy-removed":
                path.write_text(path.read_text().partition("[governor.by_harness.agy]")[0])
            elif quota == "model-switched":
                path.write_text(path.read_text().replace(MODEL, "gemini-4-argon-high"))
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


@pytest.mark.parametrize("route", ["pane", "headless"])
@pytest.mark.parametrize("case", ["funded", "empty", "finished", "expired", "policy", "quota-policy", "rotate"])
def test_staged_quota(configured, source_home, review, tmp_path, monkeypatch, route, case):
    root, card, binary = configured
    parent = tmp_path / "parent"
    parent.mkdir()
    token = parent / agy_job.TOKEN_PATH
    token.parent.mkdir(parents=True)
    token.write_text("parent")
    monkeypatch.setenv("HOME", str(parent))
    monkeypatch.setenv("PATH", str(parent))
    monkeypatch.setenv("UNRELATED_SECRET", "private")
    log = tmp_path / "probe"
    probe = f'''
import json, os, sys
from pathlib import Path
if "/usage" in sys.argv:
    token = Path.home() / {str(agy_job.TOKEN_PATH)!r}
    staged = token.read_text() == "fixture-only"
    Path({str(log)!r}).write_text(json.dumps([sys.argv[0], staged, str(Path.home()),
        Path.cwd() == Path.home(), "UNRELATED_SECRET" in os.environ]))
    if {case == "rotate"}:
        token.write_text("rotated")
    bucket = dict(window="weekly", remaining_fraction=int({case != "empty"} if staged else {case != "funded"}),
                  reset_time="2099-01-01T00:00:00Z")
    group = dict(name="Gemini Models", buckets=[bucket])
    print(json.dumps(dict(status="SUCCESS", num_turns=0,
        command=dict(name="usage", data=dict(groups=[group])))))
    sys.exit()
'''
    shebang, parser = binary.read_text().split("\n", 1)
    binary.write_text(shebang + "\n" + probe + parser)
    (parent / "agy").write_text(binary.read_text())
    (parent / "agy").chmod(0o700)

    if case == "expired":
        rec = eph.read(root, card.name)
        rec["deadline"] = time.time() + 10
        eph.write(root, rec)
    read = agy_usage.AgyUsageReader._read

    def during_probe(reader):
        readings = read(reader)
        if case == "finished":
            rec = eph.read(root, card.name)
            rec["result"] = {"cause": "report"}
            eph.write(root, rec)
        elif case == "expired":
            deadline = eph.read(root, card.name)["deadline"]
            monkeypatch.setattr(time, "time", lambda: deadline)
        elif case == "quota-policy":
            path = root / "shantytown.toml"
            path.write_text(path.read_text().replace("Gemini Models", "other"))
        elif case == "policy":
            with (root / "shantytown.toml").open("a") as config:
                config.write('\n[ephemeral]\nrequire_verified_identity = true\n')
        return readings

    monkeypatch.setattr(agy_usage.AgyUsageReader, "_read", during_probe)
    deliveries = []
    run = subprocess.run

    def watch(argv, **kwargs):
        if "--print=" in argv and "input" in kwargs:
            deliveries.append(kwargs["env"]["HOME"])
            raise ValueError("synthetic stop")
        return run(argv, **kwargs)

    monkeypatch.setattr(subprocess, "run", watch)
    with pytest.raises(ValueError):
        if route == "pane":
            with agy_isolation.interactive(root, card, binary=binary, source_home=source_home) as (_, _, env):
                deliveries.append(env["HOME"])
                raise ValueError("synthetic stop")
        else:
            agy_headless.run(root, card.name, binary=binary, isolated=True, source_home=source_home)
    assert not review[3]
    executable, staged, home, private_cwd, inherited = json.loads(log.read_text())
    assert deliveries == ([home] if case == "funded" else [])
    assert executable == str(binary) and staged and private_cwd and not inherited
    assert not Path(home).exists()


@pytest.mark.parametrize("job", ["task", "review"])
@pytest.mark.parametrize("fail_at", [1, 2])
def test_queued_quota_timeout(quiet, monkeypatch, job, fail_at):
    from shantytown import cli
    from test_ephemeral import _agy_quota, _st

    root, panes, launched, _ = quiet
    read_all = agy_usage.AgyUsageReader.read_all
    readings = _agy_quota(root, monkeypatch)
    calls = []

    def probe(reader):
        calls.append(reader.limit_id)
        if len(calls) == fail_at:
            raise subprocess.TimeoutExpired("agy", 30)
        return readings.pop(0)

    monkeypatch.setattr(agy_usage.AgyUsageReader, "read_all", read_all)
    monkeypatch.setattr(agy_usage.AgyUsageReader, "_read", probe)
    req = eph.Request(job, "it-1", repo="o/n", harness="agy", pr=3 if job == "review" else None)
    ticket = eph.ticket_for(req, harness="agy", priority=1, requester="boss", now=time.time())
    ticket["preflight_overrides"] = {"governor": "synthetic test"}
    with eph.lock(root):
        eph.enqueue(root, ticket)
    assert _st(root, "--drain") == cli.OK
    assert calls == ["Gemini Models"] * fail_at
    kept, = eph.tickets(root)
    assert kept["id"] == ticket["id"] and kept["enqueued_at"] == ticket["enqueued_at"]
    assert kept["job"] == job and kept["item"] == req.item and kept["state"] == eph.QUEUED
    assert "quota" in kept["held"]
    assert 0 < kept["not_before"] - time.time() <= eph.HOLD_RETRY_S
    assert _st(root, "--drain") == cli.OK
    assert len(calls) == fail_at and len(eph.tickets(root)) == 1
    assert not launched and not panes._live and not eph.live(root)


@pytest.fixture
def aging(monkeypatch):
    """One unchanging funded answer. Only the clock can make it unusable."""
    clock = time.time
    offset = [0]
    monkeypatch.setattr(time, "time", lambda: clock() + offset[0])
    reset = datetime.fromtimestamp(int(clock()) + 600, timezone.utc)
    bucket = dict(window="weekly", remaining_fraction=0.8,
                  reset_time=reset.isoformat().replace("+00:00", "Z"))
    answer = json.dumps(dict(status="SUCCESS", num_turns=0, command=dict(
        name="usage", data=dict(groups=[dict(name="Gemini Models", buckets=[bucket])]))))
    events = []

    def usage(argv, **kwargs):
        assert argv[1:] == ["-p", "/usage", "--output-format", "json"]
        events.append("usage")
        return subprocess.CompletedProcess(argv, 0, answer)

    def expire():
        # Short of the job deadline and the reading's age limit, so neither of
        # those can be what stops the launch.
        offset[0] = reset.timestamp() - clock() + 1

    return events, usage, expire


def _launch_aging(configured, source_home, tmp_path, monkeypatch, route, events, usage):
    root, card, binary = configured
    run = subprocess.run

    def start(argv, **kwargs):
        events.append("start")
        raise ValueError("synthetic stop before model execution")

    def offline(argv, **kwargs):
        if argv[-1] in ("--version", "--st-unknown-isolation-control"):
            return run(argv, **kwargs)
        return (usage if "/usage" in argv else start)(argv, **kwargs)

    monkeypatch.setattr(subprocess, "run", offline)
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
    return str(error.value)


@pytest.mark.parametrize("route", ["pane", "headless", "review"])
@pytest.mark.parametrize("crossing", ["never", "before launch", "during probe", "after answer"])
def test_weekly_reading_ages_out_after_admission(configured, review, source_home, tmp_path,
                                                 monkeypatch, aging, route, crossing):
    root = configured[0]
    events, usage, expire = aging
    assert not agy_usage.ephemeral_refusal(root, MODEL, run=usage)
    assert events == ["usage"]
    events.clear()

    def crossing_usage(argv, **kwargs):
        result = usage(argv, **kwargs)
        if crossing == "during probe":
            expire()
        return result

    read = agy_usage.AgyUsageReader._read

    def crossing_read(reader):
        readings = read(reader)
        if crossing == "after answer":
            expire()
        return readings

    monkeypatch.setattr(agy_usage.AgyUsageReader, "_read", crossing_read)
    if crossing == "before launch":
        expire()
    error = _launch_aging(configured, source_home, tmp_path, monkeypatch, route,
                          events, crossing_usage)
    assert events == (["usage", "start"] if crossing == "never" else ["usage"])
    assert ("synthetic stop" if crossing == "never" else "quota") in error
    assert not review[3]


@pytest.mark.parametrize("route", ["pane", "headless", "review"])
@pytest.mark.parametrize("crossing", [False, True])
def test_weekly_reading_ages_out_after_probe(configured, review, source_home, tmp_path,
                                             monkeypatch, aging, route, crossing):
    from shantytown import agy_auth

    events, usage, expire = aging
    check = "staged_token" if route == "review" else "revalidate"
    original = getattr(agy_auth, check)

    def slow_check(*args):
        result = original(*args)
        if events == ["usage"]:
            events.append("checked")
            if crossing:
                expire()
        return result

    monkeypatch.setattr(agy_auth, check, slow_check)
    error = _launch_aging(configured, source_home, tmp_path, monkeypatch, route, events, usage)
    assert events == ["usage", "checked"] + ([] if crossing else ["start"])
    assert ("quota" if crossing else "synthetic stop") in error
    assert not review[3]


@pytest.mark.parametrize("job", ["task", "review"])
@pytest.mark.parametrize("crossing", [None, "provision", "runtime"])
def test_weekly_reading_ages_out_during_provisioning(store, monkeypatch, aging, job, crossing):
    from shantytown import cli
    from test_ephemeral import _agy_quota, _st

    root, panes, launched = store
    read_all = agy_usage.AgyUsageReader.read_all
    read = agy_usage.AgyUsageReader._read
    _agy_quota(root, monkeypatch)
    events, usage, expire = aging

    def offline_read(reader):
        reader.run = usage
        return read(reader)

    monkeypatch.setattr(agy_usage.AgyUsageReader, "read_all", read_all)
    monkeypatch.setattr(agy_usage.AgyUsageReader, "_read", offline_read)
    provision = cli._ensure_job_role_settings

    def slow_provision(root, card):
        written = provision(root, card)
        assert Path(card.workspace).is_dir() and eph.live(root)
        events.append("provisioned")
        if crossing == "provision":
            expire()
        return written

    runtime = cli._runtime

    def slow_runtime(*args):
        result = runtime(*args)
        if crossing == "runtime" and events == ["usage", "provisioned", "usage"]:
            expire()
        return result

    monkeypatch.setattr(cli, "_runtime", slow_runtime)

    monkeypatch.setattr(cli, "_ensure_job_role_settings", slow_provision)
    args = ["--pr", "3"] if job == "review" else []
    rc = _st(root, "--ephemeral", "--job", job, "--item", "it-1",
             "--harness", "agy", "--repo", "o/n", *args)
    assert events == ["usage", "provisioned", "usage"]
    if crossing:
        assert rc == cli.REFUSED
        assert not launched and not panes._live and not eph.live(root)
    else:
        assert rc == cli.OK and len(launched) == 1 and len(panes._live) == 1
