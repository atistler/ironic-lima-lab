#!/usr/bin/env python3
"""Optionally serve the locked IPA over HTTP while retaining GRUB PXE boot.

Run as root inside ironic-vm (no downloads):
  python3 /opt/ironic-lab/prepare-http-ipa.py prepare
Review the printed INI fragment, then activate explicitly:
  python3 /opt/ironic-lab/prepare-http-ipa.py enable
  systemctl restart devstack@ir-cond.service
Rollback restores the exact pre-enable ironic.conf, refusing intervening edits:
  python3 /opt/ironic-lab/prepare-http-ipa.py rollback
  systemctl restart devstack@ir-cond.service

Prepare never edits ironic.conf or restarts services. Enable/rollback also leave
service restart explicit. Published content-addressed files remain after rollback
so an in-progress boot is not disrupted. This does not change node boot_interface,
DHCP options, kernel arguments, acceptance checks, or the chosen IPA build.
"""
import argparse
import configparser
import hashlib
import json
import os
from pathlib import Path
import pwd
import re
import shutil
import stat
import tempfile
from urllib.parse import urlsplit

ARTIFACTS = ('ipa-debian-arm64-master.kernel', 'ipa-debian-arm64-master.initramfs')
TOKENS = ('{{ pxe_options.deployment_aki_path }}', '{{ pxe_options.deployment_ari_path }}')


def digest(path):
    value = hashlib.sha256()
    with path.open('rb') as stream:
        for block in iter(lambda: stream.read(1024 * 1024), b''):
            value.update(block)
    return value.hexdigest()


def locked_images(directory):
    expected = {}
    for line in (directory / 'SHA256SUMS').read_text().splitlines():
        match = re.fullmatch(r'([a-fA-F0-9]{64}) [ *](.+)', line)
        if match and match[2] in ARTIFACTS:
            if match[2] in expected:
                raise RuntimeError('duplicate IPA entry in SHA256SUMS')
            expected[match[2]] = match[1].lower()
    if set(expected) != set(ARTIFACTS):
        raise RuntimeError('SHA256SUMS must contain both exact locked IPA artifact names')
    for name, checksum in expected.items():
        if digest(directory / name) != checksum:
            raise RuntimeError(f'locked IPA checksum mismatch: {name}')
    return expected


def http_template(stock, http_url, prefix):
    url = urlsplit(http_url)
    if (url.scheme != 'http' or not url.hostname or url.username or url.password
            or url.query or url.fragment or re.search(r'[\s{}()]', http_url)):
        raise RuntimeError('expected a plain HTTP deploy.http_url suitable for GRUB')
    # GRUB network-device syntax, not a URL passed directly to linux/initrd.
    base = f'(http,{url.netloc}){url.path.rstrip("/")}/{prefix}'
    result = stock
    for token, name in zip(TOKENS, ARTIFACTS):
        if stock.count(token) != 1:
            raise RuntimeError(f'upstream GRUB template changed: expected exactly one {token}')
        result = result.replace(token, base + '/' + name)
    return result


def atomic_write(path, content, mode, uid, gid):
    descriptor, temporary = tempfile.mkstemp(prefix='.http-ipa-', dir=path.parent)
    try:
        with os.fdopen(descriptor, 'wb') as stream:
            stream.write(content)
            stream.flush()
            os.fsync(stream.fileno())
            os.fchmod(stream.fileno(), mode)
            os.fchown(stream.fileno(), uid, gid)
        os.replace(temporary, path)
    finally:
        if os.path.exists(temporary):
            os.unlink(temporary)


def prepared(config, ipa, stock, owner):
    cfg = configparser.ConfigParser(interpolation=None, strict=False)
    cfg.read_string(config.read_text())
    arch_templates = cfg.get('pxe', 'pxe_config_template_by_arch', fallback='')
    if any(entry.strip().startswith('aarch64:') for entry in arch_templates.split(',')):
        raise RuntimeError('aarch64 template override takes precedence; remove it before using this optional feature')
    expected = locked_images(ipa)
    http_root = Path(cfg.get('deploy', 'http_root'))
    if not http_root.is_absolute() or not http_root.is_dir():
        raise RuntimeError('configured deploy.http_root must be an existing absolute directory')
    # Bind generated paths to both immutable artifact checksums and template.
    text = stock.read_text()
    identity = hashlib.sha256((json.dumps(expected, sort_keys=True) + text
                              + cfg.get('deploy', 'http_url')).encode()).hexdigest()[:24]
    prefix = 'lab-ipa-' + identity
    directory = http_root / prefix
    if directory.is_symlink():
        raise RuntimeError('refusing symlink at managed publication directory')
    directory.mkdir(mode=0o755, exist_ok=True)
    os.chmod(directory, 0o755)
    os.chown(directory, owner.pw_uid, owner.pw_gid)
    rendered = http_template(text, cfg.get('deploy', 'http_url'), prefix)
    for name, checksum in expected.items():
        target = directory / name
        if target.is_symlink():
            raise RuntimeError('refusing symlink at managed artifact path')
        if not target.exists() or digest(target) != checksum:
            descriptor, temporary = tempfile.mkstemp(prefix='.ipa-', dir=directory)
            os.close(descriptor)
            try:
                shutil.copyfile(ipa / name, temporary)
                if digest(Path(temporary)) != checksum:
                    raise RuntimeError('IPA changed while publishing')
                os.chmod(temporary, 0o644)
                os.chown(temporary, owner.pw_uid, owner.pw_gid)
                os.replace(temporary, target)
            finally:
                if os.path.exists(temporary):
                    os.unlink(temporary)
        else:
            os.chmod(target, 0o644)
            os.chown(target, owner.pw_uid, owner.pw_gid)
    template = directory / 'grub-http-ipa.template'
    atomic_write(template, rendered.encode(), 0o644, owner.pw_uid, owner.pw_gid)
    return template


def override_config(original, template):
    lines = original.splitlines(keepends=True)
    if lines and not lines[-1].endswith('\n'):
        lines[-1] += '\n'
    section = None
    found = False
    output = []
    for line in lines:
        header = re.match(r'^\s*\[([^]]+)\]', line)
        if header:
            if section == 'pxe' and not found:
                output.append(f'uefi_pxe_config_template = {template}\n')
                found = True
            section = header[1]
        if section == 'pxe' and re.match(r'^\s*uefi_pxe_config_template\s*=', line):
            if not found:
                output.append(f'uefi_pxe_config_template = {template}\n')
                found = True
            continue
        output.append(line)
    if not found:
        if output and not output[-1].endswith('\n'):
            output[-1] += '\n'
        if section != 'pxe':
            output.append('\n[pxe]\n')
        output.append(f'uefi_pxe_config_template = {template}\n')
    return ''.join(output)


def enable(config, template, state):
    original = config.read_bytes()
    modified = override_config(original.decode(), template).encode()
    if state.exists():
        record = json.loads(state.read_text())
        if record['config'] == str(config) and record['modified_sha256'] == hashlib.sha256(original).hexdigest():
            return
        raise RuntimeError('existing HTTP IPA rollback state differs; rollback before enabling again')
    info = config.stat()
    record = {'config': str(config), 'original': original.decode(),
              'modified_sha256': hashlib.sha256(modified).hexdigest(),
              'mode': stat.S_IMODE(info.st_mode), 'uid': info.st_uid, 'gid': info.st_gid}
    atomic_write(state, json.dumps(record).encode(), 0o600, 0, 0)
    atomic_write(config, modified, record['mode'], record['uid'], record['gid'])


def rollback(config, state):
    if not state.exists():
        return
    record = json.loads(state.read_text())
    if record['config'] != str(config):
        raise RuntimeError('rollback state belongs to a different config file')
    current = config.read_bytes()
    if current == record['original'].encode():
        state.unlink()
        return
    if hashlib.sha256(current).hexdigest() != record['modified_sha256']:
        raise RuntimeError('ironic.conf changed since enable; refusing to overwrite intervening edits')
    atomic_write(config, record['original'].encode(), record['mode'], record['uid'], record['gid'])
    state.unlink()


def main():
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument('command', choices=('prepare', 'enable', 'rollback'))
    parser.add_argument('--config', type=Path, default=Path('/etc/ironic/ironic.conf'))
    parser.add_argument('--ipa-dir', type=Path, default=Path('/opt/stack/lab-state/ipa'))
    parser.add_argument('--stock-template', type=Path,
                        default=Path('/opt/stack/ironic/ironic/drivers/modules/pxe_grub_config.template'))
    parser.add_argument('--state', type=Path, default=Path('/opt/stack/lab-state/http-ipa-rollback.json'))
    args = parser.parse_args()
    if os.geteuid() != 0:
        parser.error('run as root inside the VM backend Lima guest')
    if args.command == 'rollback':
        rollback(args.config, args.state)
        print('Original configuration restored. Restart devstack@ir-cond.service explicitly.')
        return
    owner = pwd.getpwnam('stack')
    template = prepared(args.config, args.ipa_dir, args.stock_template, owner)
    print(f'[pxe]\nuefi_pxe_config_template = {template}')
    if args.command == 'enable':
        enable(args.config, template, args.state)
        print('Enabled. Restart devstack@ir-cond.service explicitly before testing.')
    else:
        print('Prepared only; ironic.conf and running services are unchanged.')


if __name__ == '__main__':
    main()
