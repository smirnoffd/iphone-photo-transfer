import io
import tempfile
import unittest
from pathlib import Path

from photo_transfer.server import TransferHandler


def part(field: str, filename: str, data: bytes) -> bytes:
    header = f'--b\r\nContent-Disposition: form-data; name="{field}"; filename="{filename}"\r\n\r\n'
    return header.encode("utf-8") + data + b"\r\n"


class MultipartTest(unittest.TestCase):
    def test_unicode_name_after_unexpected_field(self) -> None:
        body = part("other", "skip.jpg", b"no") + part("photos", "Фото 1+2.jpg", b"yes") + b"--b--\r\n"
        handler = TransferHandler.__new__(TransferHandler)
        handler.rfile = io.BytesIO(body)
        with tempfile.TemporaryDirectory() as directory:
            saved = handler._read_multipart(b"b", len(body), "photos", Path(directory))
            self.assertEqual(saved, ["Фото 1+2.jpg"])
            self.assertEqual((Path(directory) / saved[0]).read_bytes(), b"yes")

    def test_live_photo_pair_keeps_both_names(self) -> None:
        names = ["IMG_1__live-AB.HEIC", "IMG_1__live-AB.MOV"]
        body = b"".join(part("photos", name, name.encode()) for name in names) + b"--b--\r\n"
        handler = TransferHandler.__new__(TransferHandler)
        handler.rfile = io.BytesIO(body)
        with tempfile.TemporaryDirectory() as directory:
            saved = handler._read_multipart(b"b", len(body), "photos", Path(directory))
            self.assertEqual(saved, names)


if __name__ == "__main__":
    unittest.main()
