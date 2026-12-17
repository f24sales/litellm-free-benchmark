#!/usr/bin/env bash
set -euo pipefail
umask 077
export LC_ALL=C
ROOT="$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")" && pwd)"
cd "$ROOT"

# venv + deps
python3 -m venv venv
venv/bin/pip install -q -r requirements.txt

# config.sh generates .env / config.conf from the examples
if [ -x ./config.sh ]; then
  bash ./config.sh
else
  echo "config.sh missing - hardlink it from SCRIPTS/safrano9999/config/config.sh" >&2
  exit 1
fi
[ ! -f .env ] || chmod 0600 .env

mkdir -p data/projects

# systemd unit at the end, symlink it into place:
#   sudo ln -s "$ROOT/systemd/litellm-free-benchmark.service" /etc/systemd/system/
#   sudo systemctl daemon-reload && sudo systemctl enable --now litellm-free-benchmark
sed "s|/srv/benchmark/litellm-free-benchmark|$ROOT|g" \
  systemd/litellm-free-benchmark.service > systemd/.litellm-free-benchmark.service.tmp
mv systemd/.litellm-free-benchmark.service.tmp systemd/litellm-free-benchmark.service
echo "setup done. systemd unit: $ROOT/systemd/litellm-free-benchmark.service"
echo "link it: sudo ln -s $ROOT/systemd/litellm-free-benchmark.service /etc/systemd/system/"
