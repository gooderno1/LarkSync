from __future__ import annotations

import zlib
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from sqlalchemy.ext.asyncio import async_sessionmaker, AsyncSession

from src.db.models import SyncMapping
from src.db.session import get_session_maker
from src.services.feishu_client import FeishuClient
from src.services.file_hash import calculate_file_hash
from src.services.file_downloader import FileDownloader
from src.services.account_runtime import current_open_base_url
from src.core.account_context import current_account_id
from src.db.models import LEGACY_ACCOUNT_ID
from src.services.upload_limits import refusal_code, refusal_message


class FileUploadError(RuntimeError):
    pass


class UploadRejected(FileUploadError):
    """Only an explicit refusal before a successful create can release an intent."""

    def __init__(self, code: int) -> None:
        self.code = code
        super().__init__(refusal_message(code))


@dataclass
class UploadResult:
    file_token: str
    file_hash: str
    version: str | None = None


class FileUploader:
    def __init__(
        self,
        client: FeishuClient | None = None,
        base_url: str | None = None,
        simple_upload_limit: int = 20 * 1024 * 1024,
        session_maker: async_sessionmaker[AsyncSession] | None = None,
        before_commit: Callable[[], Awaitable[None]] | None = None,
    ) -> None:
        self._owns_client = client is None
        self._client = client or FeishuClient()
        self._base_url = (base_url or current_open_base_url()).rstrip("/")
        self._simple_upload_limit = simple_upload_limit
        self._session_maker = session_maker
        self._before_commit = before_commit

    async def close(self) -> None:
        if self._owns_client:
            await self._client.close()

    async def publish_snapshot(
        self, file_path: Path, parent_node: str, *, existing_token: str | None = None,
        expected_hash: str | None = None, expected_size: int | None = None,
        use_local: bool = False,
        remote_name: str | None = None,
        before_commit: Callable[[], Awaitable[None]] | None = None,
    ) -> UploadResult:
        """Publish immutable bytes. A name match never authorizes an overwrite."""
        if before_commit is not None:
            scoped=FileUploader(self._client,self._base_url,self._simple_upload_limit,self._session_maker,
                                before_commit=before_commit)
            return await scoped.publish_snapshot(file_path,parent_node,existing_token=existing_token,
                        expected_hash=expected_hash,expected_size=expected_size,use_local=use_local,
                        remote_name=remote_name)
        reader = FileDownloader(client=self._client, base_url=self._base_url)
        local_hash = calculate_file_hash(file_path)
        size = file_path.stat().st_size
        if existing_token and not use_local:
            if not expected_hash or not await reader.matches_file(
                existing_token, expected_hash=expected_hash, expected_size=expected_size,
            ):
                if await reader.matches_file(existing_token, expected_hash=local_hash, expected_size=size):
                    # The prior write may already have reached Drive.
                    return UploadResult(existing_token, local_hash)
                raise FileUploadError("云端内容已变化或缺少基线，未覆盖，需核对版本")
            if local_hash == expected_hash:
                # A mirror may be checked again during a Docx rebuild or after a failed publish.
                return UploadResult(existing_token, local_hash)
        result = await self.upload_file(file_path, parent_node, record_db=False, existing_token=existing_token,
                                       **({'remote_name':remote_name} if remote_name else {}))
        if existing_token and (result.file_token != existing_token or not result.version):
            raise FileUploadError("云端身份变化或缺少版本回执，需核对上传结果")
        if not await reader.matches_file(result.file_token, expected_hash=local_hash, expected_size=size):
            raise FileUploadError("上传后回读的文件字节不一致，未确认同步")
        return result

    async def upload_file(
        self,
        file_path: str | Path,
        parent_node: str,
        parent_type: str = "explorer",
        record_db: bool = True,
        existing_token: str | None = None,
        remote_name: str | None = None,
    ) -> UploadResult:
        path = Path(file_path)
        if not path.exists():
            raise FileUploadError(f"文件不存在: {path}")
        file_size = path.stat().st_size
        if file_size <= 0:
            raise FileUploadError("文件大小不能为空")

        if file_size <= self._simple_upload_limit:
            receipt = await self._upload_all(path, parent_node, parent_type, existing_token, remote_name)
        else:
            receipt = await self._upload_multipart(path, parent_node, parent_type, existing_token, remote_name)

        file_token = str(receipt["file_token"])
        version = receipt.get("version") or receipt.get("data_version")
        file_hash = calculate_file_hash(path)
        if record_db:
            await self._record_mapping(
                file_hash=file_hash,
                file_token=file_token,
                local_path=str(path),
                mtime=path.stat().st_mtime,
            )

        return UploadResult(file_token, file_hash, str(version) if version else None)

    async def _upload_all(
        self, path: Path, parent_node: str, parent_type: str, existing_token: str | None = None, remote_name: str | None = None
    ) -> dict[str, Any]:
        file_bytes = path.read_bytes()
        data = {
            "file_name": remote_name or path.name,
            "parent_type": parent_type,
            "parent_node": parent_node,
            "size": str(len(file_bytes)),
            "checksum": self._adler32(file_bytes),
        }
        if existing_token:
            data["file_token"] = existing_token
        files = {"file": (remote_name or path.name, file_bytes)}
        if self._before_commit:
            await self._before_commit()
        response = await self._request_json(
            "POST",
            f"{self._base_url}/open-apis/drive/v1/files/upload_all",
            data=data,
            files=files,
        )
        data = response.get("data")
        if not isinstance(data, dict) or not data.get("file_token"):
            raise FileUploadError("上传文件响应缺少 file_token")
        return data

    async def _upload_multipart(
        self, path: Path, parent_node: str, parent_type: str, existing_token: str | None = None, remote_name: str | None = None
    ) -> dict[str, Any]:
        prepare_payload = {
            "file_name": remote_name or path.name,
            "parent_type": parent_type,
            "parent_node": parent_node,
            "size": path.stat().st_size,
        }
        if existing_token:
            prepare_payload["file_token"] = existing_token
        if self._before_commit:
            await self._before_commit()
        prepare = await self._request_json(
            "POST",
            f"{self._base_url}/open-apis/drive/v1/files/upload_prepare",
            json=prepare_payload,
        )
        prepare_data = prepare.get("data")
        if not isinstance(prepare_data, dict):
            raise FileUploadError("预上传响应缺少 data")
        upload_id = prepare_data.get("upload_id")
        block_size = prepare_data.get("block_size")
        block_num = prepare_data.get("block_num")
        if not upload_id or not block_size or not block_num:
            raise FileUploadError("预上传响应缺少必要字段")

        with path.open("rb") as handle:
            seq = 0
            while True:
                chunk = handle.read(int(block_size))
                if not chunk:
                    break
                data = {
                    "upload_id": upload_id,
                    "seq": seq,
                    "size": len(chunk),
                    "checksum": self._adler32(chunk),
                }
                files = {"file": (remote_name or path.name, chunk)}
                await self._request_json(
                    "POST",
                    f"{self._base_url}/open-apis/drive/v1/files/upload_part",
                    data=data,
                    files=files,
                )
                seq += 1

        if seq != int(block_num):
            raise FileUploadError("分片数量不一致，未提交文件")
        finish_payload = {"upload_id": upload_id, "block_num": block_num}
        if self._before_commit:
            await self._before_commit()
        finish = await self._request_json(
            "POST",
            f"{self._base_url}/open-apis/drive/v1/files/upload_finish",
            json=finish_payload,
        )
        finish_data = finish.get("data")
        if not isinstance(finish_data, dict) or not finish_data.get("file_token"):
            raise FileUploadError("完成上传响应缺少 file_token")
        return finish_data

    async def _record_mapping(
        self, file_hash: str, file_token: str, local_path: str, mtime: float
    ) -> None:
        session_maker = self._session_maker or get_session_maker()
        async with session_maker() as session:
            account_id = current_account_id() or LEGACY_ACCOUNT_ID
            mapping = await session.get(SyncMapping, (account_id, file_hash))
            if mapping:
                mapping.feishu_token = file_token
                mapping.local_path = local_path
                mapping.last_sync_mtime = mtime
            else:
                session.add(
                    SyncMapping(
                        account_id=account_id,
                        file_hash=file_hash,
                        feishu_token=file_token,
                        local_path=local_path,
                        last_sync_mtime=mtime,
                        version=0,
                    )
                )
            await session.commit()

    async def _request_json(self, method: str, url: str, **kwargs) -> dict[str, Any]:
        if self._before_commit:
            kwargs["before_retry"] = self._before_commit
        response = await self._client.request_with_retry(method, url, **kwargs)
        if (
            method == "POST" and response.status_code == 400
            and url.endswith(("/files/upload_all", "/files/upload_prepare", "/files/upload_part"))
        ):
            code = refusal_code(response.text)
            if code is not None:
                raise UploadRejected(code)
        try:
            response.raise_for_status()
        except Exception as exc:
            raise FileUploadError(self._format_http_error(response)) from exc
        try:
            payload = response.json()
        except Exception as exc:
            raise FileUploadError(
                f"飞书 API 响应不是 JSON (http={response.status_code})"
            ) from exc
        if isinstance(payload, dict) and payload.get("code", 0) != 0:
            raise FileUploadError(self._format_api_error(payload, response))
        if not isinstance(payload, dict):
            raise FileUploadError("飞书 API 响应格式错误")
        return payload

    @staticmethod
    def _adler32(content: bytes) -> str:
        return str(zlib.adler32(content) & 0xFFFFFFFF)

    @staticmethod
    def _format_api_error(payload: dict[str, Any], response) -> str:
        message = str(payload.get("msg") or payload.get("message") or "飞书 API 返回错误")
        details: list[str] = []
        code = payload.get("code")
        if code is not None:
            details.append(f"code={code}")
        details.append(f"http={response.status_code}")
        request_id = (
            payload.get("request_id")
            or payload.get("log_id")
            or response.headers.get("X-Request-Id")
            or response.headers.get("X-Tt-Logid")
        )
        if request_id:
            details.append(f"request_id={request_id}")
        return f"{message} ({', '.join(details)})"

    @staticmethod
    def _format_http_error(response) -> str:
        snippet = response.text[:300].strip()
        if snippet:
            return f"上传文件请求失败 (http={response.status_code}): {snippet}"
        return f"上传文件请求失败 (http={response.status_code})"
