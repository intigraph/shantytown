"""Offline candidate for small hosted skills. No provisioning or trust discovery."""

import hashlib
import os
import re
import stat
from contextlib import contextmanager
from pathlib import Path
from typing import NamedTuple


class SkillPin(NamedTuple):
    name: str
    version: str
    # Keep pairs until validation so duplicate paths cannot silently overwrite.
    files: tuple[tuple[str, str], ...]


class SkillSnapshot(NamedTuple):
    pin: SkillPin
    files: tuple[tuple[str, bytes], ...]


def _component(value: str) -> None:
    if not re.fullmatch(r"[a-zA-Z0-9_][a-zA-Z0-9_.-]*", value) or value.endswith("."):
        raise ValueError(f"unsafe skill component {value!r}")


def _inventory(pin: SkillPin) -> dict[str, str]:
    expected = {}
    spellings = {}
    for path, digest in pin.files:
        if not re.fullmatch("[0-9a-f]{64}", digest):
            raise ValueError(f"invalid SHA-256 for {path!r}")
        prefix = ""
        for part in path.split("/"):
            _component(part)
            prefix += part
            if spellings.setdefault(prefix.lower(), prefix) != prefix:
                raise ValueError(f"ambiguous path {path!r}")
            prefix += "/"
        if path in expected:
            raise ValueError(f"duplicate file {path!r}")
        expected[path] = digest
    if "SKILL.md" not in expected:
        raise ValueError("missing SKILL.md pin")
    return expected


@contextmanager
def _directory(parent: int | None, name: str):
    fd = os.open(name, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW, dir_fd=parent)
    try:
        yield fd
    finally:
        os.close(fd)


def _capture(fd: int, prefix: str, expected: dict[str, str], files: dict[str, bytes]):
    # Descend only into pinned directories. Even an extra empty folder is drift.
    for name in os.listdir(fd):
        _component(name)
        path = prefix + name
        if path in expected:
            # A FIFO substituted for a document must not hang verification.
            flags = os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK
            with os.fdopen(os.open(name, flags, dir_fd=fd), "rb") as stream:
                info = os.fstat(stream.fileno())
                if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1:
                    raise ValueError(f"expected single-link regular file at {path}")
                content = stream.read()
            if hashlib.sha256(content).hexdigest() != expected[path]:
                raise ValueError(f"content mismatch at {path}")
            files[path] = content
        elif any(key.startswith(path + "/") for key in expected):
            with _directory(fd, name) as child:
                _capture(child, path + "/", expected, files)
        else:
            raise ValueError(f"unexpected entry {path}")


def verified_snapshot(root: Path, name: str, version: str,
                      approved: tuple[SkillPin, ...]) -> SkillSnapshot:
    """Read root/version/name from a stationary fixture under a trusted parent.

    Supply approvals separately. Replace a prior snapshot only with a successful
    return value. Neither verification nor later reads write to the source.
    """
    _component(name)
    _component(version)
    matches = [pin for pin in approved if (pin.name.lower(), pin.version.lower())
               == (name.lower(), version.lower())]
    if len(matches) != 1 or (matches[0].name, matches[0].version) != (name, version):
        raise ValueError("expected one exact approved skill version")
    pin = matches[0]
    expected = _inventory(pin)
    files = {}
    with _directory(None, os.fspath(root)) as base, _directory(base, version) as release:
        with _directory(release, name) as skill:
            _capture(skill, "", expected, files)
    if missing := expected.keys() - files.keys():
        raise ValueError(f"missing files {sorted(missing)}")
    return SkillSnapshot(pin, tuple(sorted(files.items())))
