#!/usr/bin/env bash
# Обновить копию службы из WhaleScanner: tools/sync-vendor.sh ~/WhaleScanner
set -euo pipefail
src="${1:?путь к WhaleScanner}"
cp "$src/tools/autotrade_live.py" "$src/tools/autotrade_core.py" "$(dirname "$0")/../vendor/"
echo "vendor ← $(git -C "$src" log --oneline -1)"
