"""Where files live, the `.part`-then-rename download with its hash, and the cache hit."""

from __future__ import annotations

import hashlib
import os
import sys
from dataclasses import dataclass
from pathlib import Path
from typing import Final
from urllib.parse import urlparse

import platformdirs
import requests

from lca_data_interface.errors import (
    CacheUnwritable,
    LcaDataInterfaceError,
    MissingField,
    ServiceError,
    ShortDownload,
    Stalled,
    UnexpectedFile,
)
from lca_data_interface.transport import broken, ensure_ok, send

CHUNK_SIZE: Final = 1024 * 1024
DIGEST_NAME: Final = "sha256.txt"
DIGEST_SEPARATOR: Final = "  "


@dataclass(frozen=True)
class Downloaded:
    """A file in the cache, with the size and digest of the bytes it held when it landed."""

    path: Path
    size: int
    sha256: str


def cache_dir() -> Path:
    """The cache root: the directory `LCA_DATA_INTERFACE_CACHE` names, or the user cache."""
    named = os.environ.get("LCA_DATA_INTERFACE_CACHE")
    return (
        Path(named)
        if named
        else Path(platformdirs.user_cache_dir("lca-data-interface", appauthor=False))
    )


def extended(path: str) -> str:
    """A Windows path in its extended-length form, which the 260-character limit does not bind."""
    if path.startswith("\\\\?\\"):
        return path
    if path.startswith("\\\\"):
        return "\\\\?\\UNC\\" + path[2:]
    return "\\\\?\\" + path


def on_disk(path: Path, *, platform: str = sys.platform) -> Path:
    """The path the cache opens: on Windows in its extended-length form, elsewhere as it is."""
    return Path(extended(str(path.absolute()))) if platform == "win32" else path


def host_of(address: str) -> str:
    """The host an address names, which names its directory in the cache."""
    host = urlparse(address).hostname
    if host is None:
        raise ServiceError(f"GET {address}", None, f"the address names no host: {address}")
    return host


def cached(directory: Path) -> Downloaded | None:
    """The file `sha256.txt` names, when its bytes hash to the digest written there."""
    folder = on_disk(directory)
    digest_file = folder / DIGEST_NAME
    if not digest_file.is_file():
        return None
    digest, _, recorded = digest_file.read_text(encoding="utf-8").partition(DIGEST_SEPARATOR)
    path = folder / recorded.strip()
    if not path.is_file():
        return None
    size = path.stat().st_size
    read = _digest(path)
    return Downloaded(path, size, read) if read == digest else None


def fetch(
    session: requests.Session,
    url: str,
    directory: Path,
    *,
    call: str,
    name: str | None = None,
    sha256: str | None = None,
) -> Downloaded:
    """Stream the body into `directory` under `name` or its served name, then record its digest.

    The length is compared here against the `Content-Length` the response announces, so a body
    that stops short is reported with the bytes it reached rather than by urllib3. Both count the
    bytes the server sent, which a compressed answer decodes to more of. A stated `sha256` is
    compared with the digest of the body before it takes its final name.
    """
    response = send(session, "GET", url, call=call, stream=True)
    ensure_ok(response, call=call)
    name = _served_name(response, call=call, name=name)
    announced = _announced(response)
    response.raw.enforce_content_length = False
    folder = on_disk(directory)
    part = folder / f"{name}.part"
    digest = hashlib.sha256()
    received = 0
    try:
        folder.mkdir(parents=True, exist_ok=True)
        with part.open("wb") as written:
            try:
                for chunk in response.iter_content(chunk_size=CHUNK_SIZE):
                    written.write(chunk)
                    digest.update(chunk)
                    received += len(chunk)
            except requests.RequestException as error:
                raise _interrupted(response, name, announced, error, call=call) from error
        if announced is not None and response.raw.tell() != announced:
            raise ShortDownload(name, announced, response.raw.tell())
        digest_hex = digest.hexdigest()
        if sha256 is not None and digest_hex != sha256:
            part.unlink()
            raise UnexpectedFile(url, sha256, digest_hex)
        path = folder / name
        part.replace(path)
        (folder / DIGEST_NAME).write_text(
            f"{digest_hex}{DIGEST_SEPARATOR}{name}\n", encoding="utf-8"
        )
    except OSError as error:
        unwritable = str(directory / f"{name}.part")
        raise CacheUnwritable(unwritable, len(unwritable), str(error)) from error
    return Downloaded(path, received, digest_hex)


def _digest(path: Path) -> str:
    """The hex SHA-256 of a file's bytes."""
    digest = hashlib.sha256()
    with path.open("rb") as read:
        for chunk in iter(lambda: read.read(CHUNK_SIZE), b""):
            digest.update(chunk)
    return digest.hexdigest()


def _served_name(response: requests.Response, *, call: str, name: str | None = None) -> str:
    """The given `name` or the one `Content-Disposition` serves, refused unless plain."""
    if name is not None:
        return _plain_name(
            name,
            call=call,
            status=response.status_code,
            subject="the given name is not a plain file name",
        )
    header = response.headers.get("Content-Disposition")
    if header is None:
        raise MissingField(call, "Content-Disposition")
    _, _, parameter = header.partition("filename=")
    return _plain_name(
        parameter.strip().strip('"'),
        call=call,
        status=response.status_code,
        subject=f"Content-Disposition serves no file name this cache can hold ({header})",
    )


def _plain_name(name: str, *, call: str, status: int, subject: str) -> str:
    """`name` when it is one plain file name, else a `ServiceError` naming `subject`."""
    if not name or Path(name).name != name:
        raise ServiceError(call, status, f"{subject}: {name}")
    return name


def _announced(response: requests.Response) -> int | None:
    """The bytes the response says its body sends, or `None` when its chunks say where it ends."""
    length = response.headers.get("Content-Length")
    return None if length is None or response.raw.chunked else int(length)


def _interrupted(
    response: requests.Response,
    name: str,
    announced: int | None,
    error: requests.RequestException,
    *,
    call: str,
) -> LcaDataInterfaceError:
    """The error for a body that broke off: `ShortDownload` when it ended before its announced
    length, else what `broken` names."""
    if isinstance(error, requests.exceptions.ContentDecodingError):
        return ServiceError(call, response.status_code, str(error))
    failure = broken(error, call=call)
    if announced is None or isinstance(failure, Stalled):
        return failure
    return ShortDownload(name, announced, response.raw.tell())
