"""Persist lab runtime values and update Ironic's supported callback deadline."""
import argparse
import os
import tempfile
from pathlib import Path
import re


def callback_config(text, timeout):
    """Update only the active conductor option, preserving unrelated config."""
    section = re.search(r'^\[conductor\]\s*\n', text, re.M)
    if section is None:
        return text.rstrip() + f'\n\n[conductor]\ndeploy_callback_timeout = {timeout}\n'
    following = re.search(r'^\[', text[section.end():], re.M)
    end = section.end() + following.start() if following else len(text)
    body = text[section.end():end]
    option = re.compile(r'^[ \t]*deploy_callback_timeout[ \t]*=[^\n]*', re.M)
    if option.search(body):
        body = option.sub(f'deploy_callback_timeout = {timeout}', body)
    else:
        body = f'deploy_callback_timeout = {timeout}\n' + body
    return text[:section.end()] + body + text[end:]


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
    original_stat = config.stat()
    descriptor, temporary = tempfile.mkstemp(prefix='.' + config.name + '-', dir=config.parent)
    try:
        with os.fdopen(descriptor, 'w') as output:
            os.fchown(output.fileno(), original_stat.st_uid, original_stat.st_gid)
            os.fchmod(output.fileno(), original_stat.st_mode & 0o7777)
            output.write(updated)
            output.flush()
            os.fsync(output.fileno())
        os.replace(temporary, config)
    finally:
        if os.path.exists(temporary):
            os.unlink(temporary)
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
