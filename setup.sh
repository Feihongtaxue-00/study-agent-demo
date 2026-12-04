#!/usr/bin/env bash
set -euo pipefail
cd "$(dirname "$0")"

if command -v python3 >/dev/null 2>&1; then
  PY=python3
elif command -v python >/dev/null 2>&1; then
  PY=python
else
  echo "Python 3.10+ not found. Install it first." >&2
  exit 1
fi

"$PY" - <<'EOF'
import sys
if sys.version_info < (3, 10):
    raise SystemExit("Python 3.10+ is required.")
EOF

if [ ! -d .venv ]; then
  echo "Creating .venv ..."
  "$PY" -m venv .venv
fi

VPY=".venv/bin/python"
echo "Installing dependencies ..."
"$VPY" -m pip install --upgrade pip >/dev/null
"$VPY" -m pip install -r requirements.txt

if [ ! -f data/mistakes.db ]; then
  echo "Seeding fictional demo data ..."
  "$VPY" scripts/demo_seed.py
else
  echo "data/mistakes.db already exists; keeping it."
  echo "To reset: .venv/bin/python scripts/demo_seed.py --force"
fi

echo
echo "Quick check:"
"$VPY" -m mistake_bank.cli stats

echo
echo "Next:"
echo "  1. .venv/bin/python scripts/demo_tour.py"
echo "  2. .venv/bin/python scripts/mcp_config.py"
echo "  3. Open this folder in your AI client and say: 开始上课"
