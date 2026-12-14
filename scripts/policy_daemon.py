#!/usr/bin/env python3
"""Safe HBM auto-idle policy daemon for fuse-converted A100 (0x20B5), 756 MHz pll-only."""
import signal
import subprocess
import sys
import time
import urllib.request
from pathlib import Path

AUTO_PATH = Path("/sys/module/a100_hbm_auto/parameters/hbm_auto")
IDLE_PATH = Path("/sys/module/a100_hbm_auto/parameters/hbm_idle_ms")
WINDOW_MARKER = Path("/run/dsv41-tp4-hbm-window")
IDLE_MS = 2000
READY_IDLE_MS = 100
VLLM_MODELS_URL = "http://127.0.0.1:8001/v1/models"
SERVICE_NAME = "dsv41-tp4.service"

stop_flag = False


def handle_sig(signum, frame):
    global stop_flag
    stop_flag = True


signal.signal(signal.SIGTERM, handle_sig)
signal.signal(signal.SIGINT, handle_sig)


def read_auto():
    try:
        return AUTO_PATH.read_text().strip() in ("1", "Y", "y")
    except Exception:
        return False


def set_auto(enable: bool):
    val = "1\n" if enable else "0\n"
    if read_auto() != enable:
        AUTO_PATH.write_text(val)
        print(f"[a100-hbm-auto] hbm_auto -> {int(enable)}", flush=True)


def unit_state(name):
    try:
        return subprocess.check_output(["systemctl", "is-active", name], stderr=subprocess.DEVNULL, text=True).strip()
    except subprocess.CalledProcessError as e:
        return (e.output or "inactive").strip()

def service_state():
    try:
        out = subprocess.check_output(
            ["systemctl", "is-active", SERVICE_NAME],
            stderr=subprocess.DEVNULL,
            text=True,
        ).strip()
        return out
    except subprocess.CalledProcessError as e:
        return (e.output or "inactive").strip()


def vllm_ready():
    try:
        with urllib.request.urlopen(VLLM_MODELS_URL, timeout=2) as r:
            return r.status == 200
    except Exception:
        return False


def main():
    target_idle = READY_IDLE_MS if WINDOW_MARKER.is_file() else IDLE_MS
    # Ensure module is loaded with safe 756 MHz pll-only mode, starting in BUSY (hbm_auto=0)
    if not AUTO_PATH.exists():
        subprocess.run(
            ["modprobe", "a100_hbm_auto", "stop_fb=0", "hbm_auto=0", f"hbm_idle_ms={target_idle}"],
            check=True,
        )
    IDLE_PATH.write_text(f"{target_idle}\n")
    set_auto(False)
    print(f"[a100-hbm-auto] started (stop_fb=0 / 756 MHz, idle_ms={target_idle})", flush=True)

    while not stop_flag:
        state = service_state()
        if state == "activating" or unit_state("dsv41-tp4-engram.service") == "activating":
            # Keep full 1728 MHz while model weights are loading
            set_auto(False)
        elif state == "active":
            # Enable 756 MHz auto-idle only after vLLM API is ready
            set_auto(vllm_ready())
        else:
            # Model service stopped: safe to allow 756 MHz idle
            set_auto(True)

        for _ in range(5):
            if stop_flag:
                break
            time.sleep(1)

    print("[a100-hbm-auto] stopping, restoring 1728 MHz...", flush=True)
    try:
        if AUTO_PATH.exists():
            set_auto(False)
            time.sleep(0.5)
        subprocess.run(["rmmod", "a100_hbm_auto"], check=False)
    except Exception as e:
        print(f"[a100-hbm-auto] cleanup warning: {e}", flush=True)


if __name__ == "__main__":
    main()
