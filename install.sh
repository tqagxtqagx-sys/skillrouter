#!/usr/bin/env sh
# Fast prebuilt binary installer for SkillRouter + skillctl CLI (with SHA-256 verification and optional Go fallback).
set -eu

REPO="${SKILLROUTER_REPO:-tqagxtqagx-sys/skillrouter}"
INSTALL_DIR="${SKILLROUTER_INSTALL_DIR:-$HOME/.local/bin}"
VERSION="${SKILLROUTER_VERSION:-latest}"
FROM_SOURCE=0

usage() {
  cat <<'EOF'
Usage: ./install.sh [options]

Options:
  --version <vX.Y.Z|latest>  Release tag to install (default: latest)
  --bin-dir <dir>            Destination directory (default: ~/.local/bin)
  --repo <owner/repo>        GitHub repository (default: tqagxtqagx-sys/skillrouter)
  --from-source              Skip prebuilt release and build from local Go source
  -h, --help                 Show this help message
EOF
}

while [ "$#" -gt 0 ]; do
  case "$1" in
    --version)
      [ "$#" -ge 2 ] || { echo "error: --version requires a value" >&2; exit 2; }
      VERSION="$2"
      shift 2
      ;;
    --bin-dir)
      [ "$#" -ge 2 ] || { echo "error: --bin-dir requires a value" >&2; exit 2; }
      INSTALL_DIR="$2"
      shift 2
      ;;
    --repo)
      [ "$#" -ge 2 ] || { echo "error: --repo requires a value" >&2; exit 2; }
      REPO="$2"
      shift 2
      ;;
    --from-source)
      FROM_SOURCE=1
      shift
      ;;
    -h|--help)
      usage
      exit 0
      ;;
    *)
      echo "error: unknown option '$1'" >&2
      usage >&2
      exit 2
      ;;
  esac
done

detect_os() {
  if [ -n "${SKILLROUTER_OS:-}" ]; then
    printf '%s\n' "$SKILLROUTER_OS"
    return
  fi
  raw_os="$(uname -s 2>/dev/null || echo unknown)"
  case "$raw_os" in
    Darwin) printf 'darwin\n' ;;
    Linux) printf 'linux\n' ;;
    MINGW*|MSYS*|CYGWIN*|Windows_NT) printf 'windows\n' ;;
    *) printf 'unsupported:%s\n' "$raw_os" ;;
  esac
}

detect_arch() {
  if [ -n "${SKILLROUTER_ARCH:-}" ]; then
    printf '%s\n' "$SKILLROUTER_ARCH"
    return
  fi
  raw_arch="$(uname -m 2>/dev/null || echo unknown)"
  # Detect Apple Silicon shells running under Rosetta 2
  if [ "$raw_arch" = "x86_64" ] && [ "$(uname -s 2>/dev/null || true)" = "Darwin" ]; then
    if [ "$(sysctl -n hw.optional.arm64 2>/dev/null || echo 0)" = "1" ]; then
      raw_arch="arm64"
    fi
  fi
  case "$raw_arch" in
    x86_64|amd64) printf 'amd64\n' ;;
    arm64|aarch64) printf 'arm64\n' ;;
    *) printf 'unsupported:%s\n' "$raw_arch" ;;
  esac
}

compute_sha256() {
  file_path="$1"
  if command -v sha256sum >/dev/null 2>&1; then
    sha256sum "$file_path" | awk '{print tolower($1)}'
  elif command -v shasum >/dev/null 2>&1; then
    shasum -a 256 "$file_path" | awk '{print tolower($1)}'
  elif command -v openssl >/dev/null 2>&1; then
    openssl dgst -sha256 "$file_path" | awk '{print tolower($NF)}'
  else
    echo "error: no SHA-256 tool found (need sha256sum, shasum, or openssl)" >&2
    return 1
  fi
}

download_url() {
  url="$1"
  dest="$2"
  if command -v curl >/dev/null 2>&1; then
    if [ -n "${GITHUB_TOKEN:-}" ] && [ "${url#https://github.com/}" != "$url" ]; then
      curl -fsSL -H "Authorization: Bearer ${GITHUB_TOKEN}" -o "$dest" "$url"
    else
      curl -fsSL -o "$dest" "$url"
    fi
    return $?
  elif command -v wget >/dev/null 2>&1; then
    if [ -n "${GITHUB_TOKEN:-}" ] && [ "${url#https://github.com/}" != "$url" ]; then
      wget -q --header="Authorization: Bearer ${GITHUB_TOKEN}" -O "$dest" "$url"
    else
      wget -q -O "$dest" "$url"
    fi
    return $?
  fi
  return 1
}

OS="$(detect_os)"
ARCH="$(detect_arch)"
BIN_NAME="skillrouter"
EXT="tar.gz"
if [ "$OS" = "windows" ]; then
  BIN_NAME="skillrouter.exe"
  EXT="zip"
fi

SCRIPT_DIR="$(CDPATH= cd -- "$(dirname -- "$0")" 2>/dev/null && pwd || pwd)"
TMP_DIR="$(mktemp -d 2>/dev/null || mktemp -d -t skillrouter-install)"
cleanup() {
  rm -rf "$TMP_DIR"
}
trap cleanup EXIT INT TERM

install_from_prebuilt() {
  case "$OS" in
    unsupported:*) return 1 ;;
  esac
  case "$ARCH" in
    unsupported:*) return 1 ;;
  esac
  if [ "$OS" = "windows" ] && [ "$ARCH" != "amd64" ]; then
    return 1
  fi

  ASSET="skillrouter_${OS}_${ARCH}.${EXT}"
  BASE_URL="${SKILLROUTER_RELEASE_BASE_URL:-https://github.com/${REPO}/releases}"

  if [ "$VERSION" = "latest" ]; then
    ASSET_URL="${BASE_URL}/latest/download/${ASSET}"
    SUMS_URL="${BASE_URL}/latest/download/checksums.txt"
  else
    case "$VERSION" in
      v*) TAG="$VERSION" ;;
      *) TAG="v$VERSION" ;;
    esac
    ASSET_URL="${BASE_URL}/download/${TAG}/${ASSET}"
    SUMS_URL="${BASE_URL}/download/${TAG}/checksums.txt"
  fi

  DOWNLOADED=0
  if download_url "$ASSET_URL" "$TMP_DIR/$ASSET" 2>/dev/null && download_url "$SUMS_URL" "$TMP_DIR/checksums.txt" 2>/dev/null; then
    DOWNLOADED=1
  elif [ -z "${SKILLROUTER_RELEASE_BASE_URL:-}" ] && command -v gh >/dev/null 2>&1 && gh auth status >/dev/null 2>&1; then
    if [ "$VERSION" = "latest" ]; then
      if gh release download --repo "$REPO" -p "$ASSET" -p "checksums.txt" -D "$TMP_DIR" --clobber >/dev/null 2>&1; then
        DOWNLOADED=1
      fi
    else
      if gh release download "$TAG" --repo "$REPO" -p "$ASSET" -p "checksums.txt" -D "$TMP_DIR" --clobber >/dev/null 2>&1; then
        DOWNLOADED=1
      fi
    fi
  fi

  if [ "$DOWNLOADED" -ne 1 ]; then
    return 1
  fi

  # Mandatory SHA-256 verification: fail closed on corruption/tampering (never fall back silently)
  EXPECTED_SHA="$(awk -v f="$ASSET" '$2 == f || $2 == ("*" f) { print tolower($1); exit }' "$TMP_DIR/checksums.txt")"
  if [ -z "$EXPECTED_SHA" ]; then
    echo "error: '$ASSET' entry missing from checksums.txt; aborting installation." >&2
    exit 1
  fi

  ACTUAL_SHA="$(compute_sha256 "$TMP_DIR/$ASSET")"
  if [ "$ACTUAL_SHA" != "$EXPECTED_SHA" ]; then
    echo "error: SHA-256 checksum mismatch for $ASSET!" >&2
    echo "  expected: $EXPECTED_SHA" >&2
    echo "  actual:   $ACTUAL_SHA" >&2
    exit 1
  fi

  EXTRACT_DIR="$TMP_DIR/extract"
  mkdir -p "$EXTRACT_DIR"
  if [ "$EXT" = "tar.gz" ]; then
    tar -xzf "$TMP_DIR/$ASSET" -C "$EXTRACT_DIR"
  else
    if command -v unzip >/dev/null 2>&1; then
      unzip -q "$TMP_DIR/$ASSET" -d "$EXTRACT_DIR"
    elif command -v python3 >/dev/null 2>&1; then
      python3 -m zipfile -e "$TMP_DIR/$ASSET" "$EXTRACT_DIR"
    else
      tar -xf "$TMP_DIR/$ASSET" -C "$EXTRACT_DIR"
    fi
  fi

  if [ ! -f "$EXTRACT_DIR/$BIN_NAME" ]; then
    echo "error: '$BIN_NAME' missing inside verified archive '$ASSET'" >&2
    exit 1
  fi

  mkdir -p "$INSTALL_DIR"
  chmod 0755 "$EXTRACT_DIR/$BIN_NAME"
  mv -f "$EXTRACT_DIR/$BIN_NAME" "$INSTALL_DIR/$BIN_NAME"
  echo "Installed prebuilt SkillRouter (${OS}/${ARCH}, sha256=${ACTUAL_SHA%"${ACTUAL_SHA#????????????}"}...) -> $INSTALL_DIR/$BIN_NAME"
  return 0
}

install_from_go_source() {
  if ! command -v go >/dev/null 2>&1; then
    return 1
  fi
  if [ ! -f "$SCRIPT_DIR/cmd/skillrouter/main.go" ]; then
    return 1
  fi
  echo "Building SkillRouter from local Go source..."
  mkdir -p "$INSTALL_DIR"
  (
    cd "$SCRIPT_DIR"
    CGO_ENABLED=0 go build -trimpath -ldflags="-s -w" -o "$TMP_DIR/$BIN_NAME" ./cmd/skillrouter
  )
  chmod 0755 "$TMP_DIR/$BIN_NAME"
  mv -f "$TMP_DIR/$BIN_NAME" "$INSTALL_DIR/$BIN_NAME"
  echo "Built and installed SkillRouter -> $INSTALL_DIR/$BIN_NAME"
  return 0
}

write_windows_cmd_wrapper() {
  dest_cmd="$1"
  cat > "$dest_cmd" <<'EOF'
@echo off
setlocal
py -3 -c "import sys" >nul 2>nul
if %errorlevel%==0 (
  py -3 -B "%~dp0skillctl.pyz" %*
  exit /b %errorlevel%
)
python -c "import sys" >nul 2>nul
if %errorlevel%==0 (
  python -B "%~dp0skillctl.pyz" %*
  exit /b %errorlevel%
)
python3 -c "import sys" >nul 2>nul
if %errorlevel%==0 (
  python3 -B "%~dp0skillctl.pyz" %*
  exit /b %errorlevel%
)
echo error: Python 3.10+ is required to run skillctl. 1>&2
exit /b 1
EOF
}

install_skillctl() {
  SKILLCTL_PYZ_SRC=""
  SKILLCTL_CMD_SRC=""
  SKILLCTL_PY_SRC=""

  if [ "$INSTALL_MODE" = "prebuilt" ]; then
    if [ -f "$TMP_DIR/extract/skillctl.pyz" ]; then
      SKILLCTL_PYZ_SRC="$TMP_DIR/extract/skillctl.pyz"
      if [ -f "$TMP_DIR/extract/skillctl.cmd" ]; then
        SKILLCTL_CMD_SRC="$TMP_DIR/extract/skillctl.cmd"
      fi
    elif [ -f "$TMP_DIR/extract/skillctl.py" ]; then
      SKILLCTL_PY_SRC="$TMP_DIR/extract/skillctl.py"
    else
      echo "note: skillctl.pyz / skillctl.py not bundled inside release archive; skipped installing skillctl CLI to avoid version mismatch with local checkout." >&2
      return 0
    fi
  elif [ -f "$SCRIPT_DIR/tools/build_skillctl_zipapp.py" ] && [ -f "$SCRIPT_DIR/tools/skillctl_pkg/__init__.py" ]; then
    PY_BIN=""
    if command -v python3 >/dev/null 2>&1; then
      PY_BIN="python3"
    elif command -v python >/dev/null 2>&1; then
      PY_BIN="python"
    fi
    if [ -z "$PY_BIN" ]; then
      echo "note: python3 not found locally; skipped building skillctl.pyz CLI." >&2
      return 0
    fi
    if [ "$OS" = "windows" ]; then
      "$PY_BIN" -B "$SCRIPT_DIR/tools/build_skillctl_zipapp.py" \
        --pkg-dir "$SCRIPT_DIR/tools/skillctl_pkg" \
        --output "$TMP_DIR/built-skillctl.pyz" \
        --cmd-output "$TMP_DIR/built-skillctl.cmd"
      SKILLCTL_PYZ_SRC="$TMP_DIR/built-skillctl.pyz"
      SKILLCTL_CMD_SRC="$TMP_DIR/built-skillctl.cmd"
    else
      "$PY_BIN" -B "$SCRIPT_DIR/tools/build_skillctl_zipapp.py" \
        --pkg-dir "$SCRIPT_DIR/tools/skillctl_pkg" \
        --output "$TMP_DIR/built-skillctl.pyz"
      SKILLCTL_PYZ_SRC="$TMP_DIR/built-skillctl.pyz"
    fi
  elif [ -f "$SCRIPT_DIR/tools/skillctl.py" ]; then
    SKILLCTL_PY_SRC="$SCRIPT_DIR/tools/skillctl.py"
  fi

  mkdir -p "$INSTALL_DIR"
  if [ -n "$SKILLCTL_PYZ_SRC" ]; then
    if [ "$OS" = "windows" ]; then
      cp "$SKILLCTL_PYZ_SRC" "$TMP_DIR/skillctl.pyz"
      chmod 0755 "$TMP_DIR/skillctl.pyz"
      mv -f "$TMP_DIR/skillctl.pyz" "$INSTALL_DIR/skillctl.pyz"
      if [ -n "$SKILLCTL_CMD_SRC" ]; then
        cp "$SKILLCTL_CMD_SRC" "$TMP_DIR/skillctl.cmd"
      else
        write_windows_cmd_wrapper "$TMP_DIR/skillctl.cmd"
      fi
      chmod 0755 "$TMP_DIR/skillctl.cmd"
      mv -f "$TMP_DIR/skillctl.cmd" "$INSTALL_DIR/skillctl.cmd"
      cp "$INSTALL_DIR/skillctl.pyz" "$TMP_DIR/skillctl"
      chmod 0755 "$TMP_DIR/skillctl"
      mv -f "$TMP_DIR/skillctl" "$INSTALL_DIR/skillctl"
      echo "Installed skillctl CLI -> $INSTALL_DIR/skillctl.cmd ($INSTALL_DIR/skillctl.pyz)"
    else
      cp "$SKILLCTL_PYZ_SRC" "$TMP_DIR/skillctl"
      chmod 0755 "$TMP_DIR/skillctl"
      mv -f "$TMP_DIR/skillctl" "$INSTALL_DIR/skillctl"
      echo "Installed skillctl CLI -> $INSTALL_DIR/skillctl"
    fi
    return 0
  fi

  if [ -z "$SKILLCTL_PY_SRC" ]; then
    echo "note: tools/skillctl.py not found locally; skipped installing skillctl CLI." >&2
    return 0
  fi

  cp "$SKILLCTL_PY_SRC" "$TMP_DIR/skillctl"
  chmod 0755 "$TMP_DIR/skillctl"
  mv -f "$TMP_DIR/skillctl" "$INSTALL_DIR/skillctl"
  echo "Installed skillctl CLI -> $INSTALL_DIR/skillctl"
}

INSTALLED=0
INSTALL_MODE=""
if [ "$FROM_SOURCE" -eq 0 ]; then
  if install_from_prebuilt; then
    INSTALLED=1
    INSTALL_MODE="prebuilt"
  elif [ "$VERSION" != "latest" ]; then
    echo "error: could not download requested release '${VERSION}' for ${OS}/${ARCH} from ${REPO}; refusing to fall back to a different local checkout." >&2
    echo "hint: verify the release tag at https://github.com/${REPO}/releases or pass --from-source to build your local checkout." >&2
    exit 1
  else
    echo "note: prebuilt release unavailable for ${OS}/${ARCH} (${VERSION}); trying local Go build fallback..." >&2
  fi
fi

if [ "$INSTALLED" -eq 0 ]; then
  if install_from_go_source; then
    INSTALLED=1
    INSTALL_MODE="source"
  else
    echo "error: could not download prebuilt binary for ${OS}/${ARCH} from ${REPO} and local Go build fallback is unavailable." >&2
    echo "hint: publish/check GitHub Releases on https://github.com/${REPO}/releases or install Go 1.25+ and run from a cloned checkout." >&2
    exit 1
  fi
fi

install_skillctl

INSTALLED_VER="$("$INSTALL_DIR/$BIN_NAME" --version 2>/dev/null || echo unknown)"
echo "Verified binary: $INSTALL_DIR/$BIN_NAME (version $INSTALLED_VER)"

case ":${PATH:-}:" in
  *":$INSTALL_DIR:"*) ;;
  *)
    echo "note: '$INSTALL_DIR' is not in your PATH. Add: export PATH=\"$INSTALL_DIR:\$PATH\""
    ;;
esac

echo ""
echo "Quick connect (preview detected agents safely, then re-run with --apply):"
echo "  skillctl connect --client auto --dry-run"
