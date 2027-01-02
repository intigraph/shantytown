"""Receipts of an unattended producer are not ready work: not fed, not counted."""
import copy
import dataclasses

import pytest

from shantytown import config, feed_check, operator_policy, stop_event
from shantytown.inbox import is_receipt, is_unfeedable
from shantytown.notify import LeadStallAlerter
from shantytown.priority_advisory import workable
from shantytown.stop_event import _assigned_to
from test_idle_held_work import ADMIN, IDLE, LEAD, _Panes, _Reg, _Runtime

LABEL = "example-receipt"
ADMIN = dataclasses.replace(ADMIN, name="boss")
LEAD = dataclasses.replace(LEAD, name="lead", reports_to="boss")


def _receipt(n, **extra):
    return dict(dict(id=f"r-{n}", title=f"run {n}", assignee="crew/lead", status="open",
                     priority=2, issue_type="ops", labels=[LABEL]), **extra)


WORK = dict(id="w-1", title="real work", assignee="crew/lead", status="open",
            priority=2, issue_type="task", labels=["docs"])


@pytest.fixture
def deployment(tmp_path, monkeypatch):
    """A deployment whose shantytown.toml holds the given text."""
    def write(body):
        root = tmp_path / "deployment"
        root.mkdir(exist_ok=True)
        (root / "shantytown.toml").write_text(body)
        monkeypatch.setenv("SHANTY_ROOT", str(root))
        monkeypatch.setattr(operator_policy, "_RECEIPT_CACHE", {})
        return root
    return write


@pytest.fixture
def configured(deployment):
    return deployment(f'[haul]\nreceipt_labels = ["{LABEL}", "second-receipt"]\n')


def _sweep(tmp_path, ready):
    """Two passes, the second past the threshold: (leads raised, messages, log)."""
    reg, clock, pushed, logged = _Reg([ADMIN, LEAD]), {"t": 1000.0}, [], []
    alerter = LeadStallAlerter(
        tmp_path, reg, _Panes({"p-s": "", "p-e": IDLE}), _Runtime(),
        push=lambda reg, panes, message: pushed.append(message) or "boss",
        in_progress=lambda: [{"id": "a-1", "assignee": "crew/lead"}], ready=lambda: ready,
        live_jobs=lambda: [], threshold_min=15, now=lambda: clock["t"], log=logged.append)
    alerter.sweep(reg.all().exact())
    clock["t"] += 60 * 60
    return alerter.sweep(reg.all().exact()), pushed, logged


def test_a_lead_holding_only_receipts_raises_no_notice(tmp_path, configured):
    rows = [_receipt(1), _receipt(2, labels=["Second-Receipt"])]
    before = copy.deepcopy(rows)
    raised, pushed, logged = _sweep(tmp_path, rows)
    assert raised == [] and pushed == []
    assert "lead-stalled: lead: 2 automatic receipt(s) left out of ready work" in logged
    assert rows == before


def test_one_real_item_beside_receipts_raises_the_notice_with_only_that_item(tmp_path, configured):
    raised, (message,), _ = _sweep(tmp_path, [_receipt(1), WORK, _receipt(2)])
    assert raised == ["lead"]
    assert "holding 1 ready item(s): w-1." in message and "r-1" not in message


def test_without_the_setting_the_notice_is_as_before(tmp_path, deployment):
    """The names come from the deployment: none configured, none left out."""
    deployment("")
    raised, (message,), logged = _sweep(tmp_path, [_receipt(1)])
    assert raised == ["lead"] and "r-1" in message
    assert not any("receipt" in line for line in logged)


def _stop(monkeypatch, capsys, ready):
    """One stop of the lead: (claimed items, captured output)."""
    claims = []
    monkeypatch.setattr(stop_event, "_bd_json", lambda args, cwd, **kw: (
        ready if args[0] == "ready" else
        claims.append(args[1]) or [] if args[0] == "update" else []))
    stop_event._haul(_Reg([LEAD]), _Panes({"p-e": "❯ "}), "lead", None)
    return claims, capsys.readouterr()


def test_a_stop_feeds_no_receipt(monkeypatch, capsys, configured):
    claims, out = _stop(monkeypatch, capsys, [_receipt(1)])
    assert claims == [] and out.out == ""
    assert "haul: lead: 1 automatic receipt(s) left out of ready work" in out.err


def test_a_stop_feeds_the_real_item_beside_a_receipt(monkeypatch, capsys, configured):
    claims, out = _stop(monkeypatch, capsys, [_receipt(1), WORK])
    assert claims == ["w-1"]
    assert "you hold 1 ready item(s): w-1" in out.out


@pytest.mark.parametrize("rollback", ["1", "0"])
def test_every_feed_reader_gives_the_same_answer(monkeypatch, configured, rollback):
    # With the operations-record rule rolled back, only the shared predicate is left.
    monkeypatch.setenv("ST_OPS_RECORD_EXCLUSION", rollback)
    receipt = _receipt(1)
    assert _assigned_to("lead", [receipt, WORK]) == [WORK]
    assert feed_check.hauls([receipt, WORK]) == {"lead": ["w-1"]}
    assert feed_check.dispatchable(set(), [dict(receipt, assignee=""), dict(WORK, assignee="")]) == [
        ("w-1", "real work")]
    assert not workable(receipt) and workable(WORK)


@pytest.mark.parametrize("row", [
    _receipt(1, issue_type="task"),                 # a task about the producer
    _receipt(1, labels=["example-receipt-fix"]),    # a longer label is another label
    _receipt(1, labels=[]),
    _receipt(1, labels=None),                       # labels that could not be read
    _receipt(1, labels=LABEL),                      # a bare string is not a label list
], ids=["other-type", "other-label", "no-labels", "null-labels", "string-labels"])
def test_type_and_label_are_both_needed(configured, row):
    assert _assigned_to("lead", [row]) == [row]


def test_a_malformed_label_still_raises_as_before(configured):
    with pytest.raises(AttributeError):
        _assigned_to("lead", [_receipt(1, labels=[7])])


def test_ordinary_work_never_reads_the_setting(monkeypatch):
    monkeypatch.setattr(operator_policy, "receipt_labels",
                        lambda root=None: pytest.fail("config read for ordinary work"))
    assert not is_receipt("task", [LABEL])
    assert not is_unfeedable("real work", [LABEL])


def test_an_unreadable_config_keeps_the_notice_and_says_so(tmp_path, deployment, capsys):
    deployment(f'[haul]\nreceipt_labels = ["{LABEL}"]\n\n[hibernate]\nno_such_key = 1\n')
    raised, (message,), _ = _sweep(tmp_path, [_receipt(1)])
    assert raised == ["lead"] and "r-1" in message
    assert capsys.readouterr().err.count("receipt labels may be incomplete") == 1


def test_an_edited_config_takes_effect(deployment):
    import os
    root = deployment("")
    assert operator_policy.receipt_labels() == frozenset()
    path = root / "shantytown.toml"
    path.write_text(f'[haul]\nreceipt_labels = ["{LABEL}"]\n')
    os.utime(path, ns=(1, 1))
    assert operator_policy.receipt_labels() == {LABEL}


@pytest.mark.parametrize("value", ['"one"', '[""]', '[" padded"]', '[3]'])
def test_an_invalid_setting_is_refused_at_load(tmp_path, value):
    (tmp_path / "shantytown.toml").write_text(f"[haul]\nreceipt_labels = {value}\n")
    with pytest.raises(config.ConfigError, match="haul.receipt_labels"):
        config.load(tmp_path)
