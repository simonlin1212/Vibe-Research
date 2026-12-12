"""Descriptor-based reads for authorized offline samples."""

from collections.abc import Iterator
from contextlib import contextmanager
import os
from pathlib import Path
import stat

from common import LocalInputError


def require_supported_platform() -> None:
    flags = ("O_DIRECTORY", "O_NOFOLLOW", "O_NONBLOCK")
    if (not all(hasattr(os, flag) for flag in flags)
            or os.open not in getattr(os, "supports_dir_fd", ())):
        raise LocalInputError("UNSUPPORTED_LOCAL_PLATFORM")


@contextmanager
def directory(path: Path | str, parent_fd: int | None = None) -> Iterator[int]:
    require_supported_platform()
    fd = os.open(path, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW, dir_fd=parent_fd)
    try:
        yield fd
    finally:
        os.close(fd)


def read_regular(parent_fd: int, name: str, limit: int) -> bytes:
    require_supported_platform()
    flags = os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK
    fd = os.open(name, flags, dir_fd=parent_fd)
    with os.fdopen(fd, "rb") as stream:
        info = os.fstat(fd)
        if not stat.S_ISREG(info.st_mode) or info.st_size > limit:
            raise ValueError("INVALID_LOCAL_FILE")
        data = stream.read(info.st_size + 1)
        if len(data) != info.st_size:
            raise ValueError("INVALID_LOCAL_FILE")
        return data


def unique_keys(pairs: list[tuple[str, object]]) -> dict[str, object]:
    obj: dict[str, object] = {}
    for key, value in pairs:
        if key in obj:
            raise ValueError("DUPLICATE_MANIFEST_KEY")
        obj[key] = value
    return obj
