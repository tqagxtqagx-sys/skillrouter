#!/usr/bin/env python3
"""Import-compatible CLI shim for `tools/skillctl_pkg`."""

from __future__ import annotations

import argparse
import hashlib
import io
import json
import os
import plistlib
import re
import shutil
import subprocess
import sys
import tarfile
import tempfile
import types
from pathlib import Path
from typing import Any

sys.dont_write_bytecode = True

_TOOLS_DIR = str(Path(__file__).resolve().parent)
if _TOOLS_DIR not in sys.path:
    sys.path.insert(0, _TOOLS_DIR)

import skillctl_pkg as _pkg  # noqa: E402
from skillctl_pkg.cli import main  # noqa: E402

_EXPORTED: dict[str, Any] = {
    name: getattr(_pkg, name) for name in _pkg._EXPORTED_SYMBOLS
}
globals().update(_EXPORTED)

__all__ = list(_pkg.__all__)


class _SkillctlShimModule(types.ModuleType):
    """Module proxy forwarding attribute patches to owning `skillctl_pkg` submodules."""

    def __setattr__(self, name: str, value: Any) -> None:
        super().__setattr__(name, value)
        if not (name.startswith("__") and name.endswith("__")):
            if name in _pkg._EXPORTED_SYMBOLS:
                setattr(_pkg, name, value)
                for submod in _pkg._SUBMODULES:
                    if name in submod.__dict__:
                        setattr(submod, name, value)

    def __delattr__(self, name: str) -> None:
        super().__delattr__(name)
        if not (name.startswith("__") and name.endswith("__")):
            if name in _pkg._EXPORTED_SYMBOLS:
                for submod in _pkg._SUBMODULES:
                    if name in submod.__dict__:
                        delattr(submod, name)


if __name__ != "__main__":
    _proxy = _SkillctlShimModule(__name__, __doc__)
    _proxy.__dict__.update(globals())
    sys.modules[__name__] = _proxy


if __name__ == "__main__":
    raise SystemExit(main())
