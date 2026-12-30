"""Payload integrity and the native signed disk image round trip."""
import os
from pathlib import Path
import plistlib
import shutil
import subprocess
import tempfile
import unittest

from scripts import make_dmg


class ImageTest(unittest.TestCase):
    def test_manifest_tracks_content_permissions_and_links(self):
        with tempfile.TemporaryDirectory() as tmp:
            app = Path(tmp) / 'Zelium.app'
            app.mkdir()
            binary = app / 'Zelium'
            binary.write_bytes(b'one')
            binary.chmod(0o755)
            link = app / 'link'
            link.symlink_to('Zelium')
            original = make_dmg.manifest(app)
            binary.chmod(0o644)
            self.assertNotEqual(original, make_dmg.manifest(app))
            binary.chmod(0o755)
            binary.write_bytes(b'two')
            self.assertNotEqual(original, make_dmg.manifest(app))
            binary.write_bytes(b'one')
            os.utime(binary, (1, 1))
            self.assertEqual(original, make_dmg.manifest(app))
            link.unlink()
            link.symlink_to('missing')
            self.assertNotEqual(original, make_dmg.manifest(app))

    @unittest.skipUnless(os.environ.get('DMGR'), 'needs macOS and the pinned image writer')
    def test_signed_app_round_trip(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            app = root / 'one/Zelium.app'
            contents = app / 'Contents'
            binary = contents / 'MacOS/Zelium'
            binary.parent.mkdir(parents=True)
            subprocess.run(['clang', '-x', 'c', '-', '-o', binary], check=True,
                           input=b'int main(void) { return 0; }\n')
            (contents / 'Info.plist').write_bytes(plistlib.dumps({
                'CFBundleIdentifier': 'org.example.dmg-test',
                'CFBundleExecutable': 'Zelium', 'CFBundlePackageType': 'APPL',
                'CFBundleVersion': '1',
            }))
            resources = contents / 'Resources'
            resources.mkdir()
            (resources / 'value').write_bytes(b'test')
            (resources / 'current').symlink_to('value')
            subprocess.run(['codesign', '--force', '--deep', '--sign', '-', app], check=True)
            other = root / 'two/Zelium.app'
            shutil.copytree(app, other, symlinks=True)
            os.utime(other / 'Contents/Resources/value', (123456789, 123456789))
            expected = make_dmg.manifest(app)
            images = []
            for source in (app, other):
                image = source.parent / 'test.dmg'
                entries = make_dmg.manifest(source)
                self.assertEqual(expected, entries)
                make_dmg.create(Path(os.environ['DMGR']), source, image, entries)
                make_dmg.verify(image, expected)
                images.append(image.read_bytes())
            self.assertEqual(images[0], images[1])
