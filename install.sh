#!/usr/bin/env bash
set -euo pipefail

# Siyaq one-command installer
# Usage:
#   ./install.sh                   # install package + auto-detected agents
#   ./install.sh --only codex,agy  # install specific agents
#   ./install.sh --dry-run         # preview changes
#   ./install.sh --uninstall       # remove agent integrations

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"

if ! command -v python3 >/dev/null 2>&1; then
  echo "siyaq install: python3 (>= 3.10) is required." >&2
  exit 1
fi

INSTALLED=0
if [ -f "${SCRIPT_DIR}/pyproject.toml" ]; then
  if command -v uv >/dev/null 2>&1; then
    uv pip install --system -e "${SCRIPT_DIR}" >/dev/null 2>&1 && INSTALLED=1 || true
  fi
  if [ "$INSTALLED" -eq 0 ]; then
    (python3 -m pip install --user --break-system-packages -e "${SCRIPT_DIR}" >/dev/null 2>&1 \
      || python3 -m pip install --user -e "${SCRIPT_DIR}" >/dev/null 2>&1) && INSTALLED=1 || true
  fi
  # Offline / no-setuptools fallback: install lightweight launcher in ~/.local/bin/siyaq
  if [ "$INSTALLED" -eq 0 ]; then
    mkdir -p "${HOME}/.local/bin"
    cat > "${HOME}/.local/bin/siyaq" <<EOF
#!/usr/bin/env bash
export PYTHONPATH="${SCRIPT_DIR}\${PYTHONPATH:+:\$PYTHONPATH}"
exec python3 -m siyaq "\$@"
EOF
    chmod +x "${HOME}/.local/bin/siyaq"
  fi
fi

export PYTHONPATH="${SCRIPT_DIR}${PYTHONPATH:+:$PYTHONPATH}"
exec python3 -m siyaq install "$@"
