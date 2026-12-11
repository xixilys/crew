#!/usr/bin/env bash
set -euo pipefail

REPO_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
BIN_DIR="${CREW_INSTALL_DIR:-$HOME/.local/bin}"

if ! command -v python3 >/dev/null 2>&1; then
  echo "crew install: python3 (>=3.10) is required" >&2
  exit 1
fi

python3 -c 'import sys; assert sys.version_info >= (3, 10), f"Python >=3.10 required, found {sys.version}"'
chmod +x "$REPO_DIR/bin/crew"
mkdir -p "$BIN_DIR"
ln -sf "$REPO_DIR/bin/crew" "$BIN_DIR/crew"

echo "Installed crew -> $BIN_DIR/crew"
if ! echo ":$PATH:" | grep -q ":$BIN_DIR:"; then
  echo "Add $BIN_DIR to your PATH:  export PATH=\"$BIN_DIR:\$PATH\""
fi
echo ""
echo "Try the zero-API-key interactive board demo right now:"
echo "  crew demo && crew ui"
