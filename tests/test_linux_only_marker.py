"""The linux_only marker skips only off Linux, and only with a named facility."""
from types import SimpleNamespace

import pytest

import conftest


def item(*args, **kwargs):
    marker = None if args == (None,) else SimpleNamespace(args=args, kwargs=kwargs)
    return SimpleNamespace(nodeid='tests/test_x.py::test_y', get_closest_marker=lambda name: marker)


def test_skips_off_linux_with_the_facility_named():
    assert conftest.linux_only_skip(item('/proc'), 'darwin') == 'Linux-only: /proc'
    assert conftest.linux_only_skip(item(facility='/proc'), 'darwin') == 'Linux-only: /proc'


def test_runs_on_linux_and_without_the_marker():
    # Linux must collect and run every marked test as before.
    assert conftest.linux_only_skip(item('/proc'), 'linux') is None
    assert conftest.linux_only_skip(item(None), 'darwin') is None


@pytest.mark.parametrize('args', [(), ('',), ('  ',), (3,)])
@pytest.mark.parametrize('platform', ['linux', 'darwin'])
def test_a_marker_without_a_facility_is_refused_on_every_platform(args, platform):
    with pytest.raises(pytest.UsageError, match='needs the facility'):
        conftest.linux_only_skip(item(*args), platform)
