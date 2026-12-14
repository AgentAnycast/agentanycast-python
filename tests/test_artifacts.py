from __future__ import annotations

import hashlib
from collections.abc import AsyncIterator
from pathlib import Path

import httpx
import pytest

from agentanycast.artifacts import ArtifactDownloadError, download_artifact


class ResponseBytes(httpx.AsyncByteStream):
    def __init__(self, data: bytes, *, interrupted: bool = False) -> None:
        self.data = data
        self.interrupted = interrupted

    async def __aiter__(self) -> AsyncIterator[bytes]:
        yield self.data
        if self.interrupted:
            raise httpx.RemoteProtocolError("circuit closed mid-range")


async def test_download_replays_only_interrupted_range(tmp_path: Path) -> None:
    ranges: list[str] = []

    def service(request: httpx.Request) -> httpx.Response:
        span = request.headers["Range"]
        ranges.append(span)
        if span == "bytes=0-3":
            return httpx.Response(
                206,
                headers={"Content-Range": "bytes 0-3/8", "ETag": '"v1"'},
                stream=ResponseBytes(b"abcd"),
            )
        assert span == "bytes=4-7"
        assert request.headers["If-Match"] == '"v1"'
        interrupted = len(ranges) == 2
        return httpx.Response(
            206,
            headers={"Content-Range": "bytes 4-7/8", "ETag": '"v1"'},
            stream=ResponseBytes(b"ef" if interrupted else b"efgh", interrupted=interrupted),
        )

    target = tmp_path / "result"
    async with httpx.AsyncClient(
        base_url="http://127.0.0.1:9000", transport=httpx.MockTransport(service)
    ) as client:
        await download_artifact(
            client,
            "/artifact",
            target,
            size=8,
            sha256=hashlib.sha256(b"abcdefgh").hexdigest(),
            chunk_size=4,
            attempts=2,
        )
    assert ranges == ["bytes=0-3", "bytes=4-7", "bytes=4-7"]
    assert target.read_bytes() == b"abcdefgh"
    assert list(tmp_path.iterdir()) == [target]


@pytest.mark.parametrize("failure", ["range", "digest", "redirect", "forbidden"])
async def test_bad_artifacts_never_replace_a_verified_file(tmp_path: Path, failure: str) -> None:
    target = tmp_path / "result"
    target.write_bytes(b"previous")
    calls: list[str] = []

    def service(request: httpx.Request) -> httpx.Response:
        calls.append(str(request.url))
        if failure == "redirect":
            return httpx.Response(302, headers={"Location": "https://example.invalid/result"})
        if failure == "forbidden":
            return httpx.Response(403)
        content_range = "bytes 1-3/4" if failure == "range" else "bytes 0-3/4"
        return httpx.Response(
            206, headers={"Content-Range": content_range}, stream=ResponseBytes(b"bad!")
        )

    async with httpx.AsyncClient(
        base_url="http://127.0.0.1:9000",
        follow_redirects=True,
        headers={"Authorization": "Bearer test-token"},
        transport=httpx.MockTransport(service),
    ) as client:
        with pytest.raises(ArtifactDownloadError, match="outside the configured"):
            await download_artifact(
                client, "//example.invalid/result", target, size=4, sha256="0" * 64
            )
        with pytest.raises(ArtifactDownloadError):
            await download_artifact(
                client, "/artifact", target, size=4, sha256=hashlib.sha256(b"good").hexdigest()
            )
    assert calls == ["http://127.0.0.1:9000/artifact"]
    assert target.read_bytes() == b"previous"
    assert list(tmp_path.iterdir()) == [target]


async def test_create_only_publication_preserves_a_concurrent_file(tmp_path: Path) -> None:
    output = tmp_path / "result"

    def service(request: httpx.Request) -> httpx.Response:
        output.write_bytes(b"other writer")
        return httpx.Response(
            206, headers={"Content-Range": "bytes 0-3/4"}, stream=ResponseBytes(b"data")
        )

    async with httpx.AsyncClient(
        base_url="http://127.0.0.1:9000", transport=httpx.MockTransport(service)
    ) as client:
        with pytest.raises(FileExistsError):
            await download_artifact(
                client,
                "/artifact",
                output,
                size=4,
                sha256=hashlib.sha256(b"data").hexdigest(),
                overwrite=False,
            )
    assert output.read_bytes() == b"other writer"
    assert list(tmp_path.iterdir()) == [output]
