from __future__ import annotations

import hashlib
import os
import tempfile
from contextlib import aclosing, nullcontext
from pathlib import Path
from typing import AsyncContextManager, AsyncIterator

import httpx

from src.services.feishu_client import FeishuClient
from src.services.file_writer import FileWriter
from src.services.path_sanitizer import sanitize_filename
from src.services.account_runtime import current_open_base_url


# Zero is an unobserved server timestamp, never the workstation clock. Only a
# publication verified by reading back its bytes carries this provenance.
PUBLISHED_FILE = "published-file:"


def _verification_chunks(response: httpx.Response) -> AsyncContextManager[AsyncIterator[bytes]]:
    # An oversize check may exit after one chunk. Own the unencoded transport iterator
    # so nested response generators do not outlive this check. The response itself
    # still belongs to the client's stream context. Encoded bodies require HTTPX decoding.
    if (
        isinstance(response, httpx.Response) and isinstance(response.stream, httpx.AsyncByteStream)
        and not response.is_stream_consumed and not response.is_closed
        and not response.headers.get("content-encoding")
    ):
        iterator = aiter(response.stream)
    else:
        iterator = response.aiter_bytes(chunk_size=64 * 1024)
    return aclosing(iterator) if hasattr(iterator, "aclose") else nullcontext(iterator)


class FileDownloader:
    def __init__(
        self,
        client: FeishuClient | None = None,
        writer: FileWriter | None = None,
        base_url: str | None = None,
    ) -> None:
        self._client = client or FeishuClient()
        self._writer = writer or FileWriter()
        self._base_url = (base_url or current_open_base_url()).rstrip("/")

    async def download(
        self,
        file_token: str,
        file_name: str,
        target_dir: Path,
        mtime: float,
    ) -> Path:
        url = f"{self._base_url}/open-apis/drive/v1/files/{file_token}/download"
        return await self._download_to_path(url, file_name, target_dir, mtime)

    async def download_version(
        self, file_token: str, version: str, target_dir: Path, file_name: str,
    ) -> Path:
        from urllib.parse import urlencode

        params = urlencode({"version": version})
        url = f"{self._base_url}/open-apis/drive/v1/files/{file_token}/download?{params}"
        return await self._download_to_path(url, file_name, target_dir, 0)

    async def download_exported_file(
        self,
        file_token: str,
        file_name: str,
        target_dir: Path,
        mtime: float,
    ) -> Path:
        url = (
            f"{self._base_url}/open-apis/drive/v1/export_tasks/file/{file_token}/download"
        )
        return await self._download_to_path(url, file_name, target_dir, mtime)

    async def matches_file(
        self, file_token: str, *, expected_hash: str, expected_size: int | None,
        expected_version: str | None = None,
    ) -> bool:
        """Verify binary content without writing files or buffering the response."""
        async def head_matches() -> bool:
            from src.services.file_versions import remote_history

            page = await remote_history(self._client, self._base_url, file_token)
            return bool(page.remote and not page.remote[0].deleted
                        and page.remote[0].version == expected_version)

        if expected_version and not await head_matches():
            return False
        url = f"{self._base_url}/open-apis/drive/v1/files/{file_token}/download"
        async with self._client.stream("GET", url) as response:
            if response.status_code != 200:
                raise RuntimeError(f"文件核验下载失败: HTTP {response.status_code}")
            hasher = hashlib.sha256()
            size = 0
            async with _verification_chunks(response) as chunks:
                async for chunk in chunks:
                    size += len(chunk)
                    if expected_size is not None and size > expected_size:
                        return False
                    hasher.update(chunk)
            if (expected_size is not None and size != expected_size) or hasher.hexdigest() != expected_hash:
                return False
        return not expected_version or await head_matches()

    async def _download_to_path(
        self,
        url: str,
        file_name: str,
        target_dir: Path,
        mtime: float,
    ) -> Path:
        stream = getattr(self._client, "stream", None)
        if callable(stream):
            target = target_dir / sanitize_filename(file_name)
            async with stream("GET", url) as response:
                if response.status_code != 200:
                    raise RuntimeError(f"文件下载失败: HTTP {response.status_code}")
                target_dir.mkdir(parents=True, exist_ok=True)
                fd, name = tempfile.mkstemp(dir=target_dir, prefix=".larksync-", suffix=".part")
                temp = Path(name)
                try:
                    with os.fdopen(fd, "wb") as output:
                        async with aclosing(response.aiter_bytes(chunk_size=128 * 1024)) as chunks:
                            async for chunk in chunks:
                                output.write(chunk)
                        if (response.headers.get("content-length") and not response.headers.get("content-encoding")
                                and output.tell() != int(response.headers["content-length"])):
                            raise OSError("文件下载不完整")
                    os.utime(temp, (mtime, mtime))
                    FileWriter._run_with_retry(target, lambda: os.replace(temp, target))
                    return target
                finally:
                    temp.unlink(missing_ok=True)
        # 兼容只提供 request 的旧客户端。
        response = await self._client.request("GET", url)
        if response.status_code >= 400:
            raise RuntimeError(f"文件下载失败: HTTP {response.status_code}")

        safe_name = sanitize_filename(file_name)
        target_path = target_dir / safe_name
        self._writer.write_bytes(target_path, response.content, mtime)
        return target_path

    async def close(self) -> None:
        await self._client.close()


__all__ = ["FileDownloader"]
