from __future__ import annotations

import asyncio
from collections.abc import Callable, Awaitable
from dataclasses import dataclass
from urllib.parse import quote
from typing import Any

from src.services.feishu_client import FeishuClient
from src.services.account_runtime import current_open_base_url


class ImportTaskError(RuntimeError):
    pass


@dataclass
class ImportTaskCreateResult:
    ticket: str


class ImportTaskService:
    def __init__(
        self,
        client: FeishuClient | None = None,
        base_url: str | None = None,
    ) -> None:
        self._client = client or FeishuClient()
        self._base_url = (base_url or current_open_base_url()).rstrip("/")

    async def create_import_task(
        self,
        *,
        file_extension: str,
        file_token: str,
        mount_key: str,
        file_name: str | None = None,
        doc_type: str = "docx",
        mount_type: int = 1,
        before_retry: Callable[[], Awaitable[None]] | None = None,
    ) -> ImportTaskCreateResult:
        extension = file_extension.strip().lstrip(".")
        if not extension:
            raise ImportTaskError("文件扩展名不能为空")
        if not file_token:
            raise ImportTaskError("file_token 不能为空")
        if not mount_key:
            raise ImportTaskError("mount_key 不能为空")

        payload: dict[str, Any] = {
            "file_extension": extension,
            "file_token": file_token,
            "type": doc_type,
            "point": {
                "mount_type": mount_type,
                "mount_key": mount_key,
            },
        }
        if file_name:
            payload["file_name"] = file_name

        response = await self._request_json(
            "POST",
            f"{self._base_url}/open-apis/drive/v1/import_tasks",
            json=payload,
            **({"before_retry": before_retry} if before_retry else {}),
        )
        data = response.get("data")
        if not isinstance(data, dict) or not data.get("ticket"):
            raise ImportTaskError("创建导入任务响应缺少 ticket")
        return ImportTaskCreateResult(ticket=str(data["ticket"]))

    async def wait_for_result(
        self, ticket: str, *, attempts: int = 60, interval: float = 2.0,
    ) -> str:
        """Never discover the output by title. A successful job can still be truncated."""
        if not ticket or not ticket.strip():
            raise ImportTaskError("导入缺少任务回执")
        url = f"{self._base_url}/open-apis/drive/v1/import_tasks/{quote(ticket, safe='')}"
        for attempt in range(attempts):
            response = await self._request_json("GET", url)
            data = response.get("data")
            result = data.get("result") if isinstance(data, dict) else None
            if not isinstance(result, dict) or type(result.get("job_status")) is not int:
                raise ImportTaskError("导入结果缺少状态")
            status = result["job_status"]
            if status == 0:
                if result.get("extra"):
                    raise ImportTaskError("导入存在截断或资产缺失提示，保留原件，请核对协作副本")
                token = result.get("token")
                if not isinstance(token, str) or not token.strip():
                    raise ImportTaskError("导入结果缺少目标文档")
                return token
            if status not in (1, 2):
                raise ImportTaskError(f"文档导入失败（状态 {status}）")
            if attempt + 1 < attempts:
                await asyncio.sleep(interval)
        raise ImportTaskError("导入结果待确认，请核对云端任务后再操作")

    async def _request_json(self, method: str, url: str, **kwargs) -> dict[str, Any]:
        response = await self._client.request_with_retry(method, url, **kwargs)
        response.raise_for_status()
        payload = response.json()
        if isinstance(payload, dict) and payload.get("code", 0) != 0:
            raise ImportTaskError(payload.get("msg", "飞书 API 返回错误"))
        if not isinstance(payload, dict):
            raise ImportTaskError("飞书 API 响应格式错误")
        return payload

    async def close(self) -> None:
        await self._client.close()


__all__ = ["ImportTaskCreateResult", "ImportTaskError", "ImportTaskService"]
