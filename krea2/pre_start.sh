#!/usr/bin/env bash
set -Eeuo pipefail
mkdir -p /workspace/logs
export PYTHONUNBUFFERED=1
export DISABLE_AUTOLAUNCH=1
bash /pre_start-comfyui.sh
unset DISABLE_AUTOLAUNCH
# Revalidate on every boot. An old ready marker must not hide missing files.
python3 /opt/nwtia/bootstrap.py 2>&1 | tee -a /workspace/logs/nwtia-install.log
