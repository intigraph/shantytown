"""A job record says how large its first message was, never what it said."""
from __future__ import annotations

import json

import pytest

from shantytown import ephemeral as eph, launch_prompt
from tests.test_ephemeral_delivery import ClaudePane, spawn  # noqa: F401 -- fixture


@pytest.fixture(autouse=True)
def fresh_template_hash():
    launch_prompt.template_sha256.cache_clear()
    yield
    launch_prompt.template_sha256.cache_clear()


def test_a_launch_records_the_size_of_exactly_what_was_typed(spawn):  # noqa: F811
    claude = ClaudePane()
    rc, rec, _ = spawn(claude)
    assert rec["state"] == eph.LIVE
    got = rec["launch_prompt"]
    assert set(got) == {"bytes", "st", "template_sha256"}
    assert got["bytes"] == len("".join(claude.typed).encode())
    assert got["template_sha256"] == launch_prompt.template_sha256()


def test_bytes_are_utf8_bytes_and_the_text_is_not_kept():
    got = launch_prompt.measure("größe-secret")
    assert got["bytes"] == 14
    assert "secret" not in json.dumps(got)


@pytest.mark.parametrize("name", ["_COMMON", "_SLIM_TASK", "TEST_DEPS_LINE"])
def test_a_changed_template_changes_the_hash(monkeypatch, name):
    before = launch_prompt.template_sha256()
    monkeypatch.setattr(eph, name, getattr(eph, name) + " One more rule.")
    launch_prompt.template_sha256.cache_clear()
    assert launch_prompt.template_sha256() != before


def test_a_sentence_written_inside_the_builder_counts_as_wording(monkeypatch):
    before = launch_prompt.template_sha256()
    code = eph.prompt.__code__
    changed = tuple(c + " Now." if isinstance(c, str) and c.startswith("FIRST TOOL CALL") else c
                    for c in code.co_consts)
    assert changed != code.co_consts
    monkeypatch.setattr(eph.prompt, "__code__", code.replace(co_consts=changed))
    launch_prompt.template_sha256.cache_clear()
    assert launch_prompt.template_sha256() != before


def test_a_failed_measurement_never_stops_the_launch(spawn, monkeypatch):  # noqa: F811
    def broken(text):
        raise RuntimeError("no git here")
    monkeypatch.setattr(launch_prompt, "measure", broken)
    _, rec, _ = spawn(ClaudePane())
    assert rec["state"] == eph.LIVE and "launch_prompt" not in rec


def test_crew_launches_have_no_job_record_to_write(tmp_path):
    launch_prompt.record(tmp_path, "eph-task-a1b2c3", "text")
    assert eph.read(tmp_path, "eph-task-a1b2c3") is None
