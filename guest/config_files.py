"""Comment-preserving INI edits and atomic text-file replacement."""
import os
import re
import tempfile


def set_options(text, section, options, *, prepend=False):
    """Edit active options; prepend inserts after the header and blank lines."""
    spacing = r'\s*' if prepend else r'[ \t]*'
    heading = re.search(r'^\[' + re.escape(section) + r'\]' + spacing + r'\n', text, re.M)
    if heading is None:
        text = text.rstrip() + f'\n\n[{section}]\n'
        heading = re.search(r'^\[' + re.escape(section) + r'\]' + spacing + r'\n', text, re.M)
    following = re.search(r'^\[', text[heading.end():], re.M)
    end = heading.end() + following.start() if following else len(text)
    body = text[heading.end():end]
    for key, value in options.items():
        pattern = re.compile(r'^[ \t]*' + re.escape(key) + r'[ \t]*=[^\n]*', re.M)
        replacement = f'{key} = {value}'
        if pattern.search(body):
            body = pattern.sub(replacement, body)
        elif prepend:
            body = replacement + '\n' + body
        else:
            body = body.rstrip() + '\n' + replacement + '\n'
    return text[:heading.end()] + body + text[end:]


def atomic_write(path, text):
    """Replace a text file atomically, retaining its ownership and permissions."""
    path.parent.mkdir(parents=True, exist_ok=True)
    previous = path.stat() if path.exists() else None
    descriptor, temporary = tempfile.mkstemp(prefix='.' + path.name, dir=path.parent)
    try:
        with os.fdopen(descriptor, 'w') as handle:
            if previous:
                os.fchown(handle.fileno(), previous.st_uid, previous.st_gid)
            os.fchmod(handle.fileno(), (previous.st_mode & 0o7777) if previous else 0o644)
            handle.write(text)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(temporary, path)
    finally:
        if os.path.exists(temporary):
            os.unlink(temporary)
