"""Download one file named by its address into the cache under a caller-given name."""

from __future__ import annotations

import hashlib
from typing import Final
from urllib.parse import urlparse

from lca_data_interface.cache import Downloaded, cache_dir, cached, fetch, host_of
from lca_data_interface.errors import ServiceError
from lca_data_interface.transport import new_session

ADDRESS_DIGITS: Final = 12
ADDRESS_SCHEMES: Final = ("http", "https")


def download_file(address: str, name: str, *, sha256: str | None = None) -> Downloaded:
    """Download the file at `address` into the cache under `name`, or answer the cached one.

    A stated `sha256` answers a cached file only at that digest and refuses a body at another.
    """
    call = f"GET {address}"
    if urlparse(address).scheme not in ADDRESS_SCHEMES:
        raise ServiceError(
            call,
            None,
            f"the address is not an http or https address: {address}",
        )
    digest = hashlib.sha256(address.encode("utf-8")).hexdigest()[:ADDRESS_DIGITS]
    directory = cache_dir() / "files" / host_of(address) / digest
    held = cached(directory)
    if held is not None and (sha256 is None or held.sha256 == sha256):
        return held
    return fetch(new_session(), address, directory, call=call, name=name, sha256=sha256)
