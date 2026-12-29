from __future__ import annotations

from collections.abc import Callable
from pydantic import BaseModel, ConfigDict, Field

from src.services.feishu_client import FeishuClient
from src.services.account_runtime import current_open_base_url
from src.services.sync_runtime import discover_items


class ShortcutInfo(BaseModel):
    target_token: str
    target_type: str

    model_config = ConfigDict(extra="ignore")


class DriveFile(BaseModel):
    token: str
    name: str
    type: str
    parent_token: str | None = None
    url: str | None = None
    created_time: str | None = None
    modified_time: str | None = None
    owner_id: str | None = None
    shortcut_info: ShortcutInfo | None = None

    model_config = ConfigDict(extra="ignore")


class DriveFileList(BaseModel):
    files: list[DriveFile] = Field(default_factory=list)
    has_more: bool = False
    next_page_token: str | None = None

    model_config = ConfigDict(extra="ignore")


class DriveMeta(BaseModel):
    doc_token: str | None = None
    doc_type: str | None = None
    url: str | None = None

    model_config = ConfigDict(extra="ignore")


class RootFolderMeta(BaseModel):
    token: str
    id: str
    user_id: str

    model_config = ConfigDict(extra="ignore")


class DriveNode(BaseModel):
    token: str
    name: str
    type: str
    children: list["DriveNode"] = Field(default_factory=list)
    via_shortcut: bool = False
    parent_token: str | None = None
    url: str | None = None
    created_time: str | None = None
    modified_time: str | None = None
    owner_id: str | None = None
    shortcut_info: ShortcutInfo | None = None

    model_config = ConfigDict(extra="ignore")


class DriveService:
    def __init__(
        self,
        client: FeishuClient | None = None,
        base_url: str | None = None,
    ) -> None:
        self._client = client or FeishuClient()
        self._base_url = (base_url or current_open_base_url()).rstrip("/")

    async def get_root_folder_meta(
        self, root_folder_type: str | None = None
    ) -> RootFolderMeta:
        url = f"{self._base_url}/open-apis/drive/explorer/v2/root_folder/meta"
        request_kwargs: dict[str, object] = {}
        if root_folder_type:
            request_kwargs["params"] = {"root_folder_type": root_folder_type}
        response = await self._client.request("GET", url, **request_kwargs)
        payload = response.json()
        if payload.get("code") != 0:
            raise RuntimeError(f"获取根目录失败: {payload.get('msg')}")
        return RootFolderMeta.model_validate(payload.get("data") or {})

    async def list_files(
        self,
        folder_token: str,
        page_token: str | None = None,
        page_size: int = 200,
    ) -> DriveFileList:
        url = f"{self._base_url}/open-apis/drive/v1/files"
        params = {"folder_token": folder_token, "page_size": page_size}
        if page_token:
            params["page_token"] = page_token
        response = await self._client.request("GET", url, params=params)
        payload = response.json()
        if payload.get("code") != 0:
            request_id = (
                response.headers.get("x-tt-logid")
                or response.headers.get("x-request-id")
                or payload.get("request_id")
                or payload.get("log_id")
                or "unknown"
            )
            raise RuntimeError(
                "获取文件清单失败 "
                f"(code={payload.get('code')}, http={response.status_code}, "
                f"request_id={request_id}): {payload.get('msg') or 'unknown error.'}"
            )
        data = payload.get("data") or {}
        return DriveFileList.model_validate(data)

    async def batch_query_metas(
        self,
        docs: list[tuple[str, str]],
        *,
        with_url: bool = True,
    ) -> dict[str, DriveMeta]:
        if not docs:
            return {}
        url = f"{self._base_url}/open-apis/drive/v1/metas/batch_query"
        request_docs = [
            {"doc_token": token, "doc_type": doc_type} for token, doc_type in docs
        ]
        payload = {"request_docs": request_docs, "with_url": bool(with_url)}
        response = await self._client.request("POST", url, json=payload)
        body = response.json()
        if body.get("code") != 0:
            raise RuntimeError(f"批量获取元数据失败: {body.get('msg')}")
        data = body.get("data") or {}
        metas = data.get("metas") or []
        results: dict[str, DriveMeta] = {}
        for meta in metas:
            item = DriveMeta.model_validate(meta)
            if item.doc_token:
                results[item.doc_token] = item
        return results

    async def matches_file(self, token: str, *, expected_hash: str, expected_size: int) -> bool:
        """Use this account's streaming reader without materializing a second copy."""
        from src.services.file_downloader import FileDownloader

        return await FileDownloader(client=self._client, base_url=self._base_url).matches_file(
            token, expected_hash=expected_hash, expected_size=expected_size,
        )

    async def create_folder(self, parent_token: str, name: str) -> str:
        """在指定父文件夹中创建子文件夹，返回新文件夹的 token。"""
        url = f"{self._base_url}/open-apis/drive/v1/files/create_folder"
        body = {"name": name, "folder_token": parent_token}
        response = await self._client.request("POST", url, json=body)
        payload = response.json()
        if payload.get("code") != 0:
            raise RuntimeError(
                f"创建云端文件夹失败: {payload.get('msg')} (name={name})"
            )
        data = payload.get("data") or {}
        token = data.get("token")
        if not token:
            raise RuntimeError(f"创建文件夹未返回 token: {data}")
        return token

    async def delete_file(self, file_token: str, file_type: str | None = None) -> None:
        """删除指定文件。"""
        url = f"{self._base_url}/open-apis/drive/v1/files/{file_token}"
        request_kwargs: dict[str, object] = {}
        if file_type:
            request_kwargs["params"] = {"type": file_type}
        response = await self._client.request("DELETE", url, **request_kwargs)
        payload = response.json()
        if payload.get("code") != 0:
            raise RuntimeError(
                f"删除文件失败: {payload.get('msg')} token={file_token} type={file_type or '-'}"
            )

    async def scan_root(
        self, root_folder_type: str = "explorer", name: str | None = None
    ) -> DriveNode:
        meta = await self.get_root_folder_meta(root_folder_type=root_folder_type)
        if name is None:
            name = "我的空间" if root_folder_type == "explorer" else "共享文件夹"
        return await self.scan_folder(meta.token, name=name)

    async def scan_roots(self) -> DriveNode:
        children: list[DriveNode] = []
        my_space = await self.scan_root("explorer", name="我的空间")
        children.append(my_space)
        try:
            shared_space = await self.scan_root("share", name="共享文件夹")
        except RuntimeError:
            shared_space = None
        if shared_space is not None:
            children.append(shared_space)
        return DriveNode(
            token="root",
            name="云空间",
            type="root",
            children=children,
        )

    async def scan_folder(
        self,
        folder_token: str,
        name: str | None = None,
        parent_token: str | None = None,
        visited: set[str] | None = None,
        *,
        skip_folder: Callable[[tuple[str, ...]], bool] | None = None,
        _relative_parts: tuple[str, ...] = (),
        _via_shortcut: bool = False,
        on_file: Callable[[DriveNode, tuple[str, ...]], None] | None = None,
        _shortcuts: list[tuple[DriveNode, tuple[str, ...]]] | None = None,
    ) -> DriveNode:
        is_root = _shortcuts is None
        if _shortcuts is None:
            _shortcuts = []
        if visited is None:
            visited = set()
        if folder_token in visited or (skip_folder and skip_folder(_relative_parts)):
            return DriveNode(
                token=folder_token,
                name=name or folder_token,
                type="folder",
                via_shortcut=_via_shortcut,
                parent_token=parent_token,
                children=[],
            )
        visited.add(folder_token)

        node = DriveNode(
            token=folder_token,
            name=name or folder_token,
            type="folder",
            via_shortcut=_via_shortcut,
            parent_token=parent_token,
            children=[],
        )

        seen_pages: set[str] = set()
        page_token: str | None = None
        while True:
            file_list = await self.list_files(folder_token, page_token=page_token)
            discover_items(len(file_list.files), phase="scanning_cloud")
            for item in file_list.files:
                shortcut = item.shortcut_info
                parts = (*_relative_parts, item.name)
                if item.type == "shortcut" and shortcut and shortcut.target_type == "folder":
                    # Keep the tree position but defer all shortcut I/O until the
                    # complete direct tree (including later pages) has been scanned.
                    deferred = DriveNode(
                        token=shortcut.target_token or item.token, name=item.name, type="folder",
                        via_shortcut=True, parent_token=item.parent_token or folder_token,
                    )
                    node.children.append(deferred)
                    _shortcuts.append((deferred, parts))
                    continue
                child = await self._build_node(
                    item, visited, skip_folder=skip_folder, on_file=on_file,
                    relative_parts=parts, shortcuts=_shortcuts,
                    via_shortcut=_via_shortcut,
                )
                child.via_shortcut = bool(child.via_shortcut or _via_shortcut or item.shortcut_info)
                if on_file is not None and child.type != "folder":
                    on_file(child, _relative_parts)
                else:
                    node.children.append(child)

            if not file_list.has_more:
                break
            if not file_list.next_page_token or file_list.next_page_token in seen_pages:
                raise RuntimeError("云端分页游标缺失或重复，终止本次扫描以保护本地文件")
            seen_pages.add(file_list.next_page_token)
            page_token = file_list.next_page_token
        if is_root:
            # Children discovered through deferred shortcuts append to this
            # queue; visited applies across the entire invocation, including cycles.
            index = 0
            while index < len(_shortcuts):
                end = len(_shortcuts)
                for placeholder, parts in sorted(_shortcuts[index:end], key=lambda row: row[1]):
                    if placeholder.token in visited:
                        continue
                    subtree = await self.scan_folder(
                        placeholder.token, placeholder.name, placeholder.parent_token,
                        visited, skip_folder=skip_folder, on_file=on_file,
                        _relative_parts=parts, _via_shortcut=True, _shortcuts=_shortcuts,
                    )
                    placeholder.children = subtree.children
                index = end
        return node

    async def _build_node(
        self, item: DriveFile, visited: set[str], *,
        skip_folder: Callable[[tuple[str, ...]], bool] | None = None,
        relative_parts: tuple[str, ...] = (),
        shortcuts: list[tuple[DriveNode, tuple[str, ...]]] | None = None,
        via_shortcut: bool = False,
        on_file: Callable[[DriveNode, tuple[str, ...]], None] | None = None,
    ) -> DriveNode:
        if item.type == "shortcut" and item.shortcut_info:
            target_token = item.shortcut_info.target_token or item.token
            target_type = item.shortcut_info.target_type or item.type
            if target_type == "folder":
                return await self.scan_folder(
                    target_token,
                    name=item.name,
                    parent_token=item.parent_token,
                    visited=visited,
                    skip_folder=skip_folder, on_file=on_file,
                    _relative_parts=relative_parts, _via_shortcut=True,
                )
            return DriveNode(
                token=target_token,
                name=item.name,
                type=target_type,
                parent_token=item.parent_token,
                url=item.url,
                created_time=item.created_time,
                modified_time=item.modified_time,
                owner_id=item.owner_id,
                shortcut_info=item.shortcut_info,
                children=[],
            )
        if item.type == "folder":
            return await self.scan_folder(
                item.token,
                name=item.name,
                parent_token=item.parent_token,
                visited=visited,
                skip_folder=skip_folder, on_file=on_file,
                _relative_parts=relative_parts, _via_shortcut=via_shortcut, _shortcuts=shortcuts,
            )

        return DriveNode(
            token=item.token,
            name=item.name,
            type=item.type,
            parent_token=item.parent_token,
            url=item.url,
            created_time=item.created_time,
            modified_time=item.modified_time,
            owner_id=item.owner_id,
            shortcut_info=item.shortcut_info,
            children=[],
        )

    async def close(self) -> None:
        await self._client.close()


__all__ = [
    "DriveFile",
    "DriveFileList",
    "DriveMeta",
    "DriveNode",
    "DriveService",
    "RootFolderMeta",
    "ShortcutInfo",
]
