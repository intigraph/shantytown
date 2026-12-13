"""SdTracker.create argv against the real `sd` CLI's argument parser.

A flag sd does not know is a parse error (exit 2) before any store contact, so
every create carrying it fails. The files tracker accepts any field and cannot
catch that. These tests point sd at a closed local port: a parse error exits 2,
while accepted arguments go on to fail at the store connection with a different
exit. Nothing can be written.
"""
import shutil
import subprocess

import pytest

from shantytown.sd import SdTracker

SD = shutil.which("sd")
CLOSED_PORT = "http://127.0.0.1:9"

# Every keyword shantytown passes to tracker.create, plus the mapped ones.
FIELDS = dict(assignee="someone", description="body", labels="a,b", priority=2,
              parent="work-1", status="closed", close_reason="done",
              due_at="2026-12-20T00:00:00Z")


def _argv(**fields):
    tracker = SdTracker(store="/synthetic/store", prefix="work")
    seen = []

    def capture(*args):
        seen.append(list(args))
        return subprocess.CompletedProcess(args, 0, '{"id": "work-2"}', "")
    tracker._bd = capture
    tracker.create("Contract probe", **fields)
    (argv,) = seen
    return argv


def test_mapped_fields_use_sd_spelling():
    argv = _argv(**FIELDS)
    assert "--reason=done" in argv and "--due=2026-12-20T00:00:00Z" in argv
    assert not any(a.startswith(("--close-reason", "--due-at")) for a in argv)


@pytest.mark.skipif(SD is None, reason="sd CLI not installed")
@pytest.mark.parametrize("field", sorted(FIELDS))
def test_real_sd_parser_accepts_each_create_flag(field, tmp_path):
    fields = {field: FIELDS[field]}
    if field == "close_reason":
        fields["status"] = "closed"   # sd requires the pair
    argv = _argv(**fields)
    # sd marks its working directory with a project id; keep it out of the checkout.
    run = subprocess.run([SD, *argv, "--dry-run", "--quipu", CLOSED_PORT], cwd=tmp_path,
                         capture_output=True, text=True, timeout=30)
    assert "unexpected argument" not in run.stderr, run.stderr
    assert run.returncode != 2, run.stderr
