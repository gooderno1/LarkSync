"""Recognize an explicit Drive capacity refusal without treating a lost response as one."""

from __future__ import annotations

import json
from dataclasses import dataclass

QUOTA = 1061101
FILE_SIZE = 1061043
PENDING_CREATE = "上次创建结果未核对，已阻止重复创建，请检查云端文件与同步关系"
_OLD_PREFIX = "上传文件请求失败 (http=400): "
_MESSAGES = {
    QUOTA: "飞书存储空间不足，已保留本地文件，腾出空间后可重试",
    FILE_SIZE: "文件超过飞书单文件限制，腾出总空间无法解决，请缩小文件或调整同步范围",
}


def refusal_message(code: int) -> str:
    return f"{_MESSAGES[code]} (code={code}, http=400)"


def refusal_code(body: str) -> int | None:
    def reject_duplicates(pairs):
        result = dict(pairs)
        if len(result) != len(pairs):
            raise ValueError("ambiguous response")
        if {"file_token", "token", "version", "file_version", "upload_id"} & set(result):
            raise ValueError("possible receipt")
        return result

    try:
        data = json.loads(body, object_pairs_hook=reject_duplicates)
    except (TypeError, ValueError, RecursionError):
        return None
    if not isinstance(data, dict):
        return None
    code = data.get("code")
    if type(code) is not int or code not in _MESSAGES:
        return None
    if any(not isinstance(data[k], str) for k in ("msg", "message", "request_id", "log_id") if k in data):
        return None
    if data.get("error") is not None and not isinstance(data["error"], dict):
        return None
    if data.get("data") not in (None, {}) or set(data) - {
        "code", "msg", "message", "error", "data", "log_id", "request_id",
    }:
        return None
    return code


def legacy_refusal(message: str) -> int | None:
    if not message.startswith(_OLD_PREFIX):
        return None
    # The legacy logger capped the body at 300 characters. Never repair a truncated fragment.
    body = message[len(_OLD_PREFIX):]
    return refusal_code(body) if len(body) < 300 else None


def diagnostic_code(message: str) -> int | None:
    """For grouping only. This text must never authorize replay."""
    for code in _MESSAGES:
        if message == refusal_message(code):
            return code
    return legacy_refusal(message)


@dataclass
class QuotaDelay:
    attempts: int = 0
    until: float = 0.0

    def reject(self, now: float) -> None:
        self.until = now + min(300 * 2 ** min(self.attempts, 3), 1800)
        self.attempts += 1
