#!/usr/bin/env bash
# One-command installer for spot (WSL Ubuntu and macOS).
#
# Creates .venv next to this script (bootstrapping pip with get-pip.py when
# python3-venv/ensurepip is unavailable), installs spot in editable mode and
# adds a ~/.local/bin/spot launcher.
set -euo pipefail

ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
cd "$ROOT"

PYTHON="${PYTHON:-python3}"
if ! command -v "$PYTHON" >/dev/null 2>&1; then
    echo "error: python3 was not found." >&2
    exit 1
fi

if ! "$PYTHON" -c 'import sys; raise SystemExit(0 if sys.version_info >= (3, 10) else 1)'; then
    echo "error: Python 3.10 or newer is required (found $("$PYTHON" --version 2>&1))." >&2
    exit 1
fi

if [ ! -x "$ROOT/.venv/bin/python" ]; then
    echo "==> Creating virtual environment in .venv"
    if ! "$PYTHON" -m venv "$ROOT/.venv" >/dev/null 2>&1; then
        rm -rf "$ROOT/.venv"
        "$PYTHON" -m venv --without-pip "$ROOT/.venv"
    fi
fi

VENV_PY="$ROOT/.venv/bin/python"

if ! "$VENV_PY" -m pip --version >/dev/null 2>&1; then
    echo "==> pip is missing from the virtual environment; bootstrapping get-pip.py"
    GET_PIP="$ROOT/.venv/get-pip.py"
    if command -v curl >/dev/null 2>&1; then
        curl -fsSL https://bootstrap.pypa.io/get-pip.py -o "$GET_PIP"
    else
        "$VENV_PY" - <<'PY' "$GET_PIP"
import sys, urllib.request
urllib.request.urlretrieve("https://bootstrap.pypa.io/get-pip.py", sys.argv[1])
PY
    fi
    "$VENV_PY" "$GET_PIP"
    rm -f "$GET_PIP"
fi

echo "==> Installing spot and its dependencies"
"$VENV_PY" -m pip install --quiet --upgrade pip
"$VENV_PY" -m pip install --quiet -e "$ROOT"

echo "==> Verifying installation"
"$VENV_PY" -c 'import textual, spot; print(f"spot ready (textual {textual.__version__})")'

# Convenience launcher on PATH (~/.local/bin is on Ubuntu's default PATH when it exists).
mkdir -p "$HOME/.local/bin"
cat > "$HOME/.local/bin/spot" <<EOF
#!/usr/bin/env bash
exec "$ROOT/.venv/bin/spot" "\$@"
EOF
chmod +x "$HOME/.local/bin/spot"

echo ""
echo "Installed. Start it with:"
echo "  spot"
if ! printf ':%s:' "$PATH" | grep -q ":$HOME/.local/bin:"; then
    echo "  (or $ROOT/.venv/bin/spot if ~/.local/bin is not on your PATH)"
fi
echo ""
echo "On first launch, log in to Spotify in the Brave window that opens."
if [ -n "${WSL_DISTRO_NAME:-}${WSL_INTEROP:-}" ] || grep -qi microsoft /proc/version 2>/dev/null; then
    echo "If Windows Python is not at the default location, set SPOT_WIN_PYTHON."
else
    echo "If Brave is not at the default location, set SPOT_BRAVE_EXE to the Brave executable."
fi
