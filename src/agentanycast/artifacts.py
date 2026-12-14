"""Retrieve a verified artifact from an explicitly configured HTTP origin."""

from __future__ import annotations

import asyncio
import hashlib
import re
from pathlib import Path
from tempfile import NamedTemporaryFile

import httpx

from agentanycast.exceptions import AgentAnycastError


class ArtifactDownloadError(AgentAnycastError):
    """The artifact could not be retrieved intact from the configured service."""


async def download_artifact(
    client: httpx.AsyncClient,
    reference: str,
    destination: str | Path,
    *,
    size: int,
    sha256: str,
    chunk_size: int = 32 * 1024,
    attempts: int = 5,
    overwrite: bool = True,
) -> Path:
    """Download a nonempty, ranged artifact and publish it after SHA-256 verification.

    Set overwrite=False for atomic create-only publication on a hard-link filesystem.
    Set the client's base URL to the authorized artifact service. The reference
    can be relative or absolute on that origin. This helper never follows
    redirects, and only retries individual GET ranges after a transport or
    gateway error. Use the byte length and hash supplied by the task owner.
    """
    if size < 1 or chunk_size < 1 or attempts < 1 or not re.fullmatch(r"[a-fA-F0-9]{64}", sha256):
        raise ValueError("a positive size, chunk size, attempt count, and SHA-256 are required")
    origin = client.base_url
    url = origin.join(reference)
    if (
        origin.scheme not in {"http", "https"}
        or not origin.host
        or (url.scheme, url.host, url.port) != (origin.scheme, origin.host, origin.port)
        or url.userinfo
        or url.fragment
    ):
        raise ArtifactDownloadError("artifact URL is outside the configured HTTP origin")

    target = Path(destination)
    digest = hashlib.sha256()
    etag: str | None = None
    temporary: Path | None = None
    try:
        with NamedTemporaryFile(
            mode="wb", dir=target.parent, prefix=f".{target.name}.", suffix=".part", delete=False
        ) as output:
            temporary = Path(output.name)
            for start in range(0, size, chunk_size):
                end = min(start + chunk_size, size) - 1
                data, etag = await _read_range(client, url, start, end, size, etag, attempts)
                output.write(data)
                digest.update(data)
        if digest.hexdigest() != sha256.lower():
            raise ArtifactDownloadError("artifact SHA-256 mismatch")
        if overwrite:
            temporary.replace(target)
        else:
            # A concurrent creator must win, even between the final hash and publication.
            target.hardlink_to(temporary)
        return target
    finally:
        if temporary is not None:
            temporary.unlink(missing_ok=True)


async def _read_range(
    client: httpx.AsyncClient,
    url: httpx.URL,
    start: int,
    end: int,
    size: int,
    etag: str | None,
    attempts: int,
) -> tuple[bytes, str | None]:
    expected = f"bytes {start}-{end}/{size}"
    length = end - start + 1
    headers = {"Range": f"bytes={start}-{end}", "Accept-Encoding": "identity"}
    if etag is not None:
        headers["If-Match"] = etag
    for attempt in range(attempts):
        try:
            async with client.stream(
                "GET", url, headers=headers, follow_redirects=False
            ) as response:
                response.raise_for_status()
                if (
                    response.status_code != 206
                    or response.headers.get("Content-Range", "").lower() != expected
                    or response.headers.get("Content-Encoding", "identity").lower() != "identity"
                ):
                    raise ArtifactDownloadError(
                        "artifact service did not return the requested bytes"
                    )
                tag = response.headers.get("ETag")
                if etag is not None and tag != etag:
                    raise ArtifactDownloadError("artifact changed during download")
                # Retrying a failed range cannot leave any of its partial bytes
                # in the output. A complete range is committed to the file once.
                data = bytearray()
                async for block in response.aiter_raw():
                    if len(data) + len(block) > length:
                        raise ArtifactDownloadError("artifact range exceeds the requested length")
                    data.extend(block)
                if len(data) != length:
                    raise httpx.ReadError("artifact range ended before the requested length")
                strong_tag = tag if tag and tag.startswith('"') and tag.endswith('"') else None
                return bytes(data), strong_tag
        except httpx.HTTPStatusError as exc:
            if exc.response.status_code not in {502, 503, 504}:
                raise ArtifactDownloadError(
                    f"artifact service returned HTTP {exc.response.status_code}"
                ) from exc
            last_error: Exception = exc
        except (httpx.NetworkError, httpx.TimeoutException, httpx.RemoteProtocolError) as exc:
            last_error = exc
        if attempt + 1 < attempts:
            await asyncio.sleep(min(0.25 * 2 ** min(attempt, 2), 1))
    raise ArtifactDownloadError(f"could not retrieve artifact range {start}-{end}") from last_error
