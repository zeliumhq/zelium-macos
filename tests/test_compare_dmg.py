"""Tests of the disk image comparison and its application diagnostics."""
import contextlib
import io
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from scripts import compare_dmg as dmg


class DiskImageTest(unittest.TestCase):
    def test_only_identical_images_pass(self):
        with tempfile.TemporaryDirectory() as tmp, contextlib.redirect_stdout(io.StringIO()):
            first, second = Path(tmp) / 'a.dmg', Path(tmp) / 'b.dmg'
            first.write_bytes(b'one')
            second.write_bytes(b'one')
            self.assertEqual(dmg.compare(first, second), 0)
            second.write_bytes(b'two')
            with patch.object(dmg, 'bundle', return_value={}) as bundle:
                self.assertEqual(dmg.compare(first, second), 1)
                self.assertEqual(bundle.call_count, 2)

    def test_files_links_and_modes(self):
        binary = dmg.APP + '/Contents/MacOS/Zelium'
        link = dmg.APP + '/link'
        listing = (f'Path = {binary}\nSize = 2\nMode = -rwxr-xr-x\nAlternate Stream = -\n\n'
                   f'Path = {link}\nSize = 1\nMode = lrwxr-xr-x\nAlternate Stream = -')

        def read(data, text=listing):
            return dmg.manifest(text, [link, binary], io.BytesIO(data))

        base = read(b'abc')
        self.assertNotEqual(base[link], read(b'xbc')[link])
        self.assertNotEqual(base[binary], read(b'abx')[binary])
        self.assertNotEqual(base, read(b'abc', listing.replace('-rwx', '-rw-')))
        for data in (b'ab', b'abcd'):
            with self.assertRaises(ValueError):
                read(data)
        with self.assertRaises(ValueError):
            read(b'abc', listing + '\n\n' + listing)
