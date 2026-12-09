#!/usr/bin/env bash
set -euo pipefail
cd "$(dirname "$0")"
if [[ ! -f switchboard_shared/deployment.py ]]; then
  echo "Shared dependency missing; run git submodule update --init --recursive" >&2
  exit 1
fi
exec python3 ./deploy.py --standalone
