"""Persist lab runtime values and update Ironic's supported callback deadline."""
import argparse
from pathlib import Path
import re


if __package__:
    from .config_files import atomic_write, set_options
else:
    from config_files import atomic_write, set_options


def callback_config(text, timeout):
    """Update only the active conductor option, preserving unrelated config."""
    return set_options(text, 'conductor', {'deploy_callback_timeout': timeout}, prepend=True)


def apply(config, timeout, pending=None):
    if not config.exists():
        return False
    original = config.read_text()
    updated = callback_config(original, timeout)
    # A numerically identical option should not trigger an unnecessary restart.
    current = re.search(r'^\[conductor\]\s*\n([\s\S]*?)(?=^\[|\Z)', original, re.M)
    if current and re.search(rf'^\s*deploy_callback_timeout\s*=\s*{timeout}\s*(?:#.*)?$', current[1], re.M):
        return False
    if pending is not None:
        pending.touch(exist_ok=True)
    atomic_write(config, updated)
    return True


if __name__ == '__main__':
    parser = argparse.ArgumentParser()
    parser.add_argument('config', type=Path)
    parser.add_argument('timeout', type=int)
    parser.add_argument('--pending', type=Path)
    args = parser.parse_args()
    if args.timeout <= 0:
        parser.error('timeout must be positive')
    print('changed' if apply(args.config, args.timeout, args.pending) else 'unchanged')
