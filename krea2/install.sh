#!/usr/bin/env bash
set -Eeuo pipefail
# Install/repair files without opening a second ComfyUI server.
exec python3 /opt/nwtia/bootstrap.py --install-only
