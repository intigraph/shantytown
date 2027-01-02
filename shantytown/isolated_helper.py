"""Start one of this package's modules under `python -I`, wherever the package lives.

`-I` keeps the working directory, PYTHONPATH and the user site off the import
path, so a job's checkout cannot supply the module. It also hides a package that
the interpreter does not have installed: the protected job controller runs from a
private application directory, and every `-I -m shantytown.x` it started there
ended with "No module named shantytown".
"""
from __future__ import annotations

from pathlib import Path
import subprocess
import sys

# The directory that holds the running package, never the caller's directory.
APPLICATION = str(Path(__file__).resolve().parents[1])

# Appended, so the application can never replace a standard library module.
_LOAD = ("import runpy,sys;sys.path.append(sys.argv.pop(1));"
         "runpy.run_module(sys.argv.pop(1),run_name='__main__',alter_sys=True)")


def _installed(python: str) -> bool:
    try:
        return subprocess.run([python, "-I", "-c", "import shantytown"], cwd="/",
                              capture_output=True, timeout=15).returncode == 0
    except (OSError, subprocess.SubprocessError):
        return False


def command(module: str, python: str | None = None) -> list[str]:
    """The argv that runs `module` isolated; append the module's own arguments.

    An installed package keeps the plain `-m` form. A shared commit hook is
    compared byte for byte, so a new form there would read as a foreign hook
    and switch the early commit check off on every host that has one.
    """
    python = python or sys.executable
    if _installed(python):
        return [python, "-I", "-m", module]
    return [python, "-I", "-c", _LOAD, APPLICATION, module]
