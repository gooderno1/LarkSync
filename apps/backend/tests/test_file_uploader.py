import httpx
import pytest

from src.db.models import SyncMapping
from src.db.session import get_session_maker, init_db
from src.services.file_uploader import FileUploadError, FileUploader


class FakeClient:
    def __init__(self, responses: list[dict]) -> None:
        self._responses = responses
        self.requests: list[tuple[str, str, dict]] = []

    async def request_with_retry(self, method: str, url: str, **kwargs):
        self.requests.append((method, url, kwargs))
        payload = self._responses.pop(0)
        request = httpx.Request(method, url)
        return httpx.Response(200, json=payload, request=request)

    async def close(self) -> None:
        return None


@pytest.mark.asyncio
async def test_upload_all_small_file(tmp_path) -> None:
    responses = [{"code": 0, "data": {"file_token": "token-123"}}]
    client = FakeClient(responses)
    uploader = FileUploader(client=client, simple_upload_limit=10)

    file_path = tmp_path / "small.txt"
    file_path.write_text("hello", encoding="utf-8")

    result = await uploader.upload_file(file_path, parent_node="fld123", record_db=False)
    assert result.file_token == "token-123"

    method, url, kwargs = client.requests[0]
    assert method == "POST"
    assert url.endswith("/open-apis/drive/v1/files/upload_all")
    assert kwargs["data"]["file_name"] == "small.txt"
    assert kwargs["data"]["parent_type"] == "explorer"
    assert kwargs["data"]["parent_node"] == "fld123"
    assert "files" in kwargs


@pytest.mark.asyncio
async def test_upload_multipart_large_file(tmp_path) -> None:
    responses = [
        {"code": 0, "data": {"upload_id": "upload-1", "block_size": 2, "block_num": 2}},
        {"code": 0, "data": {}},
        {"code": 0, "data": {}},
        {"code": 0, "data": {"file_token": "token-456"}},
    ]
    client = FakeClient(responses)
    uploader = FileUploader(client=client, simple_upload_limit=1)

    file_path = tmp_path / "large.bin"
    file_path.write_bytes(b"abc")

    result = await uploader.upload_file(file_path, parent_node="fld456", record_db=False)
    assert result.file_token == "token-456"

    assert client.requests[0][1].endswith("/open-apis/drive/v1/files/upload_prepare")
    assert client.requests[1][1].endswith("/open-apis/drive/v1/files/upload_part")
    assert client.requests[2][1].endswith("/open-apis/drive/v1/files/upload_part")
    assert client.requests[3][1].endswith("/open-apis/drive/v1/files/upload_finish")


@pytest.mark.asyncio
async def test_upload_records_sync_mapping(tmp_path) -> None:
    db_path = tmp_path / "test.db"
    db_url = f"sqlite+aiosqlite:///{db_path.as_posix()}"
    await init_db(db_url)
    session_maker = get_session_maker(db_url)

    responses = [{"code": 0, "data": {"file_token": "token-999"}}]
    client = FakeClient(responses)
    uploader = FileUploader(client=client, simple_upload_limit=10, session_maker=session_maker)

    file_path = tmp_path / "doc.pdf"
    file_path.write_bytes(b"data")

    result = await uploader.upload_file(file_path, parent_node="fld999", record_db=True)

    async with session_maker() as session:
        mapping = await session.get(
            SyncMapping, ("legacy-default-account", result.file_hash)
        )
        assert mapping is not None
        assert mapping.feishu_token == "token-999"
        assert mapping.local_path == str(file_path)


@pytest.mark.asyncio
async def test_upload_error_includes_code_and_http_status(tmp_path) -> None:
    responses = [{"code": 99991663, "msg": "unknown error."}]
    client = FakeClient(responses)
    uploader = FileUploader(client=client, simple_upload_limit=10)

    file_path = tmp_path / "image.png"
    file_path.write_bytes(b"image-data")

    with pytest.raises(FileUploadError) as exc_info:
        await uploader.upload_file(file_path, parent_node="fld-error", record_db=False)

    message = str(exc_info.value)
    assert "unknown error." in message
    assert "code=99991663" in message
    assert "http=200" in message


@pytest.mark.asyncio
@pytest.mark.parametrize("token,version", [("foreign", "5"), ("same", ""), ("same","5")])
async def test_publish_snapshot_never_accepts_a_lost_identity_or_receipt(tmp_path, monkeypatch, token, version):
    from unittest.mock import AsyncMock
    from src.services.file_downloader import FileDownloader
    path = tmp_path / "test.md"
    path.write_bytes(b"v2")
    check = AsyncMock(return_value=True)
    monkeypatch.setattr(FileDownloader, "matches_file", check)
    client = FakeClient([{"code":0, "data":{"file_token": token,"version": version}}])
    uploader = FileUploader(client=client)
    async def write():
        return await uploader.publish_snapshot(
            path, "folder", existing_token="same", expected_hash="baseline", expected_size=2,
        )
    if token != "same" or not version:
        with pytest.raises(FileUploadError):
            await write()
    else:
        assert (await write()).file_token == "same"
        assert check.await_count == 2
    assert len(client.requests) == 1
    assert client.requests[0][2]["data"]["file_token"] == "same"


@pytest.mark.asyncio
async def test_publish_conflicting_cloud_bytes_sends_no_write(tmp_path, monkeypatch):
    from unittest.mock import AsyncMock
    from src.services.file_downloader import FileDownloader
    path = tmp_path / "test.md"
    path.write_bytes(b"v2")
    client = FakeClient([])
    monkeypatch.setattr(FileDownloader,"matches_file", AsyncMock(return_value=False))
    with pytest.raises(FileUploadError, match="云端"):
        await FileUploader(client=client).publish_snapshot(
            path,"folder",existing_token="same",expected_hash="base",expected_size=2)
    assert not client.requests


@pytest.mark.asyncio
async def test_multipart_overwrite_forwards_file_identity_and_verifies_receipt(tmp_path):
    path=tmp_path/"test.zip"
    path.write_bytes(b"12345")
    client=FakeClient([{"data":{"upload_id":"upload","block_size":3,"block_num":2}}, {}, {},
                      {"data":{"file_token":"old","data_version":"42"}}])
    result=await FileUploader(client=client,simple_upload_limit=3).upload_file(
        path,"folder",existing_token="old",record_db=False)
    assert result.version=="42" and client.requests[0][2]["json"]["file_token"]=="old"
