"""Short-lived NVAPI hotspot reader for four GA100s; no persistent GPU handle.

Thermals ABI and mask discovery follow CoolerControl 5.1.1 nvapi.rs.
The supervisor never loads NVAPI. File values use hwmon millidegrees Celsius.
"""
from concurrent.futures import ThreadPoolExecutor, as_completed
from contextlib import contextmanager
import argparse
import ctypes as c
import csv
import fcntl
import json
import math
import os
from pathlib import Path
import re
import signal
import socket
import subprocess
import sys
import tempfile
import time

# These channel names are persistent CoolerControl file IDs (historical bus numbers).
CHANNEL_BY_UUID = {
    'GPU-bd1568e2-c1ca-46de-0fd0-3391d8489c49': '01',
    'GPU-67c816c5-3570-e29f-bc33-47efa64180a6': '41',
    'GPU-19c0ea5b-0724-2683-dfdb-c9f6e3f90b10': '81',
    'GPU-e5bdd57b-3c35-72e8-6872-cb32b92a6049': 'c4',
}
BUSES = tuple(CHANNEL_BY_UUID.values())
CACHE = Path('/run/170hx-hotspot')
METRICS = {
    'core': ('temperature.gpu', 'Temp', 1000, 1, 120),
    'memory': ('temperature.memory', 'Temp', 1000, 1, 120),
    'load': ('utilization.gpu', 'Duty', 2.55, 0, 100),
    'power': ('power.draw', 'Watts', 1000000, 0, 1000),
    'graphics': ('clocks.current.graphics', 'Freq', 1000000, 0, 5000),
    'sm': ('clocks.current.sm', 'Freq', 1000000, 0, 5000),
    'memory-clock': ('clocks.current.memory', 'Freq', 1000000, 0, 5000),
    'video': ('clocks.current.video', 'Freq', 1000000, 0, 5000),
}


class Thermals(c.Structure):
    _fields_ = [('version', c.c_uint32), ('mask', c.c_int32), ('values', c.c_int32 * 40)]

    def __init__(self, mask):
        super().__init__()
        self.version = c.sizeof(self) | (2 << 16)
        self.mask = mask


def read_hotspot(bus_hex):
    lib = c.CDLL('libnvidia-api.so.1')
    query = lib.nvapi_QueryInterface
    query.argtypes, query.restype = [c.c_uint32], c.c_void_p

    def fn(key, *args):
        ptr = query(key)
        if not ptr:
            raise RuntimeError(f'NVAPI missing function {key:#x}')
        return c.CFUNCTYPE(c.c_int, *args)(ptr)

    init, unload = fn(0x0150e828), fn(0xd22bdd7e)
    enum = fn(0xe5ac921f, c.POINTER(c.c_void_p), c.POINTER(c.c_uint32))
    bus_id = fn(0x1be0b8e5, c.c_void_p, c.POINTER(c.c_uint32))
    thermals = fn(0x65fe3aad, c.c_void_p, c.POINTER(Thermals))

    def check(code):
        if code:
            raise RuntimeError(f'NVAPI status {code}')

    check(init())
    try:
        handles, count = (c.c_void_p * 64)(), c.c_uint32()
        check(enum(handles, c.byref(count)))
        matches = []
        for handle in handles[:count.value]:
            bus = c.c_uint32()
            if bus_id(handle, c.byref(bus)) == 0 and bus.value == int(bus_hex, 16):
                matches.append(handle)
        if len(matches) != 1:
            raise ValueError(f'Expected one NVAPI handle for bus {bus_hex}, found {len(matches)}')
        handle = matches[0]
        selector = None
        if Path('/run/dsv41-tp4-hbm-window').is_file():
            selector = CACHE / f'.{int(bus_hex, 16):02x}-sensor-select'
        return sample_hotspot(handle, thermals, selector)
    finally:
        check(unload())


def sample_hotspot(handle, thermals, selector):
    """Reuse only the sensor selection for at most five minutes. Always read live data."""
    if selector is not None:
        try:
            when, raw = selector.read_text().split()
            mask = int(raw)
            # The discovery loop builds a contiguous bit mask that must include sensor 9.
            if (0 <= time.monotonic() - float(when) < 300
                    and 0x3ff <= mask <= 0x7fffffff and (mask & (mask + 1)) == 0):
                probe = Thermals(mask)
                if thermals(handle, c.byref(probe)) == 0:
                    return validate_temp(probe.values[9] // 256)
        except (OSError, ValueError, OverflowError):
            pass

    # Unknown mask, invalid reading, or disabled fast path. Run full discovery.
    first = Thermals(1)
    code = thermals(handle, c.byref(first))
    if code != 0:
        raise RuntimeError(f'NVAPI status {code}')
    mask = 0x7fffffff
    for bit in range(32):
        probe = Thermals(1 << bit)
        if thermals(handle, c.byref(probe)) != 0:
            mask = (1 << bit) - 1
            break
    probe = Thermals(mask)
    code = thermals(handle, c.byref(probe))
    if code != 0:
        raise RuntimeError(f'NVAPI status {code}')
    value = validate_temp(probe.values[9] // 256)
    if selector is not None:
        try:
            atomic(selector, f'{time.monotonic()} {mask}')
        except OSError:
            pass
    return value


def validate_temp(value):
    if type(value) not in (int, float) or not math.isfinite(value) or not 1 <= value <= 120:
        raise ValueError('Invalid GPU temperature')
    return value


def read_card(uuid):
    fields = ','.join(['uuid', 'pci.bus_id'] + [m[0] for m in METRICS.values()])
    args = ['/usr/bin/nvidia-smi', '-i', uuid, '--query-gpu=' + fields,
            '--format=csv,noheader,nounits']
    raw = subprocess.run(args, capture_output=True, text=True, check=True, timeout=2).stdout
    rows = list(csv.reader(raw.splitlines()))
    if len(rows) != 1 or len(rows[0]) != len(METRICS) + 2 or rows[0][0].strip() != uuid:
        raise ValueError('Single-card query did not return the requested UUID')
    addr = re.fullmatch(r'0+:([0-9a-f]{2}):00[.]0', rows[0][1].strip().lower())
    if not addr:
        raise ValueError('Unexpected GPU PCI address')
    metrics = {}
    for (name, (_, _, _, low, high)), raw_value in zip(METRICS.items(), rows[0][2:]):
        value = float(raw_value.strip())
        if not math.isfinite(value) or not low <= value <= high:
            raise ValueError(f'Invalid {name}')
        metrics[name] = value
    cmd = [sys.executable, str(Path(__file__).resolve()), '--hotspot-bus', addr[1]]
    hs = subprocess.run(cmd, capture_output=True, text=True, check=True, timeout=3)
    return validate_temp(json.loads(hs.stdout)), metrics


def atomic(path, text):
    # Collector and independent expiry timer may both fail-safe concurrently.
    with tempfile.NamedTemporaryFile(mode='w', dir=path.parent, prefix=path.name + '.', delete=False) as output:
        output.write(text)
        tmp = Path(output.name)
    try:
        tmp.chmod(0o644)
        tmp.replace(path)
    finally:
        tmp.unlink(missing_ok=True)


@contextmanager
def cache_lock(root):
    root.mkdir(parents=True, exist_ok=True)
    with (root / '.publish.lock').open('a') as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        yield


def empty_status():
    return {'epoch': 0, 'updated': {}, 'hotspot_c': {}, 'telemetry': {}, 'card_errors': {}}


def load_status(root):
    try:
        s = json.loads((root / 'status.json').read_text())
        if (not isinstance(s, dict) or type(s.get('epoch')) not in (int, float)
                or not all(isinstance(s.get(k), dict) for k in
                           ('updated', 'hotspot_c', 'telemetry', 'card_errors'))):
            return empty_status()
        return s
    except (ValueError, OSError):
        return empty_status()


def write_card(root, status, bus, hotspot, metrics, error):
    if error is None:
        status['card_errors'].pop(bus, None)
    else:
        status['card_errors'][bus] = error
    status['hotspot_c'][bus] = hotspot
    status['telemetry'][bus] = metrics
    atomic(root / f'{bus}-hotspot', f'{round(hotspot * 1000)}\n')
    for name, (_, kind, scale, _, _) in METRICS.items():
        value = metrics[name] if metrics is not None else (100 if kind == 'Temp' else 0)
        atomic(root / f'{bus}-{name}', f'{round(value * scale)}\n')


def save_status(root, status):
    status['error'] = '; '.join(f'{b}: {v}' for b, v in sorted(status['card_errors'].items())) or None
    atomic(root / 'status.json', json.dumps(status) + '\n')


def failsafe(root, reason):
    with cache_lock(root):
        status = empty_status()
        for bus in BUSES:
            write_card(root, status, bus, 100, None, reason)
        save_status(root, status)


def sample(root):
    # Independent bounded subprocesses keep a missing or slow GPU off the other fans' path.
    passed = True
    with ThreadPoolExecutor(max_workers=len(BUSES)) as pool:
        pending = {pool.submit(read_card, uuid): bus for uuid, bus in CHANNEL_BY_UUID.items()}
        for future in as_completed(pending):
            bus = pending[future]
            try:
                hotspot, metrics = future.result()
                error = None
            except (OSError, ValueError, subprocess.SubprocessError) as exc:
                hotspot, metrics, error = 100, None, str(exc)
                passed = False
            with cache_lock(root):
                status = load_status(root)
                prior_error = status['card_errors'].get(bus)
                stamp = time.time()
                write_card(root, status, bus, hotspot, metrics, error)
                status['updated'][bus] = stamp
                status['epoch'] = stamp
                save_status(root, status)
                if error != prior_error:
                    print(f'{bus}: {error or "live telemetry restored"}', flush=True)
    return passed


def expire(root, now=None):
    with cache_lock(root):
        now = time.time() if now is None else now
        status = load_status(root)
        expired = False
        for bus in BUSES:
            try:
                stamp = status['updated'].get(bus, 0)
                if type(stamp) not in (int, float) or not 0 <= now - stamp <= 8:
                    raise ValueError('sample expired')
                for name in ('hotspot', *METRICS):
                    if not 0 <= now - (root / f'{bus}-{name}').stat().st_mtime <= 8:
                        raise ValueError(f'{name} expired')
            except (OSError, ValueError) as exc:
                write_card(root, status, bus, 100, None, str(exc))
                expired = True
        if expired:
            save_status(root, status)
        return expired


def notify(message):
    address = os.getenv('NOTIFY_SOCKET')
    if not address:
        return
    if address.startswith('@'):
        address = '\0' + address[1:]
    with socket.socket(socket.AF_UNIX, socket.SOCK_DGRAM) as client:
        client.connect(address)
        client.sendall(message.encode())


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument('--once', action='store_true')
    ap.add_argument('--hotspot-bus')
    ap.add_argument('--failsafe', action='store_true')
    ap.add_argument('--expire', action='store_true')
    ap.add_argument('--interval', type=float, default=5)
    args = ap.parse_args()
    if args.hotspot_bus is not None:
        print(json.dumps(read_hotspot(args.hotspot_bus)))
        return
    if args.once:
        with ThreadPoolExecutor(max_workers=len(BUSES)) as pool:
            pairs = pool.map(read_card, CHANNEL_BY_UUID)
            print(json.dumps(dict(zip(BUSES, (hotspot for hotspot, _ in pairs)))))
        return
    if args.failsafe:
        failsafe(CACHE, 'collector stopped')
        return
    if args.expire:
        expire(CACHE)
        return
    if not 4 <= args.interval <= 5:
        raise ValueError('Validated interval is 4-5 seconds')
    def stop(_sig, _frame):
        raise SystemExit(0)
    signal.signal(signal.SIGTERM, stop)
    signal.signal(signal.SIGINT, stop)
    failsafe(CACHE, 'collector starting')
    try:
        cycle = time.monotonic()
        sample(CACHE)
        notify('READY=1\nWATCHDOG=1')
        while True:
            time.sleep(max(0, cycle + args.interval - time.monotonic()))
            cycle = time.monotonic()
            sample(CACHE)
            notify('WATCHDOG=1')
    finally:
        failsafe(CACHE, 'collector stopped')


if __name__ == '__main__':
    main()
