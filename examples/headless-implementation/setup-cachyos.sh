#!/usr/bin/env bash
set -euo pipefail

SCRIPT_DIR="$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")" && pwd)"
USE_BUNDLED=false
for arg in "$@"; do
  case "$arg" in
    --bundled) USE_BUNDLED=true ;;
    *)
      echo "Unknown option: $arg" >&2
      echo "Usage: $0 [--bundled]" >&2
      exit 1
      ;;
  esac
done

echo "[vest-headless] Setting up in $SCRIPT_DIR"

if command -v pacman >/dev/null 2>&1; then
  PKGS=(
    python
    nss
    nspr
    at-spi2-core
    libdrm
    mesa
    libxkbcommon
    libxcomposite
    libxdamage
    libxfixes
    libxrandr
    pango
    cairo
    alsa-lib
  )
  if ! command -v uv >/dev/null 2>&1; then
    PKGS+=(uv)
  fi
  if [[ "$USE_BUNDLED" == "false" ]] && ! command -v chromium >/dev/null 2>&1; then
    PKGS+=(chromium)
  fi
  echo "[vest-headless] Installing Arch/CachyOS packages via pacman: ${PKGS[*]}"
  sudo pacman -S --needed --noconfirm "${PKGS[@]}"
fi

if ! command -v uv >/dev/null 2>&1; then
  echo "[vest-headless] Installing uv..."
  curl -LsSf https://astral.sh/uv/install.sh | sh
  export PATH="$HOME/.local/bin:$PATH"
fi

cd "$SCRIPT_DIR"
echo "[vest-headless] Syncing Python environment with uv..."
uv sync

if [[ "$USE_BUNDLED" == "true" ]] || ! command -v chromium >/dev/null 2>&1; then
  echo "[vest-headless] Installing Playwright bundled Chromium..."
  uv run playwright install chromium
else
  echo "[vest-headless] Using system Chromium at: $(command -v chromium)"
fi

echo "[vest-headless] Running verification tests..."
uv run python tests/test_state.py

cat <<'EOF'

[vest-headless] Setup complete.
Next steps:
  1. Authenticate once:
     - With a display:  ./run.sh login
     - Headless server: export session.json on desktop (`./run.sh export-session --output session.json`),
       copy to this server, then run `./run.sh import-session --input session.json` and delete session.json.
  2. Start multi-tab collection:
     ./run.sh run --symbols BTC-PERP NVDA-USD-PERP
  3. Or run standalone MCP server:
     ./run.sh serve-mcp --symbols BTC-PERP NVDA-USD-PERP
EOF
