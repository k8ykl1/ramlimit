#!/usr/bin/env bash
# Launch the ramlimit GUI as root.
#
# Prefers an already-available BUI (e.g. from `nix develop`); only falls back
# to creating a local .venv when BUI cannot be imported from system Python.
set -euo pipefail

ROOT="$(cd "$(dirname "$0")" && pwd)"

# `nix run` exports RAMLIMIT_PYTHON pointing at an interpreter that is known
# to have BUI, so trust it rather than probing the ambient environment.
if [[ -n "${RAMLIMIT_PYTHON:-}" && -x "$RAMLIMIT_PYTHON" ]]; then
    PY="$RAMLIMIT_PYTHON"
else
    PY=""
    for candidate in "$(command -v python3 || true)"; do
        if [[ -n "$candidate" && -x "$candidate" ]] && "$candidate" -c 'import blenderui' 2>/dev/null; then
            PY="$candidate"
            break
        fi
    done
fi

if [[ -z "$PY" ]]; then
    # Never create a venv inside the read-only Nix store.
    if [[ -w "$ROOT" ]]; then
        VENV="$ROOT/.venv"
    else
        VENV="${XDG_CACHE_HOME:-$HOME/.cache}/ramlimit/venv"
    fi
    PY="$VENV/bin/python"
    if [[ ! -x "$PY" ]]; then
        echo "BUI not found; creating virtual environment at $VENV ..." >&2
        python3 -m venv "$VENV"
    fi
    if ! "$PY" -c 'import blenderui' 2>/dev/null; then
        echo "Installing blenderui into $VENV ..."
        "$PY" -m pip install blenderui
    fi
fi

# Find the X authority file so root can open a window on the user's display.
XAUTH="${XAUTHORITY:-}"
if [[ -z "$XAUTH" || ! -r "$XAUTH" ]]; then
    for candidate in \
        "$HOME/.Xauthority" \
        "${XDG_RUNTIME_DIR:-}/gdm/Xauthority" \
        ${XDG_RUNTIME_DIR:-}/.mutter-Xwaylandauth.*; do
        if [[ -n "$candidate" && -r "$candidate" ]]; then
            XAUTH="$candidate"
            break
        fi
    done
fi

UNPRIVILEGED=0
if [[ "$EUID" -ne 0 ]] && "$PY" -c \
    "import sys; sys.path.insert(0, '$ROOT'); import ramlimit_core as c; sys.exit(0 if c.can_run_unprivileged() else 1)" \
    2>/dev/null; then
    UNPRIVILEGED=1
fi

if [[ "$EUID" -eq 0 || "$UNPRIVILEGED" -eq 1 ]]; then
    exec env DISPLAY="${DISPLAY:-}" XAUTHORITY="$XAUTH" \
        LD_LIBRARY_PATH="${LD_LIBRARY_PATH:-}" \
        BUI_HOST=native "$PY" "$ROOT/ramlimit_gui.py" "$@"
fi

# Some desktops have no Xauthority file at all. Grant root temporary access
# to the display, and always revoke it when the GUI exits.
XHOST_BIN="$(command -v xhost || true)"
XHOST_MODE=""
if [[ -n "$XHOST_BIN" ]]; then
    if "$XHOST_BIN" +si:localuser:root >/dev/null 2>&1; then
        XHOST_MODE="si"
    elif "$XHOST_BIN" +local:root >/dev/null 2>&1; then
        XHOST_MODE="local"
    fi
fi
cleanup_xhost() {
    if [[ -n "$XHOST_MODE" ]]; then
        if [[ "$XHOST_MODE" == "si" ]]; then
            "$XHOST_BIN" -si:localuser:root >/dev/null 2>&1 || true
        else
            "$XHOST_BIN" -local:root >/dev/null 2>&1 || true
        fi
    fi
}
trap cleanup_xhost EXIT

# Use the system setuid sudo. A sudo binary from the Nix store is not
# setuid and refuses to run; on Arch the real one is /usr/bin/sudo.
SUDO_BIN="${RAMLIMIT_SUDO:-}"
if [[ -z "$SUDO_BIN" ]]; then
    if [[ -x /usr/bin/sudo ]]; then
        SUDO_BIN=/usr/bin/sudo
    else
        SUDO_BIN="$(command -v sudo || true)"
    fi
fi
if [[ -z "$SUDO_BIN" ]]; then
    echo "ramlimit: no usable sudo found" >&2
    exit 1
fi

# Pass session variables explicitly instead of relying on `sudo -E`,
# which some sudoers configurations disallow. sudo sets SUDO_USER itself.
# Do not `exec` here: the EXIT trap above must be able to revoke X access
# after the GUI closes.
"$SUDO_BIN" env DISPLAY="${DISPLAY:-}" XAUTHORITY="$XAUTH" \
    XDG_RUNTIME_DIR="${XDG_RUNTIME_DIR:-}" \
    DBUS_SESSION_BUS_ADDRESS="${DBUS_SESSION_BUS_ADDRESS:-}" \
    LD_LIBRARY_PATH="${LD_LIBRARY_PATH:-}" \
    BUI_HOST=native "$PY" "$ROOT/ramlimit_gui.py" "$@"
exit $?
