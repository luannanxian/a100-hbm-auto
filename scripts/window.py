"""Scope the AUTO idle delay to the lifetime of the ready DeepSeek service."""
from pathlib import Path
import sys

def configure(action, root=Path('/')):
    params = root / 'sys/module/a100_hbm_auto/parameters'
    delay = params / 'hbm_idle_ms'
    owned = root / 'run/dsv41-tp4-hbm-window'
    if action not in ('ready', 'stopped'):
        raise ValueError(action)
    if not delay.is_file():
        owned.unlink(missing_ok=True)
        return
    current = delay.read_text().strip()
    if action == 'ready':
        # Do not overwrite a user-selected value or use a different transition mode.
        required = {'stop_fb':'N', 'hbm_governor':'Y', 'busy_mhz':'1728'}
        if current != '2000' or any((params / k).read_text().strip() != v for k,v in required.items()):
            return
        owned.write_text(current + '\n')
        target = '100'
    else:
        if not owned.exists():
            return
        if current != '100' or owned.read_text().strip() != '2000':
            owned.unlink()
            return
        target = '2000'
    delay.write_text(target + '\n')
    if delay.read_text().strip() != target:
        raise RuntimeError('HBM idle delay did not take effect')
    if action == 'stopped':
        owned.unlink()
    print('DeepSeek', action, 'HBM AUTO idle delay (ms)', current, '->', target)

if __name__ == '__main__':
    configure(sys.argv[1])
