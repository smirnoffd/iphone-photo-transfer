from __future__ import annotations

import tempfile
import unittest
from pathlib import Path

from photo_transfer.usb import USBError, USBPhotoBackend


class USBPhotoBackendTests(unittest.TestCase):
    def setUp(self) -> None:
        self.temporary = tempfile.TemporaryDirectory()
        self.root = Path(self.temporary.name)
        self.dcim = self.root / "mount" / "DCIM"
        (self.dcim / "100APPLE").mkdir(parents=True)
        (self.dcim / "100APPLE" / "IMG_0001.HEIC").write_bytes(b"first")
        (self.dcim / "IMG_0002.JPG").write_bytes(b"second")
        (self.dcim / "notes.txt").write_text("not a photo")
        self.backend = USBPhotoBackend(mount_root=self.root / "mount")
        self.destination = self.root / "destination"

    def tearDown(self) -> None:
        self.backend.close()
        self.temporary.cleanup()

    def test_lists_only_gallery_photos_recursively(self) -> None:
        photos = self.backend.list_photos()
        self.assertEqual(
            {photo.relative_path for photo in photos},
            {"100APPLE/IMG_0001.HEIC", "IMG_0002.JPG"},
        )

    def test_import_copies_selected_photo_and_avoids_overwrite(self) -> None:
        first = self.backend.import_photos(["100APPLE/IMG_0001.HEIC"], self.destination)
        second = self.backend.import_photos(["100APPLE/IMG_0001.HEIC"], self.destination)
        self.assertEqual((self.destination / "IMG_0001.HEIC").read_bytes(), b"first")
        self.assertEqual((self.destination / "IMG_0001 (1).HEIC").read_bytes(), b"first")
        self.assertEqual(len(first), 1)
        self.assertEqual(len(second), 1)

    def test_rejects_path_traversal(self) -> None:
        with self.assertRaises(USBError):
            self.backend.import_photos(["../outside.jpg"], self.destination)
        self.assertFalse((self.root / "outside.jpg").exists())


if __name__ == "__main__":
    unittest.main()
