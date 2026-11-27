#!/usr/bin/env bash
# Run the test suite without writing bytecode into the source tree.
set -euo pipefail
cd "$(dirname "$0")"
export PYTHONDONTWRITEBYTECODE=1
python3 -m unittest discover -s tests -v
