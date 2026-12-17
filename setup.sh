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

# systemd unit at the end
UNIT=litellm-free-benchmark.service
sed "s|/srv/benchmark/litellm-free-benchmark|$(pwd)|g" systemd/$UNIT > /tmp/$UNIT
if [ -w /etc/systemd/system ]; then
  cp /tmp/$UNIT /etc/systemd/system/$UNIT
  systemctl daemon-reload
  echo "systemd unit installed: $UNIT (enable with: systemctl enable --now $UNIT)"
else
  echo "systemd unit prepared at /tmp/$UNIT - install with:"
  echo "  sudo cp /tmp/$UNIT /etc/systemd/system/ && sudo systemctl daemon-reload"
  echo "  sudo systemctl enable --now $UNIT"
fi
