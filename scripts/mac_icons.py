#!/usr/bin/env python3
"""zelium's macOS app icon in the tree and in the app: Assets.car and app.icns.

Chromium's Info.plist names the app's icon AppIcon (CFBundleIconName, looked up in
Contents/Resources/Assets.car) and app.icns (CFBundleIconFile, what Finder falls back to), and the
badge of the documents the app opens Icon (UTTypeIconBadgeName, in Assets.car too). The build
copies chrome/app/theme/chromium/mac/Assets.car and app.icns into the app (and into its helper
apps). helium-macos replaces both with Helium's (resources/platform_resources.txt), and zelium's
apply_branding.py leaves them alone; this compiles zelium's in their place, from
branding/mac/ (branding/mac/gen.py draws them):

    mac_icons.py build --sources branding/mac --tree SRC --helium-assets DIR --record FILE
        compiles Assets.xcassets (AppIcon.appiconset, Icon.iconset) with AppIcon.icon, the Icon
        Composer document of macOS 26, into Assets.car with Xcode's actool, as Chromium's
        tools/mac/icons/compile_car.py does; when actool refuses the Icon Composer document, the
        bitmaps alone (macOS 26 then shows them on its own tile), with a warning. app.icns comes
        from the same bitmaps with iconutil. Both are checked (assetutil lists AppIcon and Icon,
        app.icns gives every bitmap back, neither is the file of Helium's in DIR) before they replace
        Helium's in SRC/chrome/app/theme/chromium/mac; FILE records their SHA-256 digests.
    mac_icons.py check-app --app APP --record FILE --helium-assets DIR
        every Assets.car and app.icns in the app bundle is one that `build` recorded, and none is
        Helium's; the Info.plist names AppIcon and app.icns; Assets.car holds AppIcon and Icon

Exit status 0, 1 when a check fails, 2 for a usage error.
"""

import argparse
import hashlib
import json
import os
import plistlib
import re
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path

MAC_THEME = Path('chrome/app/theme/chromium/mac')
FILES = ('Assets.car', 'app.icns')
# The names Chromium's Info.plist looks up in Assets.car.
CAR_NAMES = ('AppIcon', 'Icon')
# Notices of actool that Chromium's compile_car.py lets pass for an Icon Composer document.
HARMLESS = ('Ambiguous Content', 'Failed to generate flattened icon stack')
# The PNG entries of 128, 256, 512 and 1024 pixels, which every iconutil writes under these
# OSTypes; the small sizes' types have changed between macOS versions, so app.icns is also turned
# back into an iconset, which has to give every bitmap of AppIcon.appiconset again.
ICNS_TYPES = {'ic07', 'ic08', 'ic09', 'ic10'}
RECORD_LINE = re.compile(r'([0-9a-f]{64})  (Assets\.car|app\.icns)')


class IconError(Exception):
    pass


def sha256(path):
    digest = hashlib.sha256()
    with open(path, 'rb') as file:
        for block in iter(lambda: file.read(1 << 20), b''):
            digest.update(block)
    return digest.hexdigest()


def run(argv, **kwargs):
    print('+ ' + ' '.join(str(arg) for arg in argv), flush=True)
    return subprocess.run([str(arg) for arg in argv], check=False, **kwargs)


def deployment_target(tree):
    """mac_deployment_target of the tree's build/config/mac/mac_sdk.gni"""
    text = (Path(tree) / 'build/config/mac/mac_sdk.gni').read_text(encoding='utf-8')
    found = re.findall(r'^\s*mac_deployment_target\s*=\s*"([0-9.]+)"', text, re.M)
    if len(found) != 1:
        raise IconError('build/config/mac/mac_sdk.gni names no single mac_deployment_target')
    return found[0]


def actool(catalog, stack, out_dir, target):
    """actool's compile of the catalog (and the Icon Composer document stack, or None): the
    problems it reported, [] when it wrote out_dir/Assets.car"""
    out_dir.mkdir(parents=True, exist_ok=True)
    plist = out_dir.parent / f'{out_dir.name}-partial.plist'
    argv = ['xcrun', 'actool', '--output-format=xml1', '--notices', '--warnings', '--errors',
            '--platform=macosx', '--target-device=mac', '--minimum-deployment-target=' + target,
            '--app-icon=AppIcon', '--output-partial-info-plist=' + str(plist)]
    if stack is not None:
        argv += ['--lightweight-asset-runtime-mode=enabled', '--include-all-app-icons',
                 '--enable-icon-stack-fallback-generation=disabled']
    argv += ['--compile=' + str(out_dir), str(catalog)] + ([str(stack)] if stack else [])
    result = run(argv, capture_output=True)
    sys.stdout.write(result.stdout.decode('utf-8', 'replace'))
    sys.stderr.write(result.stderr.decode('utf-8', 'replace'))
    problems = []
    try:
        report = plistlib.loads(result.stdout) if result.stdout.strip() else {}
    except plistlib.InvalidFileException:
        report = {}
        problems.append('actool wrote no plist report')
    for kind in ('errors', 'warnings', 'notices'):
        for item in report.get(f'com.apple.actool.{kind}', []) or []:
            text = ' '.join(str(item.get(key, '')) for key in ('type', 'description',
                                                               'failure-reason')).strip()
            if kind == 'errors' or not any(name in text for name in HARMLESS):
                problems.append(f'{kind}: {text}')
    if result.returncode != 0:
        problems.append(f'actool exited with {result.returncode}')
    if not (out_dir / 'Assets.car').is_file():
        problems.append('actool wrote no Assets.car')
    return problems


def car_names(car):
    """The names of the renditions in an Assets.car, as assetutil lists them"""
    result = run(['xcrun', 'assetutil', '--info', car], capture_output=True)
    if result.returncode != 0:
        raise IconError(f'assetutil cannot read {car}: '
                        + result.stderr.decode('utf-8', 'replace').strip())
    try:
        entries = json.loads(result.stdout)
    except ValueError as error:
        raise IconError(f'assetutil printed no JSON for {car}') from error
    return {entry.get('Name') for entry in entries if isinstance(entry, dict)} - {None}


def icns_types(path):
    """The OSTypes of an .icns file's entries"""
    data = Path(path).read_bytes()
    if len(data) < 8 or data[:4] != b'icns' or int.from_bytes(data[4:8], 'big') != len(data):
        raise IconError(f'{path} is not an .icns file')
    types, pos = set(), 8
    while pos + 8 <= len(data):
        kind, length = data[pos:pos + 4].decode('latin-1'), int.from_bytes(data[pos + 4:pos + 8], 'big')
        if length < 8 or pos + length > len(data):
            raise IconError(f'{path}: a broken entry at byte {pos}')
        types.add(kind)
        pos += length
    if pos != len(data):
        raise IconError(f'{path}: {len(data) - pos} bytes after the last entry')
    return types


def helium_digests(helium_assets):
    digests = {}
    for name in FILES:
        path = Path(helium_assets) / name
        if not path.is_file():
            raise IconError(f"Helium's {path} is missing: cannot tell zelium's from Helium's")
        digests[name] = sha256(path)
    return digests


def icns_round_trip(icns, work):
    """The file names of the iconset that iconutil makes of an .icns file"""
    iconset = Path(work) / 'round-trip.iconset'
    result = run(['iconutil', '--convert', 'iconset', '--output', iconset, icns])
    if result.returncode != 0 or not iconset.is_dir():
        raise IconError(f'iconutil cannot turn {icns} back into an iconset')
    return {path.name for path in iconset.iterdir()}


def check_files(car, icns, helium, bitmaps, work):
    names = car_names(car)
    missing = [name for name in CAR_NAMES if name not in names]
    if missing:
        raise IconError(f'{car} holds no {", ".join(missing)} (it holds {sorted(names)})')
    types = icns_types(icns)
    if not ICNS_TYPES <= types:
        raise IconError(f'{icns} lacks {sorted(ICNS_TYPES - types)} (it holds {sorted(types)})')
    lost = set(bitmaps) - icns_round_trip(icns, work)
    if lost:
        raise IconError(f'{icns} does not give {sorted(lost)} back')
    for path, name in ((car, 'Assets.car'), (icns, 'app.icns')):
        if sha256(path) == helium[name]:
            raise IconError(f"{path} is Helium's {name}")
    return names


def build(args):
    sources, tree = Path(args.sources), Path(args.tree)
    helium = helium_digests(args.helium_assets)
    target = deployment_target(tree)
    with tempfile.TemporaryDirectory(prefix='zelium-icons-') as tmp:
        tmp = Path(tmp)
        catalog = tmp / 'Assets.xcassets'
        shutil.copytree(sources / 'Assets.xcassets', catalog)
        stack = None
        if (sources / 'AppIcon.icon').is_dir():
            stack = tmp / 'AppIcon.icon'
            shutil.copytree(sources / 'AppIcon.icon', stack)
        out = tmp / 'with-stack'
        problems = actool(catalog, stack, out, target) if stack else ['no AppIcon.icon']
        layered = not problems
        if problems:
            print('::warning title=App icon::actool did not take the Icon Composer document ('
                  + '; '.join(problems) + "); Assets.car holds the bitmaps alone, which macOS 26 "
                  'shows on a tile of its own', flush=True)
            out = tmp / 'bitmaps'
            problems = actool(catalog, None, out, target)
            if problems:
                raise IconError('actool cannot compile the icon: ' + '; '.join(problems))
        iconset = tmp / 'app.iconset'
        iconset.mkdir()
        bitmaps = sorted((catalog / 'AppIcon.appiconset').glob('icon_*.png'))
        if len(bitmaps) != 10:
            raise IconError(f'AppIcon.appiconset holds {len(bitmaps)} bitmaps, not the 10 of an '
                            'iconset')
        for png in bitmaps:
            shutil.copyfile(png, iconset / png.name)
        icns = tmp / 'app.icns'
        result = run(['iconutil', '--convert', 'icns', '--output', icns, iconset])
        if result.returncode != 0 or not icns.is_file():
            raise IconError('iconutil cannot make app.icns')
        car = out / 'Assets.car'
        names = check_files(car, icns, helium, [png.name for png in bitmaps], tmp)
        dest = tree / MAC_THEME
        for path in (dest / 'Assets.car', dest / 'app.icns'):
            if path.is_symlink() or not path.is_file():
                raise IconError(f'{path} is not the regular file Helium put there')
        shutil.copyfile(car, dest / 'Assets.car')
        shutil.copyfile(icns, dest / 'app.icns')
        lines = [f'{sha256(dest / name)}  {name}' for name in FILES]
    record = Path(args.record)
    record.parent.mkdir(parents=True, exist_ok=True)
    record.write_text('\n'.join(lines) + '\n', encoding='utf-8')
    print(f'zelium\'s icon in {dest}: Assets.car ({", ".join(sorted(names))}; '
          f'{"with" if layered else "without"} the macOS 26 icon) and app.icns')
    print('\n'.join(lines))
    return 0


def read_record(path):
    found = {}
    for line in Path(path).read_text(encoding='utf-8').splitlines():
        match = RECORD_LINE.fullmatch(line)
        if not match or match[2] in found:
            raise IconError(f'{path}: not a record of mac_icons.py build: {line!r}')
        found[match[2]] = match[1]
    if set(found) != set(FILES):
        raise IconError(f'{path} records no {", ".join(sorted(set(FILES) - set(found)))}')
    return found


def check_app(args):
    app = Path(args.app)
    recorded = read_record(args.record)
    helium = helium_digests(args.helium_assets)
    info_path = app / 'Contents/Info.plist'
    with open(info_path, 'rb') as file:
        info = plistlib.load(file)
    if info.get('CFBundleIconName') != 'AppIcon' or info.get('CFBundleIconFile') not in (
            'app.icns', 'app'):
        raise IconError(f'{info_path} names the icon {info.get("CFBundleIconName")!r} / '
                        f'{info.get("CFBundleIconFile")!r}, not AppIcon / app.icns')
    found = {name: [] for name in FILES}
    for dirpath, dirnames, filenames in os.walk(app):
        dirnames[:] = [name for name in dirnames if not os.path.islink(os.path.join(dirpath, name))]
        for name in filenames:
            if name in found:
                path = Path(dirpath) / name
                if not path.is_symlink():
                    found[name].append(path)
    main = {name: app / 'Contents/Resources' / name for name in FILES}
    for name, paths in found.items():
        if main[name] not in paths:
            raise IconError(f'{main[name]} is missing')
        for path in paths:
            digest = sha256(path)
            if digest == helium[name]:
                raise IconError(f"{path} is Helium's {name}")
            if digest != recorded[name]:
                raise IconError(f'{path} is not the {name} the build compiled '
                                f'({digest[:16]}..., recorded {recorded[name][:16]}...)')
            print(f'{path.relative_to(app.parent)}: zelium\'s ({digest[:16]}...)')
    names = car_names(main['Assets.car'])
    missing = [name for name in CAR_NAMES if name not in names]
    if missing:
        raise IconError(f'{main["Assets.car"]} holds no {", ".join(missing)}')
    return 0


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__.split('\n\n', 1)[0])
    commands = parser.add_subparsers(dest='command', required=True)
    p = commands.add_parser('build', help='compile the icon and put it in the tree')
    p.add_argument('--sources', required=True)
    p.add_argument('--tree', required=True)
    p.add_argument('--helium-assets', required=True, help="helium-macos' resources/assets")
    p.add_argument('--record', required=True)
    p = commands.add_parser('check-app', help="check the icon in a built app")
    p.add_argument('--app', required=True)
    p.add_argument('--record', required=True)
    p.add_argument('--helium-assets', required=True, help="helium-macos' resources/assets")
    args = parser.parse_args(argv)
    try:
        return build(args) if args.command == 'build' else check_app(args)
    except (IconError, OSError, ValueError, plistlib.InvalidFileException) as error:
        print(f'::error title=App icon::{error}', flush=True)
        return 1


if __name__ == '__main__':
    sys.exit(main())
