from __future__ import annotations

import http.client
import json
import tempfile
import threading
import unittest
from pathlib import Path

from photo_transfer.server import create_server
from photo_transfer.usb import USBPhotoBackend


class TransferServerTests(unittest.TestCase):
    def setUp(self) -> None:
        self.temporary = tempfile.TemporaryDirectory()
        self.root = Path(self.temporary.name)
        self.dcim = self.root / "mount" / "DCIM"
        self.dcim.mkdir(parents=True)
        (self.dcim / "IMG_0001.JPG").write_bytes(b"usb photo")
        self.backend = USBPhotoBackend(mount_root=self.root / "mount")
        self.destination = self.root / "Pictures"
        self.incoming = self.destination / "From iPhone"
        self.token = "test-token"
        self.server = create_server(
            "127.0.0.1",
            0,
            self.backend,
            self.destination,
            self.incoming,
            self.token,
            Path(__file__).parents[1] / "static",
        )
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        self.thread.start()
        self.port = self.server.server_address[1]

    def tearDown(self) -> None:
        self.server.shutdown()
        self.server.server_close()
        self.thread.join()
        self.backend.close()
        self.temporary.cleanup()

    def request(
        self,
        method: str,
        path: str,
        body: bytes | None = None,
        headers: dict[str, str] | None = None,
        authorized: bool = True,
    ) -> tuple[int, dict[str, str], bytes]:
        connection = http.client.HTTPConnection("127.0.0.1", self.port, timeout=5)
        request_headers = dict(headers or {})
        if authorized:
            request_headers["X-Transfer-Token"] = self.token
        connection.request(method, path, body=body, headers=request_headers)
        response = connection.getresponse()
        result = response.status, dict(response.getheaders()), response.read()
        connection.close()
        return result

    def test_status_and_photo_list(self) -> None:
        status, _, body = self.request("GET", "/api/status")
        self.assertEqual(status, 200)
        self.assertTrue(json.loads(body)["usb"]["connected"])
        status, _, body = self.request("GET", "/api/photos")
        self.assertEqual(status, 200)
        self.assertEqual(json.loads(body)["photos"][0]["name"], "IMG_0001.JPG")

    def test_import_endpoint(self) -> None:
        body = json.dumps({"files": ["IMG_0001.JPG"]}).encode()
        status, _, response = self.request(
            "POST",
            "/api/import",
            body,
            {"Content-Type": "application/json"},
        )
        self.assertEqual(status, 200)
        self.assertEqual((self.destination / "IMG_0001.JPG").read_bytes(), b"usb photo")
        self.assertEqual(len(json.loads(response)["copied"]), 1)

    def test_rejects_missing_token(self) -> None:
        status, _, _ = self.request("GET", "/api/photos", authorized=False)
        self.assertEqual(status, 401)

    def test_uploads_multiple_files_and_sanitizes_names(self) -> None:
        boundary = "----photo-transfer-test"
        body = (
            f"--{boundary}\r\n"
            'Content-Disposition: form-data; name="photos"; filename="../IMG_0002.HEIC"\r\n'
            "Content-Type: image/heic\r\n\r\n"
        ).encode()
        body += b"\x00\xff\r\n--not-the-boundary\r\n"
        body += (
            f"\r\n--{boundary}\r\n"
            'Content-Disposition: form-data; name="photos"; filename="IMG_0002.HEIC"\r\n'
            "Content-Type: image/heic\r\n\r\nsecond"
        ).encode()
        body += f"\r\n--{boundary}--\r\n".encode()
        status, _, response = self.request(
            "POST",
            "/upload",
            body,
            {"Content-Type": f"multipart/form-data; boundary={boundary}"},
        )
        self.assertEqual(status, 200, response)
        self.assertEqual((self.incoming / "IMG_0002.HEIC").read_bytes(), b"\x00\xff\r\n--not-the-boundary\r\n")
        self.assertEqual((self.incoming / "IMG_0002 (1).HEIC").read_bytes(), b"second")

    def test_upload_accepts_final_boundary_without_newline(self) -> None:
        boundary = "----photo-transfer-test"
        body = (
            f"--{boundary}\r\n"
            'Content-Disposition: form-data; name="photos"; filename="one.jpg"\r\n\r\n'
            "one"
            f"\r\n--{boundary}--"
        ).encode()
        status, _, _ = self.request(
            "POST",
            "/upload",
            body,
            {"Content-Type": f"multipart/form-data; boundary={boundary}"},
        )
        self.assertEqual(status, 200)
        self.assertEqual((self.incoming / "one.jpg").read_bytes(), b"one")

    def test_outgoing_queue_download_and_acknowledgement(self) -> None:
        boundary = "----outgoing-test"
        body = (
            f"--{boundary}\r\n"
            'Content-Disposition: form-data; name="files"; filename="new.jpg"\r\n'
            "Content-Type: image/jpeg\r\n\r\nnew photo"
            f"\r\n--{boundary}--\r\n"
        ).encode()
        status, _, _ = self.request(
            "POST",
            "/api/outgoing",
            body,
            {"Content-Type": f"multipart/form-data; boundary={boundary}"},
        )
        self.assertEqual(status, 200)
        status, _, response = self.request("GET", "/api/outgoing")
        self.assertEqual(status, 200)
        self.assertEqual(json.loads(response)["items"][0]["name"], "new.jpg")
        status, _, response = self.request("GET", "/api/outgoing/content?name=new.jpg")
        self.assertEqual(status, 200)
        self.assertEqual(response, b"new photo")
        status, _, _ = self.request("POST", "/api/outgoing/ack?name=new.jpg")
        self.assertEqual(status, 200)
        self.assertFalse((self.destination / "To iPhone" / "Pending" / "new.jpg").exists())
        self.assertEqual(
            (self.destination / "To iPhone" / "Sent" / "new.jpg").read_bytes(),
            b"new photo",
        )

    def test_outgoing_rejects_path_traversal(self) -> None:
        status, _, _ = self.request("GET", "/api/outgoing/content?name=..%2Foutside.jpg")
        self.assertEqual(status, 400)

    def test_migration_upload_appears_in_destination_queue(self) -> None:
        self.server.incoming = self.server.pending
        boundary = "----migration-test"
        body = (
            f"--{boundary}\r\n"
            'Content-Disposition: form-data; name="photos"; filename="migration.heic"\r\n'
            "Content-Type: image/heic\r\n\r\noriginal photo"
            f"\r\n--{boundary}--\r\n"
        ).encode()
        status, _, _ = self.request(
            "POST",
            "/upload",
            body,
            {"Content-Type": f"multipart/form-data; boundary={boundary}"},
        )
        self.assertEqual(status, 200)
        self.assertEqual((self.server.pending / "migration.heic").read_bytes(), b"original photo")
        status, _, response = self.request("GET", "/api/outgoing")
        self.assertEqual(status, 200)
        self.assertEqual(json.loads(response)["items"][0]["name"], "migration.heic")


if __name__ == "__main__":
    unittest.main()
