#!/usr/bin/env python3
"""Run ytstr from a source checkout: ./ytstr.py [args]"""

import os
import shutil
import sys

ROOT = os.path.dirname(os.path.abspath(__file__))

if __name__ != "__main__":
    # This file shares its name with the package. If Python finds it first, as
    # it does when started from the repo root, stand in for the package.
    __path__ = [os.path.join(ROOT, "src", "ytstr")]
    with open(os.path.join(__path__[0], "__init__.py"), encoding="utf-8") as f:
        exec(f.read())

if __name__ == "__main__":
    venv_entry = os.path.join(ROOT, ".venv", "bin", "ytstr")
    if os.access(venv_entry, os.X_OK):
        os.execv(venv_entry, [venv_entry, *sys.argv[1:]])
    if shutil.which("uv"):
        os.execvp("uv", ["uv", "run", "--project", ROOT, "ytstr", *sys.argv[1:]])
    sys.exit("ytstr: run ./install.sh first, or install uv (https://docs.astral.sh/uv/)")
