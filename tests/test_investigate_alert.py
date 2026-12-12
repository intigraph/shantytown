import hashlib

import pytest

from shantytown.investigate_alert import eligible, episode_id

OWNER = dict(version=1, item='example-1', fingerprint_kind='escalation-bridge',
             fingerprint='0123456789ab', onset_utc='1970-01-01T00:00:01.000000001Z')
EVENT = hashlib.sha256(
    b'chaski.investigate-unacked/v1\n["escalation-bridge","0123456789ab","1970-01-01T00:00:01.000000001Z"]'
).hexdigest()
ROW = dict(identity=OWNER, sre_action='investigate', complete=True, unique=True,
           firing=True, ack_known=True, owner_open=True, acked=False,
           suppressed=False, adopted=False, test=False, canary=False,
           observed_ns=4_000_000_000, ack_deadline_ns=3_000_000_000)


def check(row, event=EVENT):
    return eligible(OWNER, event, row, now_ns=5_000_000_000, interval_ns=10**9)


def test_replay_and_precise_onset():
    assert check(ROW)
    assert check(dict(ROW, revision=23))
    assert not check(ROW, '0' * 64)
    onset = '1970-01-01T00:00:01'
    assert episode_id(dict(OWNER, onset_utc=onset + '.100Z')) == episode_id(
        dict(OWNER, onset_utc=onset + '.1Z'))
    for change in [dict(item='example-2'), dict(onset_utc=onset + 'Z'),
                   dict(fingerprint='abcdef123456'), dict(version=True),
                   dict(fingerprint_kind='alertmanager-native', fingerprint='a' * 16)]:
        assert not check(dict(ROW, identity=OWNER | change))


@pytest.mark.parametrize('key', ROW)
def test_missing_evidence(key):
    assert not check({k: v for k, v in ROW.items() if k != key})


@pytest.mark.parametrize('key', [k for k, v in ROW.items() if isinstance(v, bool)])
def test_recheck_rejects_changed_or_unknown_state(key):
    for value in (not ROW[key], None, int(ROW[key]), 'false'):
        assert not check(ROW | {key: value})


@pytest.mark.parametrize('change', [
    dict(observed_ns=3_999_999_999), dict(observed_ns=5_000_000_001),
    dict(ack_deadline_ns=1_000_000_001), dict(ack_deadline_ns=4_000_000_000),
    dict(ack_deadline_ns=True), dict(sre_action='page'),
])
def test_boundaries(change):
    assert not check(ROW | change)
