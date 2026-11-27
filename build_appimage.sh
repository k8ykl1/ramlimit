#!/usr/bin/env bash
# Build a self-contained Linux AppImage of the ramlimit GUI with Nix.
set -euo pipefail

ROOT="$(cd "$(dirname "$0")" && pwd)"
OUT="${1:-$ROOT/ramlimit-gui.AppImage}"

cd "$ROOT"
nix bundle .#gui \
    --bundler github:NixOS/bundlers#toAppImage \
    --out-link "$OUT"

echo "Built: $OUT"
echo "Run it with: ./$(basename "$OUT")"
