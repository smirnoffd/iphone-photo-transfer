from __future__ import annotations

import html
import hmac
import json
import mimetypes
import os
import re
import tempfile
from email.message import Message
from email.parser import Parser
from email.utils import collapse_rfc2231_value
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import BinaryIO
from urllib.parse import parse_qs, urlparse

from .usb import USBError, USBPhotoBackend


MAX_JSON_SIZE = 2 * 1024 * 1024
MAX_UPLOAD_SIZE = 4 * 1024 * 1024 * 1024


class MultipartError(ValueError):
    pass


class MultipartReader:
    def __init__(self, stream: BinaryIO, boundary: bytes, content_length: int) -> None:
        self.stream = stream
        self.buffer = bytearray()
        self.eof = False
        self.remaining = content_length
        self.delimiter = b"\r\n--" + boundary

    def _fill(self) -> None:
        if self.remaining <= 0:
            self.eof = True
            return
        read = getattr(self.stream, "read1", self.stream.read)
        chunk = read(min(64 * 1024, self.remaining))
        if not chunk:
            self.eof = True
            return
        self.buffer.extend(chunk)
        self.remaining -= len(chunk)

    def read_until(
        self, delimiter: bytes, limit: int | None = None, allow_eof: bool = False
    ) -> bytes:
        while True:
            index = self.buffer.find(delimiter)
            if index >= 0:
                if limit is not None and index > limit:
                    raise MultipartError("Multipart header is too large")
                result = bytes(self.buffer[:index])
                del self.buffer[: index + len(delimiter)]
                return result
            if self.eof:
                if allow_eof and self.buffer:
                    result = bytes(self.buffer)
                    self.buffer.clear()
                    return result
                raise MultipartError("Unexpected end of multipart body")
            if limit is not None and len(self.buffer) > limit:
                raise MultipartError("Multipart header is too large")
            self._fill()

    def copy_until(self, delimiter: bytes, output: BinaryIO, limit: int) -> int:
        total = 0
        keep = len(delimiter) - 1
        while True:
            index = self.buffer.find(delimiter)
            if index >= 0:
                data = bytes(self.buffer[:index])
                output.write(data)
                total += len(data)
                if total > limit:
                    raise MultipartError("Upload is too large")
                del self.buffer[: index + len(delimiter)]
                return total
            if self.eof:
                raise MultipartError("Unexpected end of file part")
            if len(self.buffer) > keep:
                data = bytes(self.buffer[:-keep])
                del self.buffer[:-keep]
                output.write(data)
                total += len(data)
                if total > limit:
                    raise MultipartError("Upload is too large")
            self._fill()


def _content_type_params(value: str) -> Message:
    message = Message()
    message["content-type"] = value
    return message


def _disposition_params(value: str) -> Message:
    message = Message()
    message["content-disposition"] = value
    return message


def _parameter(message: Message, name: str, header: str) -> str | None:
    value = message.get_param(name, header=header)
    if isinstance(value, tuple):
        value = collapse_rfc2231_value(value)
    return value


def _safe_filename(value: str) -> str:
    value = value.replace("\\", "/").rsplit("/", 1)[-1].replace("\x00", "")
    value = re.sub(r"[\r\n\t]", "_", value).strip()
    if not value or value in {".", ".."}:
        value = "photo"
    return value[:255]


def _unique_path(directory: Path, filename: str) -> Path:
    target = directory / filename
    counter = 1
    while target.exists():
        target = directory / f"{Path(filename).stem} ({counter}){Path(filename).suffix}"
        counter += 1
    return target


def _outgoing_name(value: str) -> str:
    if (
        not value
        or value in {".", ".."}
        or "/" in value
        or "\\" in value
        or "\x00" in value
        or value != _safe_filename(value)
    ):
        raise ValueError("Invalid outgoing file name")
    return value


class TransferServer(ThreadingHTTPServer):
    daemon_threads = True
    allow_reuse_address = True

    def __init__(
        self,
        address: tuple[str, int],
        backend: USBPhotoBackend,
        destination: Path,
        incoming: Path,
        token: str,
        static_directory: Path,
        outgoing: Path | None = None,
    ) -> None:
        self.backend = backend
        self.destination = destination
        self.incoming = incoming
        self.outgoing = outgoing or destination / "To iPhone"
        self.pending = self.outgoing / "Pending"
        self.sent = self.outgoing / "Sent"
        self.pending.mkdir(parents=True, exist_ok=True)
        self.sent.mkdir(parents=True, exist_ok=True)
        self.token = token
        self.static_directory = static_directory
        self.public_url: str | None = None
        super().__init__(address, TransferHandler)


class TransferHandler(BaseHTTPRequestHandler):
    server: TransferServer

    def log_message(self, format: str, *args: object) -> None:
        return

    @property
    def token(self) -> str:
        return self.server.token

    def _authorized(self, query: dict[str, list[str]]) -> bool:
        supplied = query.get("token", [""])[0]
        authorization = self.headers.get("Authorization", "")
        if authorization.startswith("Bearer "):
            supplied = authorization[7:]
        supplied = self.headers.get("X-Transfer-Token", supplied)
        return hmac.compare_digest(supplied, self.token)

    def _send_bytes(self, status: int, body: bytes, content_type: str) -> None:
        self.send_response(status)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        try:
            self.wfile.write(body)
        except (BrokenPipeError, ConnectionResetError):
            return

    def _send_file(self, path: Path) -> None:
        try:
            size = path.stat().st_size
            source = path.open("rb")
        except OSError:
            self._send_error_json(404, "File not found")
            return
        self.send_response(200)
        self.send_header(
            "Content-Type", mimetypes.guess_type(path.name)[0] or "application/octet-stream"
        )
        self.send_header("Content-Length", str(size))
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        try:
            with source:
                while True:
                    chunk = source.read(128 * 1024)
                    if not chunk:
                        break
                    self.wfile.write(chunk)
        except (BrokenPipeError, ConnectionResetError):
            return

    def _send_json(self, status: int, value: object) -> None:
        body = json.dumps(value, ensure_ascii=False).encode("utf-8")
        self._send_bytes(status, body, "application/json; charset=utf-8")

    def _send_error_json(self, status: int, message: str) -> None:
        self._send_json(status, {"error": message})

    def _static_file(self, relative: str) -> None:
        root = self.server.static_directory.resolve()
        candidate = (root / relative).resolve()
        try:
            candidate.relative_to(root)
        except ValueError:
            self._send_error_json(404, "Not found")
            return
        if not candidate.is_file():
            self._send_error_json(404, "Not found")
            return
        content_type = mimetypes.guess_type(candidate.name)[0] or "application/octet-stream"
        self._send_bytes(200, candidate.read_bytes(), content_type)

    def do_GET(self) -> None:
        parsed = urlparse(self.path)
        query = parse_qs(parsed.query)
        if parsed.path.startswith("/static/"):
            self._static_file(parsed.path.removeprefix("/static/"))
            return
        if not self._authorized(query):
            self._send_error_json(401, "Invalid transfer token")
            return
        if parsed.path == "/":
            self._static_file("index.html")
            return
        if parsed.path == "/iphone":
            self._static_file("iphone.html")
            return
        if parsed.path == "/api/status":
            self._send_json(
                200,
                {
                    "usb": self.server.backend.status(),
                    "destination": str(self.server.destination),
                    "incoming": str(self.server.incoming),
                    "outgoing": str(self.server.pending),
                    "iphone_server": self.server.public_url,
                },
            )
            return
        if parsed.path == "/api/outgoing":
            self._send_json(200, {"items": self._list_outgoing()})
            return
        if parsed.path == "/api/outgoing/content":
            self._outgoing_content(query)
            return
        if parsed.path == "/api/photos":
            try:
                photos = self.server.backend.list_photos()
            except (USBError, OSError) as exc:
                self._send_error_json(503, str(exc))
                return
            self._send_json(200, {"photos": [photo.as_dict() for photo in photos]})
            return
        self._send_error_json(404, "Not found")

    def do_POST(self) -> None:
        parsed = urlparse(self.path)
        query = parse_qs(parsed.query)
        if not self._authorized(query):
            self._send_error_json(401, "Invalid transfer token")
            return
        if parsed.path == "/api/import":
            self._import_photos()
            return
        if parsed.path == "/api/outgoing":
            self._upload_outgoing()
            return
        if parsed.path == "/api/outgoing/ack":
            self._ack_outgoing(query)
            return
        if parsed.path == "/upload":
            self._upload_photos()
            return
        self._send_error_json(404, "Not found")

    def _read_json(self) -> dict[str, object]:
        try:
            length = int(self.headers.get("Content-Length", "0"))
        except ValueError as exc:
            raise ValueError("Invalid Content-Length") from exc
        if length <= 0 or length > MAX_JSON_SIZE:
            raise ValueError("Invalid request size")
        value = json.loads(self.rfile.read(length).decode("utf-8"))
        if not isinstance(value, dict):
            raise ValueError("Expected a JSON object")
        return value

    def _import_photos(self) -> None:
        try:
            value = self._read_json()
            files = value.get("files")
            if not isinstance(files, list) or not files or not all(isinstance(item, str) for item in files):
                raise ValueError("Choose at least one photo")
            copied = self.server.backend.import_photos(files, self.server.destination)
        except (ValueError, USBError, OSError, json.JSONDecodeError) as exc:
            self._send_error_json(400, str(exc))
            return
        self._send_json(200, {"copied": copied})

    def _list_outgoing(self) -> list[dict[str, object]]:
        items: list[dict[str, object]] = []
        try:
            paths = list(self.server.pending.iterdir())
        except OSError:
            return items
        for path in paths:
            if path.is_symlink() or not path.is_file():
                continue
            try:
                stat = path.stat()
            except OSError:
                continue
            items.append({"name": path.name, "size": stat.st_size, "modified": stat.st_mtime})
        return sorted(items, key=lambda item: str(item["name"]))

    def _outgoing_path(self, query: dict[str, list[str]]) -> Path:
        name = _outgoing_name(query.get("name", [""])[0])
        path = self.server.pending / name
        if path.is_symlink() or not path.is_file():
            raise FileNotFoundError(name)
        return path

    def _outgoing_content(self, query: dict[str, list[str]]) -> None:
        try:
            path = self._outgoing_path(query)
        except FileNotFoundError:
            self._send_error_json(404, "Outgoing file not found")
            return
        except ValueError as exc:
            self._send_error_json(400, str(exc))
            return
        self._send_file(path)

    def _ack_outgoing(self, query: dict[str, list[str]]) -> None:
        try:
            name = _outgoing_name(query.get("name", [""])[0])
        except ValueError as exc:
            self._send_error_json(400, str(exc))
            return
        source = self.server.pending / name
        if not source.is_file() or source.is_symlink():
            if (self.server.sent / name).is_file():
                self._send_json(200, {"acknowledged": name})
                return
            self._send_error_json(404, "Outgoing file not found")
            return
        target = _unique_path(self.server.sent, name)
        try:
            os.replace(source, target)
        except OSError as exc:
            self._send_error_json(400, str(exc))
            return
        self._send_json(200, {"acknowledged": target.name})

    def _receive_multipart(self, field_name: str, directory: Path) -> list[str] | None:
        content_type = self.headers.get("Content-Type", "")
        params = _content_type_params(content_type)
        if params.get_content_type() != "multipart/form-data":
            self._send_error_json(400, "Expected multipart/form-data")
            return None
        boundary = _parameter(params, "boundary", "content-type")
        if not boundary:
            self._send_error_json(400, "Missing multipart boundary")
            return None
        try:
            length = int(self.headers.get("Content-Length", "-1"))
        except ValueError:
            length = -1
        if length < 0 or length > MAX_UPLOAD_SIZE:
            self._send_error_json(413, "Upload is too large")
            return None
        try:
            directory.mkdir(parents=True, exist_ok=True)
            return self._read_multipart(boundary.encode("utf-8"), length, field_name, directory)
        except (MultipartError, OSError, ValueError) as exc:
            self._send_error_json(400, str(exc))
            return None

    def _upload_photos(self) -> None:
        saved = self._receive_multipart("photos", self.server.incoming)
        if saved is None:
            return
        if not saved:
            self._send_error_json(400, "No photos were uploaded")
            return
        names = "".join(f"<li>{html.escape(name)}</li>" for name in saved)
        body = (
            "<!doctype html><html lang=\"en\"><meta charset=\"utf-8\">"
            "<meta name=\"viewport\" content=\"width=device-width,initial-scale=1\">"
            f"<body><h1>Upload complete</h1><p>{len(saved)} file(s) saved.</p>"
            f"<ul>{names}</ul></body></html>"
        ).encode("utf-8")
        self._send_bytes(200, body, "text/html; charset=utf-8")

    def _upload_outgoing(self) -> None:
        saved = self._receive_multipart("files", self.server.pending)
        if saved is None:
            return
        if not saved:
            self._send_error_json(400, "No files were added")
            return
        self._send_json(200, {"items": [{"name": name} for name in saved]})

    def _read_multipart(
        self, boundary: bytes, content_length: int, expected_field: str, directory: Path
    ) -> list[str]:
        reader = MultipartReader(self.rfile, boundary, content_length)
        first = reader.read_until(b"\r\n", 1024)
        if first != b"--" + boundary:
            raise MultipartError("Invalid multipart preamble")
        saved: list[str] = []
        temporary_paths: list[Path] = []
        try:
            while True:
                header_block = reader.read_until(b"\r\n\r\n", 64 * 1024)
                headers = Parser().parsestr(header_block.decode("utf-8", errors="replace"))
                disposition = headers.get("Content-Disposition", "")
                params = _disposition_params(disposition)
                field_name = _parameter(params, "name", "content-disposition")
                filename = _parameter(params, "filename", "content-disposition")
                if filename is None:
                    reader.copy_until(reader.delimiter, _DiscardWriter(), content_length)
                    ending = reader.read_until(b"\r\n", 1024, allow_eof=True)
                    if ending == b"--":
                        break
                    if ending != b"":
                        raise MultipartError("Invalid multipart delimiter")
                    continue
                if field_name != expected_field:
                    reader.copy_until(reader.delimiter, _DiscardWriter(), content_length)
                    ending = reader.read_until(b"\r\n", 1024, allow_eof=True)
                else:
                    descriptor, temporary_name = tempfile.mkstemp(prefix="upload-", dir=directory)
                    os.close(descriptor)
                    temporary = Path(temporary_name)
                    temporary_paths.append(temporary)
                    with temporary.open("wb") as output:
                        reader.copy_until(reader.delimiter, output, content_length)
                    ending = reader.read_until(b"\r\n", 1024, allow_eof=True)
                    if ending not in {b"", b"--"}:
                        raise MultipartError("Invalid multipart delimiter")
                    target = _unique_path(directory, _safe_filename(filename))
                    os.replace(temporary, target)
                    temporary_paths.remove(temporary)
                    saved.append(target.name)
                    if ending == b"--":
                        break
                    continue
                if ending == b"--":
                    break
        finally:
            for temporary in temporary_paths:
                temporary.unlink(missing_ok=True)
        return saved


class _DiscardWriter:
    def write(self, data: bytes) -> int:
        return len(data)


def create_server(
    host: str,
    port: int,
    backend: USBPhotoBackend,
    destination: Path,
    incoming: Path,
    token: str,
    static_directory: Path,
    outgoing: Path | None = None,
) -> TransferServer:
    return TransferServer(
        (host, port), backend, destination, incoming, token, static_directory, outgoing
    )
