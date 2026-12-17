#!/usr/bin/env bash
# litellm-free-benchmark setup: venv, deps, config, systemd unit.
# config.sh (SCRIPTS) generates .env / config.conf from the examples.
set -euo pipefail
cd "$(dirname "$0")"

python3 -m venv venv
venv/bin/pip install -q -r requirements.txt

if [ -x ./config.sh ]; then
  ./config.sh
else
  echo "config.sh not found here - copy it from SCRIPTS/safrano9999/config/"
  echo "then run ./config.sh to generate .env and config.conf"
fi

mkdir -p data/projects
echo "setup done. start: venv/bin/uvicorn app.main:app --host 127.0.0.1 --port 8790"
echo "systemd unit: systemd/litellm-free-benchmark.service"
