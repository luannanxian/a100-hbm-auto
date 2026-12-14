# a100-hbm-auto

Unified Linux kernel module and systemd policy daemon for **HBM2e frequency boost (1728 MHz) + automatic idle downclocking (756 MHz)** on fuse-converted **CMP 170HX → A100 80GB PCIe (`10de:20b5`)** GPUs, even while VRAM is fully occupied by resident LLM weights.

## Features

- **Single unified module (`a100_hbm_auto.ko`)**:
  - Automatically unlocks `HBM PLL_PLM` (`0x009a3c7c`) and `HBM REFRESH_PLM` (`0x009a0168`) via `TRAP31` (`0x0012277c == 0xffffffff`).
  - Smoothly steps all 20/20 FBPAs from stock 1512 MHz to **1728 MHz (`busy_mhz=1728`)** on load (+54 MHz/step).
  - Monitors hardware PMU activity counters (GR / Copy Engines / FB requests) every 20 ms without RM calls.
  - Defaults to safe **`stop_fb=0` (pll-only, 756 MHz, `ndiv=28`)** idle downclocking and wakes back to 1728 MHz within 20 ms upon activity.
  - Includes fault latching, bounded waits, and automatic restore to 1728 MHz on `rmmod` / sleep / unbind.
  - Skips genuine factory A100 cards (`P2P_SECURE_FUSE` `0x00821030 == 0`).
- **Model-aware policy daemon (`scripts/policy_daemon.py` + `systemd/a100-hbm.service`)**:
  - Keeps full **1728 MHz (`hbm_auto=0`)** during model weight loading.
  - Automatically enables **756 MHz idle scaling (`hbm_auto=1`)** once the serving API is ready.
  - Preserves the `100 ms` ready-window setting across `a100-hbm.service` restarts when `/run/dsv41-tp4-hbm-window` is present.
- **Short idle window & low-wake hotspot telemetry (`scripts/window.py`, `systemd/85-hbm-window.conf`, `scripts/hotspot_cache.py`)**:
  - Shortens `hbm_idle_ms` from `2000 ms` to `100 ms` while the model is ready, raising 756 MHz residency from ~50% to ~96% and restoring `2000 ms` on stop.
  - Caches NVAPI hotspot sensor-selection masks for 5 minutes (still reading live temperatures every 5 s) to reduce telemetry-induced HBM wakeups.

## Measured Results (4× Converted A100 80GB PCIe, ~79 GB/card vLLM Resident)

### Mode Comparison (Single-Point Floor)

| Mode | HBM Clock | Per-GPU Idle Power | 4× GPU Total | Notes |
|---|---:|---:|---:|---|
| Stock busy | 1728 MHz | 38.7 – 41.0 W | ~159 W | Baseline (SM P8 / 330 MHz) |
| **`stop_fb=0` (default)** | **756 MHz** | **26.7 – 29.0 W** | **~111 W (-48 W / -30%)** | **Stable, 0 ECC errors, instant wakeup** |
| `stop_fb=1` (not recommended) | 540 MHz | 26.0 – 28.2 W | ~108 W | Only ~3 W extra savings; can trigger `FB_STOP_OUTPUT=0x3ffffc04` hang |

### Sustained Idle Power with `100 ms` Window + Hotspot Sensor Cache (2026-12-14)

Measured with 150 W PL, TP4, DSpark, 256K context, and `CUDA_DISABLE_PERF_BOOST=1`:

| Stage | Sample Window | 4× GPU Avg Power | 756 MHz Residency |
|---|---:|---:|---:|
| Default (`hbm_idle_ms=2000`) | 120 s | 135.80 W | 49.90% |
| `hbm_idle_ms=100` only | 300 s | 113.38 W | 95.15% |
| `hbm_idle_ms=100` + hotspot sensor cache | 180 s | 112.56 W | 95.94% |
| Both active (diagnostics off) | 120 s | **112.72 W (-23.08 W / -17.0%)** | — |

Wakeup verification: single-request TTFT **161 ms**, 8-concurrency median TTFT **346 ms**, 29/29 short requests correct with 0 GPU errors.

> **Warning:** Do **not** use `stop_fb=1` (540 MHz) in production. It saves less than 1 W per card over 756 MHz while risking a hardware `FB_STOP` clear timeout (`0x3ffffc04`) that requires a full reboot.

## Build & Install

```bash
make
sudo install -D -m 0644 a100_hbm_auto.ko "/lib/modules/$(uname -r)/updates/cmpunlocker/a100_hbm_auto.ko"
sudo depmod -a

sudo install -D -m 0755 scripts/load_1728.sh /opt/a100-hbm-auto/load_1728.sh
sudo install -D -m 0755 scripts/policy_daemon.py /opt/a100-hbm-auto/policy_daemon.py
sudo install -D -m 0644 systemd/a100-hbm.service /etc/systemd/system/a100-hbm.service
sudo systemctl daemon-reload
sudo systemctl enable --now a100-hbm.service
```

*(Adjust `VLLM_MODELS_URL` and `SERVICE_NAME` in `scripts/policy_daemon.py` if your inference service uses a different unit name or port.)*

## Runtime Controls

```bash
# Disable auto-idle immediately (locks back to 1728 MHz)
echo 0 | sudo tee /sys/module/a100_hbm_auto/parameters/hbm_auto

# Enable 756 MHz auto-idle
echo 1 | sudo tee /sys/module/a100_hbm_auto/parameters/hbm_auto

# Adjust quiet threshold in milliseconds (100..3600000)
echo 2000 | sudo tee /sys/module/a100_hbm_auto/parameters/hbm_idle_ms

# Stop service and unload module (restores 1728 MHz)
sudo systemctl stop a100-hbm.service
```

## License

GPL-2.0-only
