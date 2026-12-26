"""A deployment that declares the prefix main uses today keeps its series names.

Alert rules and dashboards match series by name. The prefix became a deployment
value with a neutral default, so the one guarantee an existing deployment needs
is that declaring its current prefix reproduces main's textfiles byte for byte.
GOLDEN below was rendered by main's code, before the prefix was configurable,
from exactly the inputs _render builds here, with main's built-in prefix word
replaced by TODAY in its source: the public suite carries no deployment's name.
"""
import json
import os

from shantytown import fleet_storage, gaming, quiet_notice, quiet_time

# A neutral stand-in for the prefix a deployment already uses: main had it built in.
TODAY = 'legacy'

GOLDEN = {
    'gaming': (
        '# HELP legacy_gaming_session_active Local gaming hold including manual override.\n'
        '# TYPE legacy_gaming_session_active gauge\n'
        'legacy_gaming_session_active 1\n'
        '# HELP legacy_gaming_probe_ok Whether current automatic evidence is readable.\n'
        '# TYPE legacy_gaming_probe_ok gauge\n'
        'legacy_gaming_probe_ok 1\n'
        '# HELP legacy_gaming_probe_timestamp_seconds Last scheduled observation.\n'
        '# TYPE legacy_gaming_probe_timestamp_seconds gauge\n'
        'legacy_gaming_probe_timestamp_seconds 200\n'
        '# HELP legacy_gaming_session_start_timestamp_seconds Current hold start.\n'
        '# TYPE legacy_gaming_session_start_timestamp_seconds gauge\n'
        'legacy_gaming_session_start_timestamp_seconds 100\n'
        '# HELP legacy_gaming_present_idle Weak idle advisory; never lifts the hold.\n'
        '# TYPE legacy_gaming_present_idle gauge\n'
        'legacy_gaming_present_idle 1\n'
        '# TYPE legacy_gaming_gpu_busy_percent gauge\n'
        'legacy_gaming_gpu_busy_percent 55.5\n'
        '# TYPE legacy_gaming_tree_cpu_percent gauge\n'
        'legacy_gaming_tree_cpu_percent 12.0\n'
        'legacy_gaming_app_present{appid="42"} 1\n'
    ),
    'quiet_time': (
        '# HELP legacy_gaming_session_active Local gaming hold including manual override.\n'
        '# TYPE legacy_gaming_session_active gauge\n'
        'legacy_gaming_session_active 1\n'
        '# HELP legacy_gaming_probe_ok Whether current automatic evidence is readable.\n'
        '# TYPE legacy_gaming_probe_ok gauge\n'
        'legacy_gaming_probe_ok 1\n'
        '# HELP legacy_gaming_probe_timestamp_seconds Last scheduled observation.\n'
        '# TYPE legacy_gaming_probe_timestamp_seconds gauge\n'
        'legacy_gaming_probe_timestamp_seconds 200\n'
        '# HELP legacy_gaming_session_start_timestamp_seconds Current hold start.\n'
        '# TYPE legacy_gaming_session_start_timestamp_seconds gauge\n'
        'legacy_gaming_session_start_timestamp_seconds 100\n'
        '# HELP legacy_gaming_present_idle Weak idle advisory; never lifts the hold.\n'
        '# TYPE legacy_gaming_present_idle gauge\n'
        'legacy_gaming_present_idle 1\n'
        '# TYPE legacy_gaming_gpu_busy_percent gauge\n'
        'legacy_gaming_gpu_busy_percent 55.5\n'
        '# TYPE legacy_gaming_tree_cpu_percent gauge\n'
        'legacy_gaming_tree_cpu_percent 12.0\n'
        'legacy_gaming_app_present{appid="42"} 1\n'
        '# TYPE legacy_quiet_time_hold_active gauge\n'
        'legacy_quiet_time_hold_active 1\n'
        '# HELP legacy_quiet_time_build_hold_active Heavy local builds (cargo) refused.\n'
        '# TYPE legacy_quiet_time_build_hold_active gauge\n'
        'legacy_quiet_time_build_hold_active 1\n'
        '# HELP legacy_quiet_time_throttled Crew CPU slowdown applies (a hold, or a shader compile).\n'
        '# TYPE legacy_quiet_time_throttled gauge\n'
        'legacy_quiet_time_throttled 1\n'
        '# HELP legacy_quiet_time_probe_enabled Automatic detector observation is enabled.\n'
        '# TYPE legacy_quiet_time_probe_enabled gauge\n'
        'legacy_quiet_time_detector_active{reason="gaming"} 1\n'
        'legacy_quiet_time_probe_enabled{reason="gaming"} 1\n'
        'legacy_quiet_time_probe_ok{reason="gaming"} 1\n'
        'legacy_quiet_time_probe_timestamp_seconds{reason="gaming"} 200\n'
        'legacy_quiet_time_detector_active{reason="media"} 0\n'
        'legacy_quiet_time_probe_enabled{reason="media"} 1\n'
        'legacy_quiet_time_probe_ok{reason="media"} 1\n'
        'legacy_quiet_time_probe_timestamp_seconds{reason="media"} 300\n'
        'legacy_quiet_time_detector_active{reason="shader"} 0\n'
        'legacy_quiet_time_probe_enabled{reason="shader"} 0\n'
    ),
    'quiet_notice': (
        '# TYPE legacy_quiet_time_notice_pending gauge\n'
        'legacy_quiet_time_notice_pending 1\n'
        '# HELP legacy_quiet_time_notice_pending_oldest_seconds Age of the oldest undelivered quiet-time notice.\n'
        '# TYPE legacy_quiet_time_notice_pending_oldest_seconds gauge\n'
        'legacy_quiet_time_notice_pending_oldest_seconds 100\n'
        '# TYPE legacy_quiet_time_notice_pending_by_reason gauge\n'
        'legacy_quiet_time_notice_pending_by_reason{reason="unreadable"} 1\n'
    ),
    'fleet_storage': (
        '# TYPE legacy_eph_reaped_bytes_total counter\n'
        'legacy_eph_reaped_bytes_total{trigger="job-end"} 1024\n'
        'legacy_eph_reaped_bytes_total{trigger="pressure"} 7\n'
        '# TYPE legacy_eph_storage_bytes gauge\n'
        'legacy_eph_storage_bytes{kind="build",decision="delete"} 10\n'
        'legacy_eph_storage_bytes{kind="whole",decision="keep"} 5\n'
    ),
}


def _render(root):
    (root / 'storage').mkdir()
    (root / 'storage' / 'reaped.json').write_text(json.dumps({'job-end': 1024, 'pressure': 7}))
    (root / 'notify').mkdir()
    ledger = root / 'notify' / 'quiet_time_delivery.json'
    ledger.write_text('{not json')  # unreadable: renders the by-reason series too
    os.utime(ledger, (900, 900))
    g = gaming.Status('gaming', ('42', 'x1'), since=100, observed=200,
                      gpu_busy=55.5, game_cpu=12.0, game_present_idle=True)
    status = quiet_time.Status((('gaming', g),
                                ('media', gaming.Status('active', observed=300)),
                                ('shader', gaming.Status('off'))))
    rows = [{'kind': 'build', 'decision': 'delete', 'bytes': 10}, {'kind': 'whole', 'bytes': 5}]
    return {'gaming': gaming.metrics(g),
            'quiet_time': quiet_time.metrics(status),
            'quiet_notice': quiet_notice.metrics(root, now=1000),
            'fleet_storage': fleet_storage.metrics(root, rows)}


def _declare(root, monkeypatch, prefix):
    root.joinpath('shantytown.toml').write_text(f'[env]\nSHANTY_METRICS_PREFIX = "{prefix}"\n')
    # gaming and quiet-time render without a root argument and find it here.
    monkeypatch.setenv('SHANTY_ROOT', str(root))


def test_declared_prefix_reproduces_main_byte_for_byte(tmp_path, monkeypatch):
    _declare(tmp_path, monkeypatch, TODAY)
    assert _render(tmp_path) == GOLDEN


def test_undeclared_prefix_renames_every_series(tmp_path, monkeypatch):
    # The hazard the declaration exists for: with no value, no line main wrote
    # survives, so every alert and dashboard keyed on those names goes silent.
    monkeypatch.setenv('SHANTY_ROOT', str(tmp_path))
    got = _render(tmp_path)
    for name, text in got.items():
        assert text != GOLDEN[name]
        assert TODAY + '_' not in text
        assert 'shantytown_' in text
