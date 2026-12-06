#!/usr/bin/env python3
"""Record Linux memory, OOM, swap and pressure counters during a sizing trial."""
import argparse
import json
from pathlib import Path
import time


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('output', type=Path)
    parser.add_argument('--duration', type=int, default=7200)
    parser.add_argument('--interval', type=int, default=10)
    args = parser.parse_args()
    if args.duration <= 0 or args.interval <= 0:
        parser.error('duration and interval must be positive seconds')
    deadline = time.monotonic() + args.duration
    with args.output.open('a', buffering=1) as stream:
        while time.monotonic() < deadline:
            row = {'time': time.time()}
            for key, source in (('meminfo', '/proc/meminfo'), ('vmstat', '/proc/vmstat'),
                                ('pressure', '/proc/pressure/memory')):
                row[key] = Path(source).read_text()
            stream.write(json.dumps(row) + '\n')
            time.sleep(args.interval)


if __name__ == '__main__':
    main()
