from __future__ import annotations

import argparse
import secrets
import socket
from pathlib import Path

from photo_transfer.server import create_server
from photo_transfer.usb import USBPhotoBackend


def local_address() -> str:
    connection = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    try:
        connection.connect(("192.0.2.1", 80))
        return connection.getsockname()[0]
    except OSError:
        return "127.0.0.1"
    finally:
        connection.close()


def default_destination() -> Path:
    return Path.home() / "Pictures" / "iPhone"


def main() -> None:
    parser = argparse.ArgumentParser(description="Transfer photos between an iPhone and this computer")
    parser.add_argument("--host", default="0.0.0.0")
    parser.add_argument("--port", type=int, default=0)
    parser.add_argument("--destination", type=Path, default=default_destination())
    parser.add_argument("--incoming", type=Path)
    parser.add_argument("--outgoing", type=Path)
    parser.add_argument("--migrate", action="store_true")
    parser.add_argument("--mount", type=Path)
    parser.add_argument("--open", action="store_true")
    args = parser.parse_args()
    destination = args.destination.expanduser().resolve()
    outgoing = (args.outgoing or destination / "To iPhone").expanduser().resolve()
    if args.migrate:
        incoming = outgoing / "Pending"
    else:
        incoming = (args.incoming or destination / "From iPhone").expanduser().resolve()
    token = secrets.token_urlsafe(24)
    mount = args.mount.expanduser().resolve() if args.mount else None
    backend = USBPhotoBackend(mount_root=mount)
    static_directory = Path(__file__).parent / "static"
    server = create_server(
        args.host,
        args.port,
        backend,
        destination,
        incoming,
        token,
        static_directory,
        outgoing=outgoing,
    )
    port = server.server_address[1]
    address = local_address()
    server.public_url = f"http://{address}:{port}"
    desktop_url = f"http://127.0.0.1:{port}/?token={token}"
    iphone_url = f"http://{address}:{port}/iphone?token={token}"
    print(f"Desktop: {desktop_url}")
    print(f"iPhone Safari:  {iphone_url}")
    print(f"iPhone companion server: {server.public_url}")
    print(f"iPhone companion token: {token}")
    print(f"Import destination: {destination}")
    print(f"Uploads destination: {incoming}")
    print(f"Outgoing queue: {outgoing / 'Pending'}")
    if args.migrate:
        print("Migration mode: iPhone X uploads go directly to the destination queue")
    if args.open:
        import webbrowser

        webbrowser.open(desktop_url)
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        server.server_close()
        backend.close()


if __name__ == "__main__":
    main()
