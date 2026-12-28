"""Downloading one file by its address into the cache under the name the caller gives."""

from __future__ import annotations

import gzip
import hashlib
from pathlib import Path

import pytest
import requests

from lca_data_interface import CommonsServer, download_file
from lca_data_interface.errors import ServiceError, ShortDownload, Stalled, UnexpectedFile
from tests.stub import Fault, StubServer

GITHUB_ADDRESS = (
    "https://raw.githubusercontent.com/FLCAC-admin/uslci-content/"
    "fda1f9603643ed1a0ec5815ddc96a71a7e8b92a6/downloads/"
    "uslci_v1.2026-09.0_olca2_7_1.zolca"
)
GITHUB_NAME = "uslci_v1.2026-09.0_olca2_7_1.zolca"


def test_a_file_with_no_content_disposition_lands_under_the_given_name(
    stub: StubServer, cache: Path
) -> None:
    """The address's host and digest name the directory; the caller's name names the file."""
    address = stub.base + "/f"
    stub.route("GET", "/f", 200, b"hello", {"Content-Length": "5"})
    got = download_file(address, "uslci.zolca")
    directory = cache / "files" / "127.0.0.1" / hashlib.sha256(address.encode()).hexdigest()[:12]
    assert got.path == directory / "uslci.zolca"
    assert got.path.read_bytes() == b"hello"
    assert (got.size, got.sha256) == (5, hashlib.sha256(b"hello").hexdigest())


def test_a_second_call_answers_the_cached_file_with_no_request(
    stub: StubServer, cache: Path
) -> None:
    """A cached file answers the address again without asking the server."""
    address = stub.base + "/f"
    stub.route("GET", "/f", 200, b"hello", {"Content-Length": "5"})
    first = download_file(address, "a.bin")
    served = len(stub.requests)
    assert download_file(address, "a.bin") == first
    assert len(stub.requests) == served


def test_cached_bytes_that_changed_are_downloaded_again(stub: StubServer, cache: Path) -> None:
    """A cache file whose bytes no longer match the recorded digest is fetched again."""
    address = stub.base + "/f"
    stub.route("GET", "/f", 200, b"hello", {"Content-Length": "5"})
    first = download_file(address, "a.bin")
    first.path.write_bytes(b"HELLO")
    second = download_file(address, "a.bin")
    assert len(stub.requests) == 2
    assert second == first
    assert first.path.read_bytes() == b"hello"


def test_a_short_body_leaves_nothing_and_the_next_whole_call_succeeds(
    stub: StubServer, cache: Path
) -> None:
    """A body shorter than its announced length raises `ShortDownload` and lands nothing."""
    address = stub.base + "/f"
    stub.route("GET", "/f", 200, b"hel", {"Content-Length": "5"})
    with pytest.raises(ShortDownload) as raised:
        download_file(address, "a.bin")
    assert (raised.value.expected, raised.value.received) == (5, 3)
    directory = cache / "files" / "127.0.0.1" / hashlib.sha256(address.encode()).hexdigest()[:12]
    assert not (directory / "a.bin").exists() and not (directory / "sha256.txt").exists()
    stub.route("GET", "/f", 200, b"hello", {"Content-Length": "5"})
    got = download_file(address, "a.bin")
    assert (got.path.read_bytes(), got.size) == (b"hello", 5)


def test_a_compressed_answer_lands_as_the_file_it_carries(stub: StubServer, cache: Path) -> None:
    """`Content-Length` counts the compressed bytes, and the file is the body they decode to."""
    body = b"x" * 100_000
    sent = gzip.compress(body)
    stub.route(
        "GET", "/f", 200, sent, {"Content-Encoding": "gzip", "Content-Length": str(len(sent))}
    )
    wanted = hashlib.sha256(body).hexdigest()
    got = download_file(stub.base + "/f", "a.bin", sha256=wanted)
    assert got.path.read_bytes() == body
    assert (got.size, got.sha256) == (100_000, wanted)


def test_a_compressed_answer_cut_short_counts_the_bytes_that_were_sent(
    stub: StubServer, cache: Path
) -> None:
    """A compressed body that stops short is a `ShortDownload` in the length's own bytes."""
    sent = gzip.compress(b"x" * 100_000)
    stub.route(
        "GET", "/f", 200, sent[:60], {"Content-Encoding": "gzip", "Content-Length": str(len(sent))}
    )
    with pytest.raises(ShortDownload) as raised:
        download_file(stub.base + "/f", "a.bin")
    assert (raised.value.expected, raised.value.received) == (len(sent), 60)
    assert not list(cache.rglob("a.bin"))


def test_an_answer_that_does_not_decode_names_its_encoding(stub: StubServer, cache: Path) -> None:
    """A whole body that is not what its `Content-Encoding` says is no short download."""
    stub.route("GET", "/f", 200, b"n" * 40, {"Content-Encoding": "gzip", "Content-Length": "40"})
    with pytest.raises(ServiceError) as raised:
        download_file(stub.base + "/f", "a.bin")
    assert raised.value.status == 200
    assert "content-encoding: gzip" in str(raised.value)


def test_a_chunked_answer_is_whole_whatever_length_it_announces(
    stub: StubServer, cache: Path
) -> None:
    """The chunks say where the body ends, and a `Content-Length` beside them says nothing."""
    stub.route(
        "GET",
        "/f",
        200,
        b"5\r\nhello\r\n0\r\n\r\n",
        {"Transfer-Encoding": "chunked", "Content-Length": "15"},
    )
    assert download_file(stub.base + "/f", "a.bin").path.read_bytes() == b"hello"


def test_a_connection_reset_within_a_body_is_a_short_download(
    stub: StubServer, cache: Path
) -> None:
    """A body the server cuts off names the length it announced, and lands nothing."""
    stub.route("GET", "/f", 200, b"hel", {"Content-Length": "5"}, fault="resets")
    with pytest.raises(ShortDownload) as raised:
        download_file(stub.base + "/f", "a.bin")
    assert raised.value.expected == 5
    assert isinstance(raised.value.__cause__, requests.RequestException)
    assert not list(cache.rglob("a.bin"))


@pytest.mark.parametrize("fault", ["silent", "stalls"])
def test_a_connection_that_goes_silent_is_given_up_and_the_next_call_succeeds(
    stub: StubServer,
    cache: Path,
    monkeypatch: pytest.MonkeyPatch,
    fault: Fault,
) -> None:
    """Silence before the answer or within its body ends the call, saying how long it waited."""
    monkeypatch.setattr("lca_data_interface.transport.READ_SECONDS", 0.2)
    address = stub.base + "/f"
    stub.route("GET", "/f", 200, b"hel", {"Content-Length": "5"}, fault=fault)
    with pytest.raises(Stalled) as raised:
        download_file(address, "a.bin")
    assert (raised.value.call, raised.value.seconds) == (f"GET {address}", 0.2)
    assert not list(cache.rglob("a.bin"))
    stub.route("GET", "/f", 200, b"hello", {"Content-Length": "5"})
    assert download_file(address, "a.bin").path.read_bytes() == b"hello"


def test_a_body_of_another_hash_is_refused_and_leaves_no_file(
    stub: StubServer, cache: Path
) -> None:
    """A stated hash refuses the body before it lands and removes the partial file."""
    address = stub.base + "/f"
    wanted = hashlib.sha256(b"hello").hexdigest()
    wrong = b"<html>proxy</html>"
    stub.route("GET", "/f", 200, wrong, {"Content-Length": str(len(wrong))})
    with pytest.raises(UnexpectedFile) as raised:
        download_file(address, "a.bin", sha256=wanted)
    assert raised.value.address == address
    assert raised.value.expected == wanted
    assert raised.value.received == hashlib.sha256(wrong).hexdigest()
    assert address in str(raised.value) and wanted in str(raised.value)
    directory = cache / "files" / "127.0.0.1" / hashlib.sha256(address.encode()).hexdigest()[:12]
    assert not (directory / "a.bin").exists()
    assert not (directory / "a.bin.part").exists()
    assert not (directory / "sha256.txt").exists()
    stub.route("GET", "/f", 200, b"hello", {"Content-Length": "5"})
    got = download_file(address, "a.bin", sha256=wanted)
    assert (got.path.read_bytes(), got.sha256) == (b"hello", wanted)


def test_a_cached_file_of_another_digest_than_stated_is_downloaded_again(
    stub: StubServer, cache: Path
) -> None:
    """A stated hash that differs from the cached digest sends the download again."""
    address = stub.base + "/f"
    stub.route("GET", "/f", 200, b"hello", {"Content-Length": "5"})
    first = download_file(address, "a.bin")
    stub.route("GET", "/f", 200, b"world", {"Content-Length": "5"})
    wanted = hashlib.sha256(b"world").hexdigest()
    second = download_file(address, "a.bin", sha256=wanted)
    assert len(stub.requests) == 2
    assert second != first and second.sha256 == wanted
    assert second.path.read_bytes() == b"world"


def test_a_cached_file_of_the_stated_digest_answers_with_no_request(
    stub: StubServer, cache: Path
) -> None:
    """A cached file matching the stated hash answers without asking the server again."""
    address = stub.base + "/f"
    wanted = hashlib.sha256(b"hello").hexdigest()
    stub.route("GET", "/f", 200, b"hello", {"Content-Length": "5"})
    first = download_file(address, "a.bin", sha256=wanted)
    served = len(stub.requests)
    assert download_file(address, "a.bin", sha256=wanted) == first
    assert len(stub.requests) == served


def test_a_missing_file_is_a_service_error_naming_the_address_and_status(
    stub: StubServer, cache: Path
) -> None:
    """A 404 names the address and the status it answered."""
    address = stub.base + "/absent"
    with pytest.raises(ServiceError) as raised:
        download_file(address, "a.bin")
    assert (raised.value.call, raised.value.status) == (f"GET {address}", 404)
    assert address in str(raised.value)


def test_a_redirect_is_followed(stub: StubServer, cache: Path) -> None:
    """A 302 with a `Location` sends the download to the target it names."""
    stub.route("GET", "/old", 302, b"", {"Location": "/new", "Content-Length": "0"})
    stub.route("GET", "/new", 200, b"payload", {"Content-Length": "7"})
    got = download_file(stub.base + "/old", "a.bin")
    assert got.path.read_bytes() == b"payload"
    assert [request.path for request in stub.requests] == ["/old", "/new"]


def test_two_addresses_ending_in_one_name_are_kept_apart(stub: StubServer, cache: Path) -> None:
    """The directory belongs to the whole address, not to the file name."""
    stub.route("GET", "/one/same", 200, b"one", {"Content-Length": "3"})
    stub.route("GET", "/two/same", 200, b"two", {"Content-Length": "3"})
    first = download_file(stub.base + "/one/same", "same.bin")
    second = download_file(stub.base + "/two/same", "same.bin")
    assert first.path != second.path
    assert (first.path.read_bytes(), second.path.read_bytes()) == (b"one", b"two")


def test_a_name_with_a_slash_and_an_empty_name_are_refused(stub: StubServer, cache: Path) -> None:
    """A given name that is not a plain file name is refused as a served one is."""
    address = stub.base + "/f"
    stub.route("GET", "/f", 200, b"hello", {"Content-Length": "5"})
    for bad in ("a/b.bin", "../b.bin", ""):
        with pytest.raises(ServiceError) as raised:
            download_file(address, bad)
        assert raised.value.call == f"GET {address}"


def test_an_address_of_another_scheme_is_refused_before_a_request(
    stub: StubServer, cache: Path
) -> None:
    """An address that is not http or https, or names no host, is refused unasked."""
    for address in (stub.base.replace("http://", "ftp://") + "/f", "https:///f"):
        with pytest.raises(ServiceError) as raised:
            download_file(address, "a.bin")
        assert raised.value.call == f"GET {address}"
    assert stub.requests == []


def test_the_longest_address_path_is_no_longer_than_a_commons_commit_path(
    stub: StubServer, cache: Path
) -> None:
    """The address-keyed cache path stays within the Commons path's length."""
    group = "National_Renewable_Energy_Laboratory"
    name = "USLCI_Database_Public"
    commit = "f0f90ef2f056be6e1686df0858a57b66ecfa2a62"
    token = f"repository_{group}@{name}@{commit}"
    served = f"{group}-{name}.zip"
    stub.route(
        "GET",
        f"/ws/public/download/json/prepare/{group}/{name}?commitId={commit}",
        200,
        token.encode(),
    )
    stub.route(
        "GET",
        f"/ws/public/download/json/{token}",
        200,
        b"PK-commons",
        {
            "Content-Length": "10",
            "Content-Disposition": f"attachment; filename={served}",
        },
    )
    commons = CommonsServer(stub.base).download(group, name, commit)
    directory = (
        cache
        / "files"
        / "raw.githubusercontent.com"
        / hashlib.sha256(GITHUB_ADDRESS.encode()).hexdigest()[:12]
    )
    directory.mkdir(parents=True)
    (directory / GITHUB_NAME).write_bytes(b"cached")
    digest = hashlib.sha256(b"cached").hexdigest()
    (directory / "sha256.txt").write_text(f"{digest}  {GITHUB_NAME}\n", encoding="utf-8")
    got = download_file(GITHUB_ADDRESS, GITHUB_NAME)
    assert len(str(got.path)) <= len(str(commons.path))
