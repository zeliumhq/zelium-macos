#!/usr/bin/env python3
"""Draws the macOS app icon from zelium's logo (zelium/branding/gen.py), in the sources that
scripts/mac_icons.py compiles into the app's Assets.car and app.icns.

    branding/mac/gen.py          writes the sources below (resvg on PATH for the PNGs:
                                 `nix shell nixpkgs#resvg`, or `brew install resvg`)
    branding/mac/gen.py --check  exits 1 when a source is not what this writes

Assets.xcassets/AppIcon.appiconset
    The icon for macOS before 26, and app.icns (iconutil takes the same PNGs): zelium's tile on
    Apple's grid, 824 of 1024 px with 100 px around it and a soft shadow below, in every size
    of the Finder, 16 to 512 pt at 1x and 2x. Where the tile is 40 px or less across, it is
    zelium's small drawing (no hairlines or shading, a larger flower), as on the other
    platforms.
Assets.xcassets/Icon.iconset
    The badge macOS puts on the documents the app opens (the Info.plist's
    UTTypeIconBadgeName "Icon"): the tile full-bleed, 256 pt at 1x and 2x.
AppIcon.icon
    The icon of macOS 26 and later, an Icon Composer document: zelium's graphite gradient as the
    background and the flower as one glass layer, which the system shapes and lights itself.

Chromium's Info.plist names the icon AppIcon (CFBundleIconName) and app.icns (CFBundleIconFile);
helium-macos replaces both files with Helium's, and these replace Helium's in turn.
"""

import argparse
import importlib.util
import json
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path

HERE = Path(__file__).resolve().parent
ZELIUM_GEN = HERE.parents[1] / 'zelium' / 'branding' / 'gen.py'

# Apple's grid for macOS app icons, in px of the 1024 canvas.
CANVAS, TILE_SIZE, MARGIN = 1024, 824, 100
# The shadow under the tile, in px of the 1024 canvas: offset down, blur, opacity.
SHADOW = (10, 10, 0.3)

# (file name, size in px) of AppIcon.appiconset, as iconutil names an .iconset's files too.
APPICON = tuple((f'icon_{pt}x{pt}{"@2x" if scale == 2 else ""}.png', pt * scale, pt, scale)
                for pt in (16, 32, 128, 256, 512) for scale in (1, 2))
BADGE = (('icon_256x256.png', 256), ('icon_256x256@2x.png', 512))


def load_zelium_gen():
    if not ZELIUM_GEN.is_file():
        raise SystemExit(f'gen.py: {ZELIUM_GEN} is missing; run git submodule update --init zelium')
    spec = importlib.util.spec_from_file_location('zelium_branding_gen', ZELIUM_GEN)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def grid_icon(zg, size):
    """zelium's tile on Apple's grid, for size px"""
    small = size * TILE_SIZE / CANVAS <= zg.SMALL_MAX
    defs, body = zg.icon_layers(small)
    scale = TILE_SIZE / 256
    dy, blur, opacity = SHADOW
    shadow = (f'<filter id="drop" x="-20%" y="-20%" width="140%" height="150%" '
              f'color-interpolation-filters="sRGB">'
              f'<feGaussianBlur in="SourceAlpha" stdDeviation="{zg.f(blur / 2)}"/>'
              f'<feOffset dy="{dy}" result="blur"/>'
              f'<feFlood flood-color="#000000" flood-opacity="{opacity}"/>'
              f'<feComposite in2="blur" operator="in"/></filter>')
    placed = f'translate({MARGIN} {MARGIN}) scale({zg.f(scale)})'
    content = (f'<g filter="url(#drop)"><path transform="{placed}" d="{zg.TILE}" fill="#000000"/>'
               f'</g>\n<g transform="{placed}">\n{body}\n</g>')
    return zg.svg(defs + '\n' + shadow, content, size=size, view=CANVAS)


def badge_icon(zg, size):
    return zg.svg(*zg.icon_layers(size <= zg.SMALL_MAX), size=size)


def flower_svg(zg):
    """The flower alone, for Icon Composer: on the tile's 256 canvas, so that the layer's scale
    puts it where it is on the bitmaps"""
    return (f'<svg width="512" height="512" viewBox="0 0 256 256" fill="none" '
            f'xmlns="http://www.w3.org/2000/svg">\n'
            f'<path d="{zg.petals_svg()}" fill="#FFFFFF"/>\n</svg>\n')


def srgb(hex_color, alpha=1.0):
    r, g, b = (int(hex_color[i:i + 2], 16) / 255 for i in (1, 3, 5))
    return f'srgb:{r:.5f},{g:.5f},{b:.5f},{alpha:.5f}'


def icon_json(zg):
    top, _, bottom = zg.TILE_BG
    return {
        'fill': {'linear-gradient': [srgb(top), srgb(bottom)]},
        'groups': [{
            'layers': [{
                'fill': {'solid': srgb('#FAFAFA')},
                'glass': True,
                'hidden': False,
                'image-name': 'lotus.svg',
                'name': 'lotus',
                # The 512 pt drawing to the 824 pt tile, as on the bitmaps.
                'position': {'scale': round(TILE_SIZE / 512, 4), 'translation-in-points': [0, 0]},
            }],
            'shadow': {'kind': 'neutral', 'opacity': 0.5},
            'specular': 'inside',
            'translucency': {'enabled': True, 'value': 0.4},
        }],
        'supported-platforms': {'squares': 'shared'},
    }


def appiconset_contents():
    images = [{'filename': name, 'idiom': 'mac', 'scale': f'{scale}x', 'size': f'{pt}x{pt}'}
              for name, _, pt, scale in APPICON]
    return {'images': images, 'info': {'author': 'xcode', 'version': 1}}


def json_text(data):
    return json.dumps(data, indent=2) + '\n'


def render(svg_text, size, out, tmp):
    source = Path(tmp) / f'{out.stem}.svg'
    source.write_text(svg_text, encoding='utf-8')
    subprocess.run(['resvg', '-w', str(size), '-h', str(size), str(source), str(out)], check=True)


def write(root):
    zg = load_zelium_gen()
    if not shutil.which('resvg'):
        raise SystemExit('gen.py: resvg is not on PATH; run in `nix shell nixpkgs#resvg`')
    catalog = root / 'Assets.xcassets'
    appicon, badge = catalog / 'AppIcon.appiconset', catalog / 'Icon.iconset'
    stack = root / 'AppIcon.icon'
    for directory in (appicon, badge, stack / 'Assets'):
        directory.mkdir(parents=True, exist_ok=True)
    (catalog / 'Contents.json').write_text(
        json_text({'info': {'author': 'xcode', 'version': 1}}), encoding='utf-8')
    (appicon / 'Contents.json').write_text(json_text(appiconset_contents()), encoding='utf-8')
    (stack / 'icon.json').write_text(json_text(icon_json(zg)), encoding='utf-8')
    (stack / 'Assets' / 'lotus.svg').write_text(flower_svg(zg), encoding='utf-8')
    with tempfile.TemporaryDirectory() as tmp:
        for name, size, _, _ in APPICON:
            render(grid_icon(zg, size), size, appicon / name, tmp)
        for name, size in BADGE:
            render(badge_icon(zg, size), size, badge / name, tmp)


def main():
    parser = argparse.ArgumentParser(description=__doc__.split('\n\n', 1)[0])
    parser.add_argument('--check', action='store_true',
                        help='exit 1 when a source differs from what this writes')
    args = parser.parse_args()
    if not args.check:
        write(HERE)
        return 0
    with tempfile.TemporaryDirectory() as tmp:
        write(Path(tmp))
        differ = []
        for path in sorted(Path(tmp).rglob('*')):
            if path.is_file():
                rel = path.relative_to(tmp)
                mine = HERE / rel
                if not mine.is_file() or mine.read_bytes() != path.read_bytes():
                    differ.append(str(rel))
        if differ:
            print('gen.py: not what it writes: ' + ', '.join(differ), file=sys.stderr)
            return 1
    return 0


if __name__ == '__main__':
    sys.exit(main())
