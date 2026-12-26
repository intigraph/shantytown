"""The suite's runtime-directory fixture without a native XDG_RUNTIME_DIR.

macOS sets no XDG_RUNTIME_DIR, and the session fixture used to refuse to start,
so every test errored in conftest on a Mac. These pin both halves: an unset
value gets a private directory, and a set but unsafe one is still refused.
"""
import os
import stat

import pytest

from conftest import _private_runtime_parent


def test_an_unset_runtime_dir_gets_a_private_short_directory(tmp_path):
    root = tmp_path / "r"
    root.mkdir()
    parent, owned = _private_runtime_parent(None, short_root=str(root))
    try:
        assert owned is True
        assert parent.parent == root.resolve()
        assert parent.stat().st_uid == os.getuid()
        assert stat.S_IMODE(parent.stat().st_mode) == 0o700
    finally:
        parent.rmdir()


def test_the_default_fallback_root_is_short_enough_for_sockets():
    parent, owned = _private_runtime_parent("")
    try:
        assert owned is True
        # Per-test dirs (s/rN) and codex's 66-byte control socket suffix for a
        # five-letter card go below this; macOS refuses a path over 103 bytes.
        sock = f"{parent}/s/r999/shantytown/codex/ellie/app-server-control/app-server-control.sock"
        assert len(sock) <= 103, sock
    finally:
        parent.rmdir()


def test_a_set_runtime_dir_is_used_and_not_owned(tmp_path):
    d = tmp_path / "run"
    d.mkdir(mode=0o700)
    d.chmod(0o700)
    parent, owned = _private_runtime_parent(str(d.resolve()))
    assert (parent, owned) == (d.resolve(), False)


def test_a_set_but_shared_runtime_dir_is_still_refused(tmp_path):
    d = tmp_path / "shared"
    d.mkdir()
    d.chmod(0o755)
    with pytest.raises(RuntimeError, match="0700"):
        _private_runtime_parent(str(d.resolve()))
