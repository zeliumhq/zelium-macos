"""Write a reproducible HFS+ image of the signed app and check it on macOS."""
import argparse
import hashlib
import json
import os
from pathlib import Path
import stat
import subprocess
import tempfile


def manifest(app):
    """Hash regular files, modes and link targets without traversing symlinks."""
    entries = {}

    def visit(path):
        mode = path.lstat().st_mode
        key = path.relative_to(app).as_posix()
        if stat.S_ISLNK(mode):
            # HFS+ gives links a fixed mode.
            entries[key] = ('link', os.readlink(path))
        elif stat.S_ISDIR(mode):
            entries[key] = ('dir', stat.S_IMODE(mode))
            for child in path.iterdir():
                visit(child)
        elif stat.S_ISREG(mode):
            digest = hashlib.sha256()
            with path.open('rb') as stream:
                for block in iter(lambda: stream.read(1024 * 1024), b''):
                    digest.update(block)
            entries[key] = ('file', stat.S_IMODE(mode), digest.hexdigest())
        else:
            raise ValueError(f'Unsupported entry: {key!r}')

    if app.is_symlink() or not app.is_dir() or app.name != 'Zelium.app':
        raise ValueError('Expected a Zelium.app directory')
    visit(app)
    return entries


def create(writer, app, image, entries):
    # dmgr 0.1.1 includes source paths in its reproducible UUID seed. Give it a
    # stable relative path unique to this payload, independent of the checkout.
    seed = hashlib.sha256(json.dumps(entries, sort_keys=True).encode()).hexdigest()
    with tempfile.TemporaryDirectory() as work:
        (Path(work) / seed).symlink_to(app.absolute().parent, target_is_directory=True)
        subprocess.run([writer.absolute(), 'create', '--reproducible', '--no-xattrs',
                        '--owner', '99:99', '--applications-link', '-V', 'Zelium',
                        '-f', 'ULMO', '-o', image.absolute(), f'{seed}/Zelium.app'],
                       cwd=work, env=dict(os.environ, SOURCE_DATE_EPOCH='0'), check=True)


def verify(image, entries):
    subprocess.run(['hdiutil', 'verify', image], check=True)
    with tempfile.TemporaryDirectory() as mount:
        subprocess.run(['hdiutil', 'attach', '-readonly', '-nobrowse', '-mountpoint', mount,
                        image], check=True)
        try:
            app = Path(mount) / 'Zelium.app'
            if os.readlink(Path(mount) / 'Applications') != '/Applications':
                raise ValueError('Incorrect Applications link')
            if manifest(app) != entries:
                raise ValueError('Mounted app differs from the signed input')
            subprocess.run(['codesign', '--verify', '--deep', '--strict', app], check=True)
        finally:
            subprocess.run(['hdiutil', 'detach', mount], check=True)


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('writer', type=Path)
    parser.add_argument('app', type=Path)
    parser.add_argument('image', type=Path)
    args = parser.parse_args()
    expected = manifest(args.app)
    create(args.writer, args.app, args.image, expected)
    verify(args.image, expected)
