"""SkillLibrary CLI package (`skillctl`)."""

from __future__ import annotations

import sys

sys.dont_write_bytecode = True

from . import (
    cli,
    connect,
    constants,
    git_ops,
    installer,
    maintenance,
    metadata,
    migrate,
    scanner,
    state,
    updates,
)

_SUBMODULES = (
    constants,
    state,
    scanner,
    metadata,
    git_ops,
    connect,
    installer,
    updates,
    maintenance,
    migrate,
    cli,
)

_SKIP_EXPORTS = {
    "annotations",
    "Any",
    "Path",
    "PurePosixPath",
    "argparse",
    "concurrent",
    "dataclass",
    "defaultdict",
    "difflib",
    "dt",
    "hashlib",
    "io",
    "json",
    "os",
    "plistlib",
    "re",
    "shlex",
    "shutil",
    "stat",
    "subprocess",
    "sys",
    "tarfile",
    "tempfile",
    "tomllib",
    "unquote",
    "urlparse",
    "zipimport",
}

_EXPORTED_SYMBOLS: set[str] = set()
for _mod in _SUBMODULES:
    for _name, _obj in vars(_mod).items():
        if _name.startswith("__") and _name.endswith("__"):
            continue
        if _name in _SKIP_EXPORTS:
            continue
        if _name not in globals():
            globals()[_name] = _obj
            _EXPORTED_SYMBOLS.add(_name)

main = cli.main

__all__ = sorted(name for name in _EXPORTED_SYMBOLS if not name.startswith("_"))
