"""Module entrypoint for `python3 -m skillctl_pkg` and zipapp execution."""

from __future__ import annotations

import sys

sys.dont_write_bytecode = True

from .cli import main

if __name__ == "__main__":
    raise SystemExit(main())
