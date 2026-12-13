#!/usr/bin/env bash
set -euo pipefail
modprobe nvidia 2>/dev/null || true
nvidia-smi -pm 1 >/dev/null 2>&1 || true
if lsmod | grep -q "^a100_hbm_auto "; then
    exit 0
fi
if ! modprobe a100_hbm_auto busy_mhz=1728 stop_fb=0 hbm_auto=0 hbm_idle_ms=2000; then
    sleep 2
    nvidia-smi -pm 1 >/dev/null 2>&1 || true
    modprobe a100_hbm_auto busy_mhz=1728 stop_fb=0 hbm_auto=0 hbm_idle_ms=2000
fi
