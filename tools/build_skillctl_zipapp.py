#!/usr/bin/env python3
"""Deterministic zero-dependency builder for `skillctl.pyz` and Windows `skillctl.cmd`."""

from __future__ import annotations

import argparse
import io
import os
import sys
import tempfile
import zipfile
from pathlib import Path

sys.dont_write_bytecode = True

FIXED_ZIP_DATE = (2026, 1, 1, 0, 0, 0)
ZIPAPP_MAIN_PY = """\"\"\"Zipapp entrypoint for skillctl.pyz.\"\"\"

from __future__ import annotations

import sys

sys.dont_write_bytecode = True

from skillctl_pkg.cli import main

if __name__ == "__main__":
    raise SystemExit(main())
"""


def render_windows_cmd_wrapper(pyz_filename: str = "skillctl.pyz") -> str:
    """Return CRLF Windows `.cmd` launcher invoking the sibling zipapp without file associations."""
    lines = [
        "@echo off",
        "setlocal",
        'py -3 -c "import sys" >nul 2>nul',
        "if %errorlevel%==0 (",
        f'  py -3 -B "%~dp0{pyz_filename}" %*',
        "  exit /b %errorlevel%",
        ")",
        'python -c "import sys" >nul 2>nul',
        "if %errorlevel%==0 (",
        f'  python -B "%~dp0{pyz_filename}" %*',
        "  exit /b %errorlevel%",
        ")",
        'python3 -c "import sys" >nul 2>nul',
        "if %errorlevel%==0 (",
        f'  python3 -B "%~dp0{pyz_filename}" %*',
        "  exit /b %errorlevel%",
        ")",
        "echo error: Python 3.10+ is required to run skillctl. 1>&2",
        "exit /b 1",
        "",
    ]
    return "\r\n".join(lines)


def _atomic_write_bytes(dest: Path, data: bytes, mode: int | None = None) -> None:
    dest.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(prefix=f".{dest.name}.", suffix=".tmp", dir=str(dest.parent))
    tmp_path = Path(tmp_name)
    try:
        with os.fdopen(fd, "wb") as fh:
            fh.write(data)
            fh.flush()
            os.fsync(fh.fileno())
        if mode is not None and os.name != "nt":
            os.chmod(tmp_path, mode)
        os.replace(tmp_path, dest)
    except Exception:
        try:
            tmp_path.unlink(missing_ok=True)
        except OSError:
            pass
        raise


def build_zipapp(
    pkg_dir: Path,
    output: Path,
    *,
    interpreter: str = "/usr/bin/env python3",
) -> Path:
    """Build a deterministic, executable `skillctl.pyz` zipapp from `tools/skillctl_pkg/`."""
    pkg_dir = pkg_dir.resolve()
    if not pkg_dir.is_dir() or not (pkg_dir / "__init__.py").is_file():
        raise FileNotFoundError(f"skillctl_pkg directory not found at {pkg_dir}")

    buf = io.BytesIO()
    if interpreter:
        buf.write(f"#!{interpreter}\n".encode("utf-8"))

    with zipfile.ZipFile(buf, mode="w", compression=zipfile.ZIP_DEFLATED, compresslevel=9) as zf:
        main_info = zipfile.ZipInfo(filename="__main__.py", date_time=FIXED_ZIP_DATE)
        main_info.compress_type = zipfile.ZIP_DEFLATED
        main_info.external_attr = 0o644 << 16
        zf.writestr(main_info, ZIPAPP_MAIN_PY.encode("utf-8"))

        py_files = sorted(
            p
            for p in pkg_dir.rglob("*.py")
            if "__pycache__" not in p.parts and p.is_file()
        )
        if not py_files:
            raise RuntimeError(f"no Python source files found inside {pkg_dir}")

        for src_path in py_files:
            rel = src_path.relative_to(pkg_dir).as_posix()
            arcname = f"{pkg_dir.name}/{rel}"
            info = zipfile.ZipInfo(filename=arcname, date_time=FIXED_ZIP_DATE)
            info.compress_type = zipfile.ZIP_DEFLATED
            info.external_attr = 0o644 << 16
            zf.writestr(info, src_path.read_bytes())

    _atomic_write_bytes(output, buf.getvalue(), mode=0o755)
    return output


def write_windows_cmd_wrapper(output: Path, *, pyz_filename: str = "skillctl.pyz") -> Path:
    """Write the Windows `skillctl.cmd` wrapper alongside `skillctl.pyz`."""
    content = render_windows_cmd_wrapper(pyz_filename=pyz_filename).encode("ascii")
    _atomic_write_bytes(output, content, mode=0o755)
    return output


def main(argv: list[str] | None = None) -> int:
    default_pkg = Path(__file__).resolve().parent / "skillctl_pkg"
    parser = argparse.ArgumentParser(description="Build standalone skillctl.pyz zipapp and optional skillctl.cmd wrapper.")
    parser.add_argument("--pkg-dir", default=str(default_pkg), help="Path to tools/skillctl_pkg directory")
    parser.add_argument("--output", required=True, help="Destination path for skillctl.pyz")
    parser.add_argument("--cmd-output", default="", help="Optional destination path for Windows skillctl.cmd wrapper")
    parser.add_argument("--interpreter", default="/usr/bin/env python3", help="Shebang interpreter for the zipapp")
    args = parser.parse_args(argv)

    out_path = build_zipapp(Path(args.pkg_dir), Path(args.output), interpreter=args.interpreter)
    if args.cmd_output:
        write_windows_cmd_wrapper(Path(args.cmd_output), pyz_filename=out_path.name)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
