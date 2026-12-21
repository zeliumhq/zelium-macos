#!/usr/bin/env python3
"""Checks of the app bundle that the package job signs and puts in the disk image.

    mac_app.py check --app Zelium.app --arch arm64|x64 --helium-version V --chromium-version V

  - the app is Zelium's: CFBundleName and CFBundleExecutable Zelium, an identifier that is not
    Helium's, CFBundleShortVersionString the Helium or Chromium version, the executable there
  - no updates: neither Sparkle.framework anywhere in the bundle nor Sparkle's keys (SU...) in
    any Info.plist in it, as enable_sparkle=false builds it
  - the main executable is of the architecture asked for (lipo -archs, when lipo is there)
  - every symbolic link in the bundle (a framework's Versions/Current and the like) is relative
    and stays inside the bundle, so that the disk image holds the bundle and nothing else
  - nothing in it but directories, regular files and such links

Exit status 0, 1 when a check fails, 2 for a usage error.
"""

import argparse
import os
import plistlib
import shutil
import stat
import subprocess
import sys
from pathlib import Path

PRODUCT = 'Zelium'
HELIUM_IDS = ('net.imput.',)
ARCHES = {'arm64': 'arm64', 'x64': 'x86_64'}


class AppError(Exception):
    pass


def load_plist(path):
    with open(path, 'rb') as file:
        return plistlib.load(file)


def check_info(app, helium_version, chromium_version):
    info = load_plist(app / 'Contents/Info.plist')
    for key in ('CFBundleName', 'CFBundleExecutable'):
        if info.get(key) != PRODUCT:
            raise AppError(f'Info.plist: {key} is {info.get(key)!r}, not {PRODUCT}')
    identifier = str(info.get('CFBundleIdentifier', ''))
    if not identifier or identifier.startswith(HELIUM_IDS):
        raise AppError(f"Info.plist: CFBundleIdentifier {identifier!r} is Helium's or none")
    version = info.get('CFBundleShortVersionString')
    if version not in (helium_version, chromium_version):
        raise AppError(f'Info.plist: CFBundleShortVersionString {version!r} is neither the Helium '
                       f'version {helium_version} nor the Chromium version {chromium_version}')
    executable = app / 'Contents/MacOS' / PRODUCT
    if not executable.is_file() or executable.is_symlink() or not os.access(executable, os.X_OK):
        raise AppError(f'{executable} is not an executable file')
    return info, executable


def walk(app):
    """Every path under app, without following links: (path, lstat)"""
    for dirpath, dirnames, filenames in os.walk(app):
        for name in dirnames + filenames:
            path = Path(dirpath) / name
            yield path, path.lstat()


def check_tree(app):
    root = app.resolve()
    links = plists = 0
    for path, info in walk(app):
        relative = path.relative_to(app)
        if stat.S_ISLNK(info.st_mode):
            target = os.readlink(path)
            if os.path.isabs(target):
                raise AppError(f'{relative} links to the absolute path {target}')
            resolved = (path.parent / target).resolve()
            if resolved != root and root not in resolved.parents:
                raise AppError(f'{relative} links out of the bundle ({target})')
            links += 1
        elif not (stat.S_ISDIR(info.st_mode) or stat.S_ISREG(info.st_mode)):
            raise AppError(f'{relative} is neither a directory, a file nor a link')
        if path.name.startswith('Sparkle') and path.suffix in ('.framework', '.app', '.xpc'):
            raise AppError(f'{relative}: Sparkle is in the app, though updates are off')
        if path.name == 'Info.plist' and stat.S_ISREG(info.st_mode):
            plists += 1
            keys = sorted(key for key in load_plist(path) if key.startswith('SU'))
            if keys:
                raise AppError(f'{relative} holds Sparkle\'s keys {", ".join(keys)}')
    return links, plists


def check_arch(executable, arch):
    lipo = shutil.which('lipo')
    if not lipo:
        print('no lipo: the architecture is not checked')
        return
    result = subprocess.run([lipo, '-archs', str(executable)], capture_output=True, text=True,
                            check=False)
    found = result.stdout.split()
    if result.returncode != 0 or found != [ARCHES[arch]]:
        raise AppError(f'{executable} is built for {" ".join(found) or "nothing lipo knows"}, '
                       f'not {ARCHES[arch]}')


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__.split('\n\n', 1)[0])
    commands = parser.add_subparsers(dest='command', required=True)
    p = commands.add_parser('check', help='check the app bundle before it is signed and packed')
    p.add_argument('--app', required=True)
    p.add_argument('--arch', required=True, choices=sorted(ARCHES))
    p.add_argument('--helium-version', required=True)
    p.add_argument('--chromium-version', required=True)
    args = parser.parse_args(argv)
    app = Path(args.app)
    try:
        if not app.is_dir() or app.is_symlink() or app.suffix != '.app':
            raise AppError(f'{app} is not an app bundle')
        info, executable = check_info(app, args.helium_version, args.chromium_version)
        links, plists = check_tree(app)
        check_arch(executable, args.arch)
    except (AppError, OSError, ValueError, plistlib.InvalidFileException) as error:
        print(f'::error title=App bundle::{error}', flush=True)
        return 1
    print(f'{app.name}: {info["CFBundleIdentifier"]} {info["CFBundleShortVersionString"]}, '
          f'{args.arch}; no Sparkle in its {plists} Info.plist files; {links} links, all inside')
    return 0


if __name__ == '__main__':
    sys.exit(main())
