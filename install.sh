#!/bin/sh
# Maxcode one-line installer for macOS and Linux.
#
# Usage:
#   curl -fsSL https://raw.githubusercontent.com/addressanup/maxcode/main/install.sh | sh
#
# Options (pass via `sh -s -- <options>`):
#   --version X.Y.Z     Install a tagged GitHub release tarball (e.g. 0.1.0)
#   --ref BRANCH        Install a Git branch/ref archive (default: main)
#   --from PATH         Install from a local checkout directory or .tar.gz file
#   --wheelhouse DIR    Install dependencies offline from a local wheel folder
#   --no-doctor         Skip running `maxcode doctor` after install
#   --uninstall         Remove installed app and symlinks (preserves user state)
#   --help              Show this help message
set -eu

REPO="addressanup/maxcode"
INSTALL_DIR="${MAXCODE_HOME:-$HOME/.local/share/maxcode}"
BIN_DIR="${MAXCODE_BIN_DIR:-$HOME/.local/bin}"
REF="main"
VERSION=""
FROM_PATH=""
WHEELHOUSE=""
USE_SYSTEM_SITE=0
RUN_DOCTOR=1
UNINSTALL=0

say() {
    printf '%s\n' "$*"
}

fail() {
    printf 'maxcode installer error: %s\n' "$*" >&2
    exit 1
}

usage() {
    cat <<'EOF'
Maxcode one-line installer for macOS and Linux.

Usage:
  curl -fsSL https://raw.githubusercontent.com/addressanup/maxcode/main/install.sh | sh

Options (pass via `sh -s -- <options>`):
  --version X.Y.Z           Install a tagged GitHub release tarball (e.g. 0.1.0)
  --ref BRANCH              Install a Git branch/ref archive (default: main)
  --from PATH               Install from a local checkout directory or .tar.gz file
  --wheelhouse DIR          Install dependencies offline from a local wheel folder
  --use-system-site-packages Reuse host Python packages (for offline/distro installs)
  --no-doctor               Skip running `maxcode doctor` after install
  --uninstall               Remove installed app and symlinks (preserves user state)
  --help                    Show this help message
EOF
}

while [ "$#" -gt 0 ]; do
    case "$1" in
        --version)
            [ "$#" -ge 2 ] || fail "--version requires a value"
            VERSION="$2"
            shift 2
            ;;
        --ref)
            [ "$#" -ge 2 ] || fail "--ref requires a value"
            REF="$2"
            shift 2
            ;;
        --from)
            [ "$#" -ge 2 ] || fail "--from requires a value"
            FROM_PATH="$2"
            shift 2
            ;;
        --wheelhouse)
            [ "$#" -ge 2 ] || fail "--wheelhouse requires a value"
            WHEELHOUSE="$2"
            shift 2
            ;;
        --use-system-site-packages)
            USE_SYSTEM_SITE=1
            shift
            ;;
        --no-doctor)
            RUN_DOCTOR=0
            shift
            ;;
        --uninstall)
            UNINSTALL=1
            shift
            ;;
        -h|--help)
            usage
            exit 0
            ;;
        *)
            fail "unknown option: $1 (try --help)"
            ;;
    esac
done

if [ "$UNINSTALL" -eq 1 ]; then
    rm -f "$BIN_DIR/maxcode" "$BIN_DIR/harness"
    rm -rf "$INSTALL_DIR"
    say "Removed Maxcode from $INSTALL_DIR and $BIN_DIR."
    say "Your Git repositories, saved tasks, and credentials were NOT touched."
    say "To also delete Maxcode's saved state later, use 'harness state remove' before uninstalling."
    exit 0
fi

OS="$(uname -s)"
case "$OS" in
    Darwin|Linux) ;;
    *) fail "unsupported operating system: $OS (macOS and Linux are supported)" ;;
esac

if ! command -v git >/dev/null 2>&1; then
    fail "git is required. Install git and re-run this installer."
fi

find_python() {
    if [ -n "${MAXCODE_PYTHON:-}" ]; then
        if "$MAXCODE_PYTHON" -c 'import sys; raise SystemExit(0 if sys.version_info >= (3, 9) else 1)' >/dev/null 2>&1; then
            printf '%s\n' "$MAXCODE_PYTHON"
            return 0
        fi
        return 1
    fi
    for candidate in python3.13 python3.12 python3.11 python3.10 python3.9 python3; do
        if command -v "$candidate" >/dev/null 2>&1; then
            if "$candidate" -c 'import sys; raise SystemExit(0 if sys.version_info >= (3, 9) else 1)' >/dev/null 2>&1; then
                command -v "$candidate"
                return 0
            fi
        fi
    done
    return 1
}

PYTHON_BIN="$(find_python || true)"
if [ -z "$PYTHON_BIN" ]; then
    fail "Python 3.9+ is required (Python 3.12 recommended). Install Python and re-run."
fi

download_file() {
    url="$1"
    dest="$2"
    if command -v curl >/dev/null 2>&1; then
        curl -fsSL "$url" -o "$dest"
    elif command -v wget >/dev/null 2>&1; then
        wget -qO "$dest" "$url"
    else
        fail "curl or wget is required to download Maxcode."
    fi
}

TMP_DIR="$(mktemp -d "${TMPDIR:-/tmp}/maxcode-install.XXXXXX")"
cleanup() {
    rm -rf "$TMP_DIR"
}
trap cleanup EXIT INT TERM

SRC_DIR=""
if [ -n "$FROM_PATH" ]; then
    if [ -d "$FROM_PATH" ]; then
        SRC_DIR="$FROM_PATH"
    elif [ -f "$FROM_PATH" ]; then
        mkdir -p "$TMP_DIR/extract"
        tar -xzf "$FROM_PATH" -C "$TMP_DIR/extract"
        SRC_DIR="$(find "$TMP_DIR/extract" -maxdepth 2 -name pyproject.toml -exec dirname {} \; | head -n 1)"
    else
        fail "--from path does not exist: $FROM_PATH"
    fi
else
    ARCHIVE="$TMP_DIR/maxcode.tar.gz"
    if [ -n "$VERSION" ]; then
        CLEAN_VER="${VERSION#v}"
        URL="https://github.com/${REPO}/releases/download/v${CLEAN_VER}/maxcode-${CLEAN_VER}.tar.gz"
        say "Downloading Maxcode v${CLEAN_VER}..."
    else
        URL="https://github.com/${REPO}/archive/refs/heads/${REF}.tar.gz"
        say "Downloading Maxcode (${REF})..."
    fi
    download_file "$URL" "$ARCHIVE"
    mkdir -p "$TMP_DIR/extract"
    tar -xzf "$ARCHIVE" -C "$TMP_DIR/extract"
    SRC_DIR="$(find "$TMP_DIR/extract" -maxdepth 2 -name pyproject.toml -exec dirname {} \; | head -n 1)"
fi

if [ -z "$SRC_DIR" ] || [ ! -f "$SRC_DIR/pyproject.toml" ]; then
    fail "could not find pyproject.toml in the downloaded package"
fi

say "Installing Maxcode using $PYTHON_BIN..."
mkdir -p "$INSTALL_DIR" "$BIN_DIR"
TARGET_VENV="$INSTALL_DIR/venv"
BACKUP_VENV="$INSTALL_DIR/venv.backup"
rm -rf "$BACKUP_VENV"
if [ -d "$TARGET_VENV" ]; then
    mv "$TARGET_VENV" "$BACKUP_VENV"
fi

restore_on_error() {
    rm -rf "$TARGET_VENV"
    if [ -d "$BACKUP_VENV" ]; then
        mv "$BACKUP_VENV" "$TARGET_VENV"
    fi
    cleanup
}
trap restore_on_error EXIT INT TERM

VENV_ARGS=""
if [ "$USE_SYSTEM_SITE" -eq 1 ]; then
    VENV_ARGS="--system-site-packages"
fi

# shellcheck disable=SC2086
if ! "$PYTHON_BIN" -m venv $VENV_ARGS "$TARGET_VENV" >/dev/null 2>&1; then
    fail "could not create a Python virtual environment (on Ubuntu, install python3-venv)"
fi

PIP_BIN="$TARGET_VENV/bin/pip"
CONSTRAINTS_ARGS=""
if [ -f "$SRC_DIR/constraints.txt" ]; then
    CONSTRAINTS_ARGS="-c $SRC_DIR/constraints.txt"
fi

if [ -n "$WHEELHOUSE" ]; then
    # shellcheck disable=SC2086
    "$PIP_BIN" install --quiet --no-build-isolation --no-index --find-links "$WHEELHOUSE" $CONSTRAINTS_ARGS "$SRC_DIR"
elif [ -d "$SRC_DIR/vendor/wheels" ]; then
    # shellcheck disable=SC2086
    "$PIP_BIN" install --quiet --no-build-isolation --no-index --find-links "$SRC_DIR/vendor/wheels" $CONSTRAINTS_ARGS "$SRC_DIR"
elif [ "$USE_SYSTEM_SITE" -eq 1 ]; then
    "$PIP_BIN" install --quiet --no-build-isolation --no-deps "$SRC_DIR"
else
    "$PIP_BIN" install --quiet --upgrade pip
    # shellcheck disable=SC2086
    "$PIP_BIN" install --quiet $CONSTRAINTS_ARGS "$SRC_DIR"
fi

# Install succeeded: switch trap back to temp-only cleanup and remove backup.
trap cleanup EXIT INT TERM
rm -rf "$BACKUP_VENV"

ln -sf "$TARGET_VENV/bin/maxcode" "$BIN_DIR/maxcode"
ln -sf "$TARGET_VENV/bin/harness" "$BIN_DIR/harness"

say ""
say "Installed Maxcode to $BIN_DIR/maxcode"

case ":${PATH:-}:" in
    *":$BIN_DIR:"*) ;;
    *)
        say ""
        say "Add $BIN_DIR to your PATH (for example in ~/.zshrc or ~/.bashrc):"
        say "  export PATH=\"$BIN_DIR:\$PATH\""
        ;;
esac

if [ "$RUN_DOCTOR" -eq 1 ]; then
    say ""
    "$BIN_DIR/maxcode" doctor || true
fi

say ""
say "Get started in any Git repo:"
say "  cd /path/to/your-repo"
say "  maxcode"
say '  maxcode "fix the login bug"'
