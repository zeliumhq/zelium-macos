"""Compare two verified Zelium disk images and diagnose differences in their app bundles.

Requires 7zz with HFS+ support. Never mount an image or follow links in the application.
Only identical images pass, even when their application payloads match.
"""
import argparse
import hashlib
from pathlib import Path
import subprocess
import tempfile

APP = 'Zelium/Zelium.app'


def digest(stream, size=None):
    sha = hashlib.sha256()
    while size is None or size:
        block = stream.read(1024 * 1024 if size is None else min(size, 1024 * 1024))
        if not block:
            if size:
                raise ValueError('truncated payload')
            break
        sha.update(block)
        if size is not None:
            size -= len(block)
    return sha.hexdigest()


def manifest(listing, order, stream):
    """Match the extraction order to the HFS sizes, including the bytes of symbolic links."""
    entries = {}
    for record in listing.strip().split('\n\n'):
        fields = dict(line.split(' = ', 1) for line in record.splitlines() if ' = ' in line)
        path = fields['Path']
        if path != APP and not path.startswith(APP + '/'):
            continue
        if path in entries or fields['Alternate Stream'] != '-':
            raise ValueError('duplicate path or unexpected alternate stream')
        mode = fields['Mode']
        if not mode or mode[0] not in 'dl-':
            raise ValueError('unexpected HFS file type')
        size = fields['Size']
        if mode[0] != 'd' and not size.isdecimal():
            raise ValueError('missing or invalid size')
        entries[path] = mode, int(size or '0')

    result = {}
    for path in order:
        mode, size = entries.pop(path)
        result[path] = mode, digest(stream, size)
    if entries or stream.read(1) or APP + '/Contents/MacOS/Zelium' not in result:
        raise ValueError('incomplete or unexpected application payload')
    return result


def bundle(image):
    listing = subprocess.check_output(['7zz', 'l', '-slt', '-ba', '--', image], text=True)
    # Stream to a temporary file. No archive path is ever used as a destination.
    with tempfile.TemporaryFile() as stream:
        run = subprocess.run(['7zz', 'x', '-so', '-bb1', '-bso2', '-bsp0', '--', image, APP],
                             stdout=stream, stderr=subprocess.PIPE, text=True, check=True)
        order = [line[2:].rstrip('/') for line in run.stderr.splitlines() if line.startswith('- ')]
        stream.seek(0)
        return manifest(listing, order, stream)


def compare(first, second):
    hashes = []
    for path in (first, second):
        with path.open('rb') as image:
            hashes.append(digest(image))
        print(f'{hashes[-1]}  {path.name}')
    if hashes[0] == hashes[1]:
        print('Disk images match.')
        return 0
    print('Disk images differ.')
    left, right = bundle(first), bundle(second)
    changed = [p for p in sorted(left.keys() | right.keys()) if left.get(p) != right.get(p)]
    print(f'Application entries differing in path, mode or content: {len(changed)}')
    for path in changed:
        print(f'  {path!r}: {left.get(path)} -> {right.get(path)}')
    return 1


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('cached', type=Path)
    parser.add_argument('clean', type=Path)
    args = parser.parse_args()
    raise SystemExit(compare(args.cached, args.clean))
