from pathlib import Path
from contextlib import asynccontextmanager
import hashlib

import httpx
import pytest

from src.services.file_downloader import FileDownloader


class FakeClient:
    def __init__(self, response: httpx.Response) -> None:
        self._response = response
        self.requests: list[tuple[str, str, dict]] = []

    async def request(self, method: str, url: str, **kwargs):
        self.requests.append((method, url, kwargs))
        return self._response

    async def close(self) -> None:
        return None


@pytest.mark.asyncio
async def test_download_file_writes_bytes_and_mtime(tmp_path: Path) -> None:
    response = httpx.Response(200, content=b"binary")
    client = FakeClient(response)
    downloader = FileDownloader(client=client)

    target = await downloader.download(
        file_token="file-token",
        file_name="demo.pdf",
        target_dir=tmp_path,
        mtime=1700000000.0,
    )

    assert target.read_bytes() == b"binary"
    assert abs(target.stat().st_mtime - 1700000000.0) < 1.0


@pytest.mark.asyncio
async def test_download_exported_file_writes_bytes_and_mtime(tmp_path: Path) -> None:
    response = httpx.Response(200, content=b"exported")
    client = FakeClient(response)
    downloader = FileDownloader(client=client)

    target = await downloader.download_exported_file(
        file_token="export-token",
        file_name="report.xlsx",
        target_dir=tmp_path,
        mtime=1700001234.0,
    )

    assert target.read_bytes() == b"exported"
    assert abs(target.stat().st_mtime - 1700001234.0) < 1.0


class StreamingClient:
    def __init__(self, body: bytes, status=200):
        self.response = httpx.Response(status, content=body)
        self.closed = False

    @asynccontextmanager
    async def stream(self, method, url):
        try:
            yield self.response
        finally:
            await self.response.aclose()
            self.closed = True


@pytest.mark.asyncio
@pytest.mark.parametrize("body", [b"same", b"diff", b"short", b"much longer content"])
async def test_matches_file_requires_exact_size_and_hash(body):
    client = StreamingClient(body)
    downloader = FileDownloader(client=client)
    assert await downloader.matches_file(
        "word-token", expected_hash=hashlib.sha256(b"same").hexdigest(), expected_size=4,
    ) is (body == b"same")
    assert client.closed


@pytest.mark.asyncio
async def test_matches_file_does_not_treat_error_response_as_content():
    client = StreamingClient(b"denied", status=403)
    downloader = FileDownloader(client=client)
    with pytest.raises(RuntimeError, match="403"):
        await downloader.matches_file("word-token", expected_hash="hash", expected_size=6)
    assert client.closed


@pytest.mark.asyncio
async def test_matches_file_stops_reading_oversized_remote_content():
    class LargeStream(httpx.AsyncByteStream):
        def __init__(self):
            self.chunks_read = 0
            self.closed = False
            self.iterator_closed = False

        async def __aiter__(self):
            try:
                for _ in range(100):
                    self.chunks_read += 1
                    yield b"x" * (64 * 1024)
            finally:
                self.iterator_closed = True

        async def aclose(self):
            self.closed = True

    stream = LargeStream()
    client = StreamingClient(b"")
    client.response = httpx.Response(200, stream=stream)
    downloader = FileDownloader(client=client)
    assert not await downloader.matches_file("token", expected_hash="hash", expected_size=18_770)
    assert stream.chunks_read == 1
    assert stream.closed
    assert stream.iterator_closed


@pytest.mark.asyncio
@pytest.mark.parametrize("encoding", [None, "gzip"])
async def test_stream_verification_uses_file_bytes_not_encoded_response(encoding):
    import gzip

    original = b"content" * 20000
    wire = gzip.compress(original) if encoding else original

    class Bytes(httpx.AsyncByteStream):
        async def __aiter__(self):
            yield wire[:5]
            yield wire[5:]

    client = StreamingClient(b"")
    headers = {"content-length": str(len(wire))}
    if encoding:
        headers["content-encoding"] = encoding
    client.response = httpx.Response(200, headers=headers, stream=Bytes())
    assert await FileDownloader(client=client).matches_file(
        "file", expected_hash=hashlib.sha256(original).hexdigest(), expected_size=len(original),
    )
    assert client.closed

@pytest.mark.asyncio
@pytest.mark.parametrize(("versions","expected"),[(["3","3"],True),(["4"],False),(["3","4"],False),([None],False)])
async def test_recheck_current_upload_version_around_stream(versions,expected):
    from unittest.mock import AsyncMock

    client = StreamingClient(b"same")
    client.request_with_retry=AsyncMock(side_effect=[
        httpx.Response(200,json={"code":0,"data":{"items":[{"version":v,"edit_time":"1700000000","type":1}]}})
        for v in versions
    ])
    reader=FileDownloader(client=client)
    assert await reader.matches_file("asset",expected_version="3",expected_size=4,expected_hash=hashlib.sha256(b"same").hexdigest()) is expected
    assert client.request_with_retry.await_count == len(versions)
    assert client.closed == (len(versions)==2)
