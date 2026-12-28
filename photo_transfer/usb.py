from __future__ import annotations

import os
import shutil
import subprocess
import tempfile
import time
from dataclasses import dataclass
from pathlib import Path, PurePosixPath
from typing import Callable, Iterable


PHOTO_EXTENSIONS = {
    ".bmp",
    ".dng",
    ".heic",
    ".heif",
    ".jpeg",
    ".jpg",
    ".png",
    ".tif",
    ".tiff",
    ".webp",
}


class USBError(RuntimeError):
    pass


@dataclass(frozen=True)
class PhotoItem:
    relative_path: str
    name: str
    size: int
    modified: float

    def as_dict(self) -> dict[str, object]:
        return {
            "relative_path": self.relative_path,
            "name": self.name,
            "size": self.size,
            "modified": self.modified,
        }


class USBPhotoBackend:
    def __init__(
        self,
        mount_root: Path | None = None,
        ifuse_path: str = "ifuse",
        ideviceinfo_path: str = "ideviceinfo",
        runner: Callable[..., subprocess.CompletedProcess[str]] = subprocess.run,
    ) -> None:
        self.mount_root = mount_root
        self.ifuse_path = ifuse_path
        self.ideviceinfo_path = ideviceinfo_path
        self.runner = runner
        self._owned_mount: Path | None = None
        self._mounted = False

    @property
    def dcim_path(self) -> Path | None:
        root = self.mount_root or self._owned_mount
        if root is None:
            return None
        candidate = root / "DCIM"
        return candidate if candidate.is_dir() else None

    def status(self) -> dict[str, object]:
        if self.dcim_path is not None:
            return {
                "connected": True,
                "mounted": True,
                "mount_path": str(self.dcim_path.parent),
                "error": None,
            }
        if self.mount_root is not None:
            return {
                "connected": False,
                "mounted": False,
                "mount_path": str(self.mount_root),
                "error": "DCIM was not found in the supplied mount directory",
            }
        if not shutil.which(self.ifuse_path) or not shutil.which(self.ideviceinfo_path):
            return {
                "connected": False,
                "mounted": False,
                "mount_path": None,
                "error": "Install libimobiledevice utilities: ifuse and ideviceinfo are required",
            }
        try:
            result = self.runner(
                [self.ideviceinfo_path],
                capture_output=True,
                text=True,
                timeout=10,
                check=False,
            )
        except (OSError, subprocess.TimeoutExpired) as exc:
            return {
                "connected": False,
                "mounted": False,
                "mount_path": None,
                "error": f"Could not communicate with iPhone: {exc}",
            }
        if result.returncode != 0:
            detail = (result.stderr or result.stdout or "unknown error").strip()
            return {
                "connected": False,
                "mounted": False,
                "mount_path": None,
                "error": f"iPhone is not connected, paired, or trusted: {detail}",
            }
        return {
            "connected": True,
            "mounted": False,
            "mount_path": None,
            "error": "iPhone detected; open the photo list to mount it",
        }

    def _mount(self) -> Path:
        if self.dcim_path is not None:
            return self.dcim_path.parent
        if self.mount_root is not None:
            raise USBError(f"DCIM was not found in {self.mount_root}")
        if not shutil.which(self.ifuse_path) or not shutil.which(self.ideviceinfo_path):
            raise USBError("ifuse and ideviceinfo are required for USB access")
        try:
            result = self.runner(
                [self.ideviceinfo_path],
                capture_output=True,
                text=True,
                timeout=10,
                check=False,
            )
        except (OSError, subprocess.TimeoutExpired) as exc:
            raise USBError(f"Could not communicate with iPhone: {exc}") from exc
        if result.returncode != 0:
            detail = (result.stderr or result.stdout or "unknown error").strip()
            raise USBError(f"iPhone is not connected, paired, or trusted: {detail}")
        mount = Path(tempfile.mkdtemp(prefix="iphone-photo-transfer-"))
        try:
            mounted = self.runner(
                [self.ifuse_path, str(mount)],
                capture_output=True,
                text=True,
                timeout=30,
                check=False,
            )
            if mounted.returncode != 0:
                detail = (mounted.stderr or mounted.stdout or "unknown error").strip()
                raise USBError(f"Could not mount iPhone: {detail}")
            deadline = time.monotonic() + 15
            while time.monotonic() < deadline:
                if (mount / "DCIM").is_dir():
                    self._owned_mount = mount
                    self._mounted = True
                    return mount
                time.sleep(0.2)
            raise USBError("The iPhone mounted, but DCIM did not appear")
        except Exception:
            if os.path.ismount(mount):
                if self._unmount(mount):
                    self._remove_empty_mount(mount)
            else:
                self._remove_empty_mount(mount)
            raise

    def list_photos(self) -> list[PhotoItem]:
        dcim = self._mount() / "DCIM"
        photos: list[PhotoItem] = []
        for directory, dirnames, filenames in os.walk(dcim, followlinks=False):
            dirnames[:] = [name for name in dirnames if not name.startswith(".")]
            for filename in filenames:
                path = Path(directory) / filename
                if path.is_symlink() or path.suffix.lower() not in PHOTO_EXTENSIONS:
                    continue
                try:
                    stat = path.stat()
                    relative = path.relative_to(dcim).as_posix()
                except OSError:
                    continue
                photos.append(PhotoItem(relative, filename, stat.st_size, stat.st_mtime))
        return sorted(photos, key=lambda item: (item.modified, item.relative_path), reverse=True)

    def import_photos(
        self, relative_paths: Iterable[str], destination: Path
    ) -> list[dict[str, object]]:
        dcim = self._mount() / "DCIM"
        destination.mkdir(parents=True, exist_ok=True)
        copied: list[dict[str, object]] = []
        seen: set[Path] = set()
        for relative_path in relative_paths:
            source = self._source_path(dcim, relative_path)
            if source in seen:
                continue
            seen.add(source)
            if not source.is_file() or source.is_symlink():
                raise USBError(f"Photo is not a regular file: {relative_path}")
            target = self._unique_target(destination, source.name)
            shutil.copy2(source, target)
            copied.append(
                {
                    "source": relative_path,
                    "destination": str(target),
                    "size": target.stat().st_size,
                }
            )
        return copied

    @staticmethod
    def _source_path(dcim: Path, relative_path: str) -> Path:
        pure = PurePosixPath(relative_path)
        if pure.is_absolute() or not pure.parts or any(part in {"", ".", ".."} for part in pure.parts):
            raise USBError("Invalid photo path")
        source = dcim.joinpath(*pure.parts)
        try:
            source.resolve().relative_to(dcim.resolve())
        except ValueError as exc:
            raise USBError("Invalid photo path") from exc
        return source

    @staticmethod
    def _unique_target(destination: Path, filename: str) -> Path:
        safe_name = Path(filename).name
        if not safe_name or safe_name in {".", ".."}:
            safe_name = "photo"
        target = destination / safe_name
        counter = 1
        while target.exists():
            target = destination / f"{Path(safe_name).stem} ({counter}){Path(safe_name).suffix}"
            counter += 1
        return target

    @staticmethod
    def _remove_empty_mount(mount: Path) -> None:
        try:
            mount.rmdir()
        except OSError:
            pass

    @staticmethod
    def _unmount(mount: Path) -> bool:
        for command in ("fusermount3", "fusermount"):
            if not shutil.which(command):
                continue
            try:
                result = subprocess.run(
                    [command, "-u", str(mount)],
                    capture_output=True,
                    timeout=10,
                    check=False,
                )
            except (OSError, subprocess.TimeoutExpired):
                continue
            if result.returncode == 0:
                return True
        return False

    def close(self) -> None:
        if not self._mounted or self._owned_mount is None:
            return
        mount = self._owned_mount
        if not os.path.ismount(mount) or self._unmount(mount):
            self._remove_empty_mount(mount)
        self._owned_mount = None
        self._mounted = False

    def __enter__(self) -> USBPhotoBackend:
        return self

    def __exit__(self, *_: object) -> None:
        self.close()
