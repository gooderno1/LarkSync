import hashlib
from pathlib import Path

import httpx
import pytest

from src.services.docx_service import (
    ConvertResult,
    DocxService,
    TABLE_BLOCK_CREATE_MAX_ROWS,
    _TABLE_MAX_TOTAL_WIDTH,
    _EMPTY_CODE_BLOCK_PLACEHOLDER,
    _TABLE_PREFERRED_TOTAL_WIDTH,
    _build_create_chunks,
    _get_image_display_size,
    has_markdown_table_exceeding_create_limit,
    _normalize_image_ref,
    _normalize_markdown_for_convert,
    _patch_table_properties,
    _replace_continuation_placeholders,
    _split_large_markdown_tables_for_convert,
)
from src.services.transcoder import (
    BLOCK_TYPE_CODE,
    BLOCK_TYPE_IMAGE,
    BLOCK_TYPE_TABLE,
    DocxParser,
)
from src.services.media_uploader import MediaUploadError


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


class FailingMediaUploader:
    async def upload_image(self, file_path, parent_node: str, parent_type: str | None = None) -> str:
        raise MediaUploadError("图片不存在")


class StubFileUploader:
    class _Result:
        def __init__(self, file_token: str) -> None:
            self.file_token = file_token

    def __init__(self, file_token: str = "file-token") -> None:
        self.file_token = file_token
        self.calls: list[tuple[str, str, str, bool]] = []

    async def upload_file(
        self,
        file_path,
        parent_node: str,
        parent_type: str = "explorer",
        record_db: bool = True,
    ):
        self.calls.append((str(file_path), parent_node, parent_type, record_db))
        return self._Result(self.file_token)


def test_normalize_image_ref_keeps_space_path_and_strips_title() -> None:
    assert _normalize_image_ref('assets/my logo.png "title"') == "assets/my logo.png"
    assert _normalize_image_ref("<assets/my logo.png>") == "assets/my logo.png"


def test_resolve_image_path_supports_file_url_and_encoded_relative_path(tmp_path) -> None:
    assets_dir = tmp_path / "assets"
    assets_dir.mkdir()
    image_path = assets_dir / "my logo.png"
    image_path.write_bytes(b"img")
    service = DocxService(client=FakeClient([]))

    resolved_file_url = service._resolve_image_path(image_path.as_uri() + "?download=1#preview", tmp_path)
    assert resolved_file_url == image_path

    markdown = "![](assets/my%20logo.png?raw=1)"
    _, _, image_paths = service._build_image_placeholders(markdown, tmp_path)
    assert len(image_paths) == 1
    assert next(iter(image_paths.values())) == image_path


def test_build_image_placeholders_handles_parenthesized_image_path(tmp_path) -> None:
    assets_dir = tmp_path / "assets"
    assets_dir.mkdir()
    image_path = assets_dir / "diagram (1).png"
    image_path.write_bytes(b"img")
    service = DocxService(client=FakeClient([]))

    markdown = "前文 ![diagram](assets/diagram (1).png) 后文"
    processed, placeholders, image_paths = service._build_image_placeholders(
        markdown, tmp_path
    )

    assert "[图片缺失" not in processed
    assert "diagram (1).png" not in processed
    assert len(placeholders) == 1
    assert next(iter(image_paths.values())) == image_path


def test_build_image_placeholders_falls_back_to_local_figure_asset(tmp_path) -> None:
    figures_dir = tmp_path / "插图"
    figures_dir.mkdir()
    image_path = figures_dir / "fig-2-1.drawio.png"
    image_path.write_bytes(b"img")
    service = DocxService(client=FakeClient([]))

    markdown = "![](figures/V1.4-GPT-image-2/fig-2-1.png)"
    processed, placeholders, image_paths = service._build_image_placeholders(
        markdown, tmp_path
    )

    assert "[图片缺失" not in processed
    assert len(placeholders) == 1
    assert next(iter(image_paths.values())) == image_path


def test_build_image_placeholders_ignores_fenced_code_examples(tmp_path) -> None:
    figures_dir = tmp_path / "figures" / "V1.4-GPT-image-2"
    figures_dir.mkdir(parents=True)
    image_path = figures_dir / "fig-5-13.png"
    image_path.write_bytes(b"img")
    service = DocxService(client=FakeClient([]))

    markdown = (
        "正文插图建议使用相对路径：\n\n"
        "```\n"
        "![图 5-13](figures/V1.4-GPT-image-2/fig-5-13.png)\n"
        "```\n"
    )
    processed, placeholders, image_paths = service._build_image_placeholders(
        markdown, tmp_path
    )

    assert processed == markdown
    assert placeholders == {}
    assert image_paths == {}


@pytest.mark.asyncio
async def test_replace_document_content_clears_and_creates() -> None:
    responses = [
        {
            "code": 0,
            "data": {
                "items": [
                    {"block_id": "root", "block_type": 1, "children": ["c1", "c2"]}
                ],
                "has_more": False,
            },
        },
        {
            "code": 0,
            "data": {
                "first_level_block_ids": ["t1"],
                "blocks": [
                    {"block_id": "t1", "block_type": 2, "text": {"elements": []}}
                ],
            },
        },
        {
            "code": 0,
            "data": {
                "children": [{"block_id": "n1"}],
                "document_revision_id": 2,
                "client_token": "t2",
            },
        },
        {"code": 0, "data": {"document_revision_id": 1, "client_token": "t"}},
    ]
    client = FakeClient(responses)
    service = DocxService(client=client)

    await service.replace_document_content("doc123", "# Title", update_mode="full")

    list_call = client.requests[0]
    assert list_call[0] == "GET"
    assert list_call[1].endswith("/open-apis/docx/v1/documents/doc123/blocks")

    convert_call = client.requests[1]
    assert convert_call[0] == "POST"
    assert convert_call[1].endswith("/open-apis/docx/v1/documents/blocks/convert")

    create_call = client.requests[2]
    assert create_call[0] == "POST"
    assert create_call[1].endswith(
        "/open-apis/docx/v1/documents/doc123/blocks/root/children"
    )
    child_payload = create_call[2]["json"]["children"][0]
    assert "block_id" not in child_payload
    assert "parent_id" not in child_payload
    assert "children" not in child_payload

    delete_call = client.requests[3]
    assert delete_call[0] == "DELETE"
    assert delete_call[1].endswith(
        "/open-apis/docx/v1/documents/doc123/blocks/root/children/batch_delete"
    )
    assert delete_call[2]["json"]["start_index"] == 0
    assert delete_call[2]["json"]["end_index"] == 2


@pytest.mark.asyncio
async def test_replace_document_content_creates_nested_children() -> None:
    responses = [
        {
            "code": 0,
            "data": {
                "items": [
                    {"block_id": "root", "block_type": 1, "children": []}
                ],
                "has_more": False,
            },
        },
        {
            "code": 0,
            "data": {
                "first_level_block_ids": ["p1"],
                "blocks": [
                    {
                        "block_id": "p1",
                        "block_type": 12,
                        "children": ["c1"],
                        "bullet": {"elements": []},
                    },
                    {"block_id": "c1", "block_type": 2, "text": {"elements": []}},
                ],
            },
        },
        {
            "code": 0,
            "data": {
                "children": [{"block_id": "np1"}],
                "document_revision_id": 3,
                "client_token": "t3",
            },
        },
        {
            "code": 0,
            "data": {
                "children": [{"block_id": "nc1"}],
                "document_revision_id": 4,
                "client_token": "t4",
            },
        },
    ]
    client = FakeClient(responses)
    service = DocxService(client=client)

    await service.replace_document_content("doc456", "- item", update_mode="full")

    assert len(client.requests) == 4
    assert client.requests[2][1].endswith(
        "/open-apis/docx/v1/documents/doc456/blocks/root/children"
    )
    assert client.requests[3][1].endswith(
        "/open-apis/docx/v1/documents/doc456/blocks/np1/children"
    )


@pytest.mark.asyncio
async def test_insert_markdown_block_creates_children_at_index() -> None:
    responses = [
        {
            "code": 0,
            "data": {
                "first_level_block_ids": ["t1"],
                "blocks": [
                    {"block_id": "t1", "block_type": 2, "text": {"elements": []}}
                ],
            },
        },
        {
            "code": 0,
            "data": {
                "items": [{"block_id": "root", "block_type": 1, "children": []}],
                "has_more": False,
            },
        },
        {
            "code": 0,
            "data": {
                "children": [{"block_id": "n1"}],
                "document_revision_id": 2,
                "client_token": "t2",
            },
        },
    ]
    client = FakeClient(responses)
    service = DocxService(client=client)

    created = await service.insert_markdown_block(
        "doc-insert",
        "root",
        "段落",
        base_path=None,
        insert_index=3,
    )

    assert created == 1
    assert client.requests[0][0] == "POST"
    assert client.requests[0][1].endswith("/open-apis/docx/v1/documents/blocks/convert")
    assert client.requests[1][0] == "GET"
    assert client.requests[1][1].endswith(
        "/open-apis/docx/v1/documents/doc-insert/blocks"
    )
    create_call = client.requests[2]
    assert create_call[0] == "POST"
    assert create_call[1].endswith(
        "/open-apis/docx/v1/documents/doc-insert/blocks/root/children"
    )
    assert create_call[2]["json"]["index"] == 3


@pytest.mark.asyncio
async def test_replace_document_content_uploads_local_images(tmp_path) -> None:
    assets_dir = tmp_path / "assets"
    assets_dir.mkdir()
    image_path = assets_dir / "logo.png"
    image_path.write_bytes(b"img")
    placeholder = f"[[LARKSYNC_IMAGE:{hashlib.sha1(str(image_path).encode('utf-8')).hexdigest()}]]"

    responses = [
        {
            "code": 0,
            "data": {
                "items": [
                    {"block_id": "root", "block_type": 1, "children": ["c1"]}
                ],
                "has_more": False,
            },
        },
        {
            "code": 0,
            "data": {
                "first_level_block_ids": ["t1", "t2", "t3"],
                "blocks": [
                    {"block_id": "t1", "block_type": 2, "text": {"elements": []}},
                    {
                        "block_id": "t2",
                        "block_type": 2,
                        "text": {"elements": [{"text_run": {"content": placeholder}}]},
                    },
                    {"block_id": "t3", "block_type": 2, "text": {"elements": []}},
                ],
            },
        },
        {
            "code": 0,
            "data": {
                "children": [{"block_id": "n1"}]
            },
        },
        {"code": 0, "data": {"children": [{"block_id": "n2"}]}},
        {"code": 0, "data": {"file_token": "img-token"}},
        {"code": 0, "data": {"block": {"block_id": "n2"}}},
        {"code": 0, "data": {"children": [{"block_id": "n3"}]}},
        {"code": 0, "data": {"document_revision_id": 1, "client_token": "t"}},
    ]
    client = FakeClient(responses)
    service = DocxService(client=client)

    markdown = "段落一\n\n![](assets/logo.png)\n\n段落二"

    await service.replace_document_content(
        "doc789", markdown, base_path=tmp_path.as_posix(), update_mode="full"
    )

    assert client.requests[1][1].endswith("/open-apis/docx/v1/documents/blocks/convert")

    create_calls = [
        call
        for call in client.requests
        if call[0] == "POST" and call[1].endswith("/open-apis/docx/v1/documents/doc789/blocks/root/children")
    ]
    assert len(create_calls) == 3
    payloads = [call[2]["json"]["children"][0] for call in create_calls]
    assert payloads[0]["block_type"] == 2
    assert payloads[1]["block_type"] == 27
    assert payloads[1].get("image") == {}
    assert payloads[2]["block_type"] == 2

    upload_call = next(
        call for call in client.requests if call[1].endswith("/open-apis/drive/v1/medias/upload_all")
    )
    assert upload_call[1].endswith("/open-apis/drive/v1/medias/upload_all")
    assert upload_call[2]["data"]["parent_node"] == "n2"
    assert upload_call[2]["data"]["parent_type"] == "docx_image"

    patch_call = next(
        call for call in client.requests if call[0] == "PATCH" and "/open-apis/docx/v1/documents/doc789/blocks/" in call[1]
    )
    assert patch_call[0] == "PATCH"
    assert patch_call[1].endswith("/open-apis/docx/v1/documents/doc789/blocks/n2")
    assert patch_call[2]["json"] == {"replace_image": {"token": "img-token"}}


@pytest.mark.asyncio
async def test_replace_image_block_preserves_source_ratio(tmp_path) -> None:
    from PIL import Image

    image_path = tmp_path / "wide.png"
    Image.new("RGB", (2000, 1000), color="white").save(image_path)
    client = FakeClient([{"code": 0, "data": {"block": {"block_id": "img1"}}}])
    service = DocxService(client=client)

    await service._replace_image_block(
        document_id="doc123",
        block_id="img1",
        token="img-token",
        image_path=image_path,
        user_id_type="open_id",
    )

    assert client.requests[0][2]["json"] == {
        "replace_image": {"token": "img-token", "width": 820, "height": 410}
    }


def test_get_image_display_size_reads_svg_viewbox(tmp_path) -> None:
    image_path = tmp_path / "diagram.svg"
    image_path.write_text(
        '<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 1600 800"></svg>',
        encoding="utf-8",
    )

    assert _get_image_display_size(image_path) == (820, 410)


def test_build_image_placeholders_prefers_local_figure_png_for_embedded_html_image(
    tmp_path,
) -> None:
    figures_dir = tmp_path / "figures"
    figures_dir.mkdir()
    image_path = figures_dir / "fig-2-1.drawio.png"
    image_path.write_bytes(b"png")
    service = DocxService(client=FakeClient([]))

    markdown = (
        '<!-- FIGURE:2-1:START -->\n'
        '<img alt="图 2-1" src="data:image/svg+xml;base64,PHN2Zy8+" />\n'
        "<!-- FIGURE:2-1:END -->"
    )

    processed, placeholders, image_paths = service._build_image_placeholders(
        markdown, tmp_path
    )

    assert "<img" not in processed
    assert len(placeholders) == 1
    assert next(iter(image_paths.values())) == image_path


@pytest.mark.asyncio
async def test_replace_document_content_uploads_embedded_html_images(tmp_path) -> None:
    figures_dir = tmp_path / "figures"
    figures_dir.mkdir()
    image_path = figures_dir / "fig-2-1.drawio.png"
    image_path.write_bytes(b"img")
    placeholder = f"[[LARKSYNC_IMAGE:{hashlib.sha1(str(image_path).encode('utf-8')).hexdigest()}]]"

    responses = [
        {
            "code": 0,
            "data": {
                "items": [
                    {"block_id": "root", "block_type": 1, "children": ["c1"]}
                ],
                "has_more": False,
            },
        },
        {
            "code": 0,
            "data": {
                "first_level_block_ids": ["t1", "t2", "t3"],
                "blocks": [
                    {"block_id": "t1", "block_type": 2, "text": {"elements": []}},
                    {
                        "block_id": "t2",
                        "block_type": 2,
                        "text": {"elements": [{"text_run": {"content": placeholder}}]},
                    },
                    {"block_id": "t3", "block_type": 2, "text": {"elements": []}},
                ],
            },
        },
        {
            "code": 0,
            "data": {
                "children": [{"block_id": "n1"}]
            },
        },
        {"code": 0, "data": {"children": [{"block_id": "n2"}]}},
        {"code": 0, "data": {"file_token": "img-token"}},
        {"code": 0, "data": {"block": {"block_id": "n2"}}},
        {"code": 0, "data": {"children": [{"block_id": "n3"}]}},
        {"code": 0, "data": {"document_revision_id": 1, "client_token": "t"}},
    ]
    client = FakeClient(responses)
    service = DocxService(client=client)

    markdown = (
        "段落一\n\n"
        "<!-- FIGURE:2-1:START -->\n"
        '<img alt="图 2-1" src="data:image/svg+xml;base64,PHN2Zy8+" />\n'
        "<!-- FIGURE:2-1:END -->\n\n"
        "段落二"
    )

    await service.replace_document_content(
        "doc-html-img", markdown, base_path=tmp_path.as_posix(), update_mode="full"
    )

    upload_call = next(
        call
        for call in client.requests
        if call[1].endswith("/open-apis/drive/v1/medias/upload_all")
    )
    assert upload_call[2]["data"]["parent_node"] == "n2"
    assert upload_call[2]["files"]["file"][0] == "fig-2-1.drawio.png"


@pytest.mark.asyncio
async def test_list_blocks_uses_safe_page_size_and_paginates() -> None:
    responses = [
        {
            "code": 0,
            "data": {
                "items": [{"block_id": "root", "block_type": 1}],
                "has_more": True,
                "page_token": "next-page",
            },
        },
        {
            "code": 0,
            "data": {
                "items": [{"block_id": "child", "block_type": 2}],
                "has_more": False,
            },
        },
    ]
    client = FakeClient(responses)
    service = DocxService(client=client)

    blocks = await service.list_blocks("doc-safe")

    assert len(blocks) == 2
    assert client.requests[0][2]["params"]["page_size"] == 200
    assert client.requests[0][2]["params"]["user_id_type"] == "open_id"
    assert "page_token" not in client.requests[0][2]["params"]
    assert client.requests[1][2]["params"]["page_size"] == 200
    assert client.requests[1][2]["params"]["page_token"] == "next-page"


@pytest.mark.asyncio
async def test_replace_document_content_uploads_local_file_link_as_file_block(tmp_path) -> None:
    attachments_dir = tmp_path / "attachments"
    attachments_dir.mkdir()
    file_path = attachments_dir / "方案.docx"
    file_path.write_bytes(b"doc")
    placeholder = f"[[LARKSYNC_FILE:{hashlib.sha1(str(file_path).encode('utf-8')).hexdigest()}]]"

    responses = [
        {
            "code": 0,
            "data": {
                "items": [{"block_id": "root", "block_type": 1, "children": []}],
                "has_more": False,
            },
        },
        {
            "code": 0,
            "data": {
                "first_level_block_ids": ["t1"],
                "blocks": [
                    {
                        "block_id": "t1",
                        "block_type": 2,
                        "text": {"elements": [{"text_run": {"content": placeholder}}]},
                    }
                ],
            },
        },
        {
            "code": 0,
            "data": {
                "children": [
                    {
                        "block_id": "n1",
                        "block_type": 33,
                        "children": ["n1_file"],
                    }
                ],
            },
        },
        {"code": 0, "data": {"block": {"block_id": "n1_file"}}},
    ]
    client = FakeClient(responses)
    file_uploader = StubFileUploader(file_token="uploaded-file-token")
    service = DocxService(client=client, file_uploader=file_uploader)

    markdown = "[方案.docx](attachments/方案.docx)"
    await service.replace_document_content(
        "doc-file", markdown, base_path=tmp_path.as_posix(), update_mode="full"
    )

    assert len(file_uploader.calls) == 1
    upload_call = file_uploader.calls[0]
    assert Path(upload_call[0]) == tmp_path / "attachments" / "方案.docx"
    assert upload_call[1] == "n1_file"
    assert upload_call[2] == "docx_file"
    assert upload_call[3] is False

    patch_call = client.requests[3]
    assert patch_call[0] == "PATCH"
    assert patch_call[1].endswith("/open-apis/docx/v1/documents/doc-file/blocks/n1_file")
    assert patch_call[2]["json"] == {"replace_file": {"token": "uploaded-file-token"}}


@pytest.mark.asyncio
async def test_convert_markdown_with_images_falls_back_on_missing_image(tmp_path) -> None:
    responses = [
        {
            "code": 0,
            "data": {
                "first_level_block_ids": ["t1"],
                "blocks": [
                    {"block_id": "t1", "block_type": 2, "text": {"elements": []}}
                ],
            },
        },
    ]
    client = FakeClient(responses)
    service = DocxService(client=client, media_uploader=FailingMediaUploader())

    markdown = "前文 ![](assets/docid/token.png) 后文"
    convert = await service.convert_markdown_with_images(
        markdown, document_id="docid", base_path=tmp_path
    )

    assert all(block.get("block_type") != 27 for block in convert.blocks)


def test_normalize_markdown_for_convert_uses_tabs_for_nested_list() -> None:
    markdown = "1. 上级\n   - 硬件团队\n     1. 任务A\n     2. 任务B\n"
    normalized = _normalize_markdown_for_convert(markdown)

    assert "\t1. 任务A" in normalized
    assert "\t2. 任务B" in normalized
    assert "```" not in normalized


def test_normalize_markdown_for_convert_keeps_fenced_code() -> None:
    markdown = "```text\n    1. not-a-list\n```\n"
    normalized = _normalize_markdown_for_convert(markdown)

    assert normalized == markdown


def test_normalize_markdown_for_convert_keeps_empty_fenced_code() -> None:
    markdown = "```\n```\n"
    normalized = _normalize_markdown_for_convert(markdown)

    assert normalized == markdown


def test_sanitize_block_patches_empty_code_elements() -> None:
    block = {
        "block_id": "code-1",
        "parent_id": "root",
        "children": [],
        "block_type": BLOCK_TYPE_CODE,
        "code": {"elements": [], "style": {"wrap": False}},
    }

    cleaned = DocxService._sanitize_block(block)

    assert cleaned["block_type"] == BLOCK_TYPE_CODE
    assert cleaned["code"]["style"] == {"wrap": False}
    assert cleaned["code"]["elements"][0]["text_run"]["content"] == (
        _EMPTY_CODE_BLOCK_PLACEHOLDER
    )


def test_normalize_markdown_for_convert_rewrites_indented_image_in_list() -> None:
    markdown = "1. 条目\n   - 来源\n\n   ![](assets/a.png)\n"
    normalized = _normalize_markdown_for_convert(markdown)

    assert "\t- ![](assets/a.png)" in normalized


def test_normalize_markdown_for_convert_keeps_nested_context_after_indented_paragraph() -> None:
    markdown = "1. 条目\n   - 来源\n   说明文本\n   - 跟进\n"
    normalized = _normalize_markdown_for_convert(markdown)

    assert "\t\t[[LARKSYNC_CONTINUATION]]说明文本" in normalized
    assert "\t- 跟进" in normalized


def test_normalize_markdown_for_convert_keeps_multi_line_continuation_in_list() -> None:
    markdown = "1. 条目\n   - 产品定义：\n     一：内容A\n\n     二：内容B\n"
    normalized = _normalize_markdown_for_convert(markdown)

    assert "\t\t[[LARKSYNC_CONTINUATION]]一：内容A" in normalized
    assert "\t\t[[LARKSYNC_CONTINUATION]]二：内容B" in normalized


def test_normalize_markdown_for_convert_does_not_over_indent_deep_continuation() -> None:
    markdown = "1. 条目\n   - 子项\n      说明\n"
    normalized = _normalize_markdown_for_convert(markdown)

    assert "\t\t[[LARKSYNC_CONTINUATION]]说明" in normalized
    assert "\t\t\t[[LARKSYNC_CONTINUATION]]说明" not in normalized


def test_normalize_markdown_for_convert_does_not_touch_non_list_indented_text() -> None:
    markdown = "   普通缩进文本\n"
    normalized = _normalize_markdown_for_convert(markdown)

    assert normalized == markdown


def test_normalize_markdown_for_convert_keeps_deep_odd_space_nesting() -> None:
    markdown = "1. 主项\n         - 第四层\n"
    normalized = _normalize_markdown_for_convert(markdown)

    assert "\t\t\t\t- 第四层" in normalized


def test_replace_continuation_placeholders_keeps_list_when_placeholder_not_prefix() -> None:
    convert = ConvertResult(
        first_level_block_ids=["b1"],
        blocks=[
            {
                "block_id": "b1",
                "block_type": 12,
                "bullet": {
                    "elements": [
                        {"text_run": {"content": "建设方案\n"}},
                        {
                            "text_run": {
                                "content": "[[LARKSYNC_CONTINUATION]]附件.docx"
                            }
                        }
                    ]
                },
            }
        ],
    )

    patched = _replace_continuation_placeholders(convert)
    block = patched.blocks[0]
    assert block["block_type"] == 12
    assert block["bullet"]["elements"][0]["text_run"]["content"] == "建设方案\n"
    assert block["bullet"]["elements"][1]["text_run"]["content"] == "附件.docx"


def test_replace_continuation_placeholders_converts_prefix_placeholder_list_block_to_text() -> None:
    convert = ConvertResult(
        first_level_block_ids=["b1"],
        blocks=[
            {
                "block_id": "b1",
                "block_type": 13,
                "children": ["c1"],
                "ordered": {
                    "elements": [
                        {"text_run": {"content": "[[LARKSYNC_CONTINUATION]]**二、 后续**"}}
                    ]
                },
            }
        ],
    )

    patched = _replace_continuation_placeholders(convert)
    block = patched.blocks[0]
    assert block["block_type"] == 2
    assert block["text"]["elements"][0]["text_run"]["content"] == "**二、 后续**"
    assert block["children"] == ["c1"]


def test_replace_continuation_placeholders_reparents_converted_continuations() -> None:
    convert = ConvertResult(
        first_level_block_ids=["root"],
        blocks=[
            {
                "block_id": "root",
                "block_type": 13,
                "ordered": {"elements": [{"text_run": {"content": "主项"}}]},
                "children": ["item", "cont1", "cont2"],
            },
            {
                "block_id": "item",
                "block_type": 12,
                "bullet": {"elements": [{"text_run": {"content": "产品定义："}}]},
            },
            {
                "block_id": "cont1",
                "block_type": 12,
                "bullet": {
                    "elements": [
                        {"text_run": {"content": "[[LARKSYNC_CONTINUATION]]一：内容"}}
                    ]
                },
            },
            {
                "block_id": "cont2",
                "block_type": 12,
                "bullet": {
                    "elements": [
                        {"text_run": {"content": "[[LARKSYNC_CONTINUATION]]二：内容"}}
                    ]
                },
            },
        ],
    )

    patched = _replace_continuation_placeholders(convert)
    root = next(block for block in patched.blocks if block["block_id"] == "root")
    item = next(block for block in patched.blocks if block["block_id"] == "item")
    cont1 = next(block for block in patched.blocks if block["block_id"] == "cont1")
    cont2 = next(block for block in patched.blocks if block["block_id"] == "cont2")

    assert root["children"] == ["item"]
    assert item["children"] == ["cont1", "cont2"]
    assert cont1["block_type"] == 2
    assert cont2["block_type"] == 2


def test_replace_continuation_placeholders_keeps_sibling_for_non_continuation_context() -> None:
    convert = ConvertResult(
        first_level_block_ids=["root"],
        blocks=[
            {
                "block_id": "root",
                "block_type": 13,
                "ordered": {"elements": [{"text_run": {"content": "主项"}}]},
                "children": ["item", "cont1"],
            },
            {
                "block_id": "item",
                "block_type": 12,
                "bullet": {"elements": [{"text_run": {"content": "普通条目"}}]},
            },
            {
                "block_id": "cont1",
                "block_type": 12,
                "bullet": {
                    "elements": [
                        {"text_run": {"content": "[[LARKSYNC_CONTINUATION]]**二、 后续**"}}
                    ]
                },
            },
        ],
    )

    patched = _replace_continuation_placeholders(convert)
    root = next(block for block in patched.blocks if block["block_id"] == "root")
    item = next(block for block in patched.blocks if block["block_id"] == "item")
    cont1 = next(block for block in patched.blocks if block["block_id"] == "cont1")

    assert root["children"] == ["item", "cont1"]
    assert "children" not in item
    assert cont1["block_type"] == 2


def test_replace_placeholders_with_files_attaches_to_list_children(tmp_path) -> None:
    placeholder = "[[LARKSYNC_FILE:abc123]]"
    file_path = tmp_path / "附件.docx"
    file_path.write_bytes(b"doc")
    convert = ConvertResult(
        first_level_block_ids=["root"],
        blocks=[
            {
                "block_id": "root",
                "block_type": 13,
                "ordered": {"elements": [{"text_run": {"content": "主项"}}]},
                "children": ["item"],
            },
            {
                "block_id": "item",
                "block_type": 12,
                "bullet": {
                    "elements": [
                        {"text_run": {"content": f"建设方案\n{placeholder}"}}
                    ]
                },
            },
        ],
    )
    service = DocxService(client=FakeClient([]))

    patched = service._replace_placeholders_with_images(
        convert,
        placeholders={},
        image_paths={},
        file_placeholders={placeholder: "attachments/附件.docx"},
        file_paths={placeholder: file_path},
    )
    root = next(block for block in patched.blocks if block["block_id"] == "root")
    item = next(block for block in patched.blocks if block["block_id"] == "item")
    file_blocks = [block for block in patched.blocks if block.get("block_type") == 23]

    assert root["children"] == ["item"]
    assert len(item.get("children") or []) == 1
    assert file_blocks


def test_build_create_chunks_isolates_complex_blocks(tmp_path) -> None:
    child_ids = ["a", "b", "c", "d", "e"]
    image_paths = {"d": tmp_path / "d.png"}
    chunks = _build_create_chunks(
        child_ids=child_ids,
        children_map={"b": ["b1"]},
        image_paths=image_paths,
        file_paths=None,
        batch_size=3,
    )

    assert chunks == [["a"], ["b"], ["c"], ["d"], ["e"]]


def test_build_create_chunks_batches_simple_blocks() -> None:
    chunks = _build_create_chunks(
        child_ids=["a", "b", "c", "d"],
        children_map={},
        image_paths=None,
        file_paths=None,
        batch_size=3,
    )

    assert chunks == [["a", "b", "c"], ["d"]]


@pytest.mark.asyncio
async def test_convert_markdown_patches_table_property() -> None:
    responses = [
        {
            "code": 0,
            "data": {
                "first_level_block_ids": ["t1"],
                "blocks": [
                    {
                        "block_id": "t1",
                        "block_type": 31,
                        "table": {"cells": ["c1", "c2", "c3", "c4"]},
                    }
                ],
            },
        }
    ]
    client = FakeClient(responses)
    service = DocxService(client=client)

    markdown = "| A | B |\n| --- | --- |\n| 1 | 2 |"
    convert = await service.convert_markdown_with_images(
        markdown, document_id="doc-table"
    )

    table_block = next(
        block for block in convert.blocks if block.get("block_type") == 31
    )
    prop = (table_block.get("table") or {}).get("property") or {}
    assert prop.get("row_size") == 2
    assert prop.get("column_size") == 2
    assert prop.get("column_width") == [366, 366]


@pytest.mark.asyncio
async def test_partial_update_skips_when_duplicate_signatures() -> None:
    service = DocxService(client=FakeClient([]))
    current_blocks = [
        {"block_id": "root", "block_type": 1, "children": ["c1", "c2"]},
        {
            "block_id": "c1",
            "block_type": 2,
            "text": {"elements": [{"text_run": {"content": "same"}}]},
        },
        {
            "block_id": "c2",
            "block_type": 2,
            "text": {"elements": [{"text_run": {"content": "same"}}]},
        },
    ]
    convert = ConvertResult(
        first_level_block_ids=["n1", "n2"],
        blocks=[
            {
                "block_id": "n1",
                "block_type": 2,
                "text": {"elements": [{"text_run": {"content": "same"}}]},
            },
            {
                "block_id": "n2",
                "block_type": 2,
                "text": {"elements": [{"text_run": {"content": "same"}}]},
            },
        ],
    )
    applied = await service._apply_partial_update(
        document_id="doc-skip",
        root_block_id="root",
        current_children=["c1", "c2"],
        current_blocks=current_blocks,
        convert=convert,
        user_id_type="open_id",
        force=False,
    )
    assert applied is False


@pytest.mark.asyncio
async def test_partial_update_table_children_uses_cells() -> None:
    class SpyDocxService(DocxService):
        def __init__(self) -> None:
            super().__init__(client=FakeClient([]))
            self.children_map = None

        async def delete_children(self, *args, **kwargs) -> None:
            return None

        async def _create_children_recursive(self, *args, **kwargs) -> None:
            self.children_map = kwargs.get("children_map")

    service = SpyDocxService()
    current_blocks = [
        {"block_id": "root", "block_type": 1, "children": ["c1"]},
        {
            "block_id": "c1",
            "block_type": 2,
            "text": {"elements": [{"text_run": {"content": "old"}}]},
        },
    ]
    convert = ConvertResult(
        first_level_block_ids=["t1"],
        blocks=[
            {
                "block_id": "t1",
                "block_type": 31,
                "table": {"cells": ["cell1", "cell2"]},
            },
            {"block_id": "cell1", "block_type": 32, "children": []},
            {"block_id": "cell2", "block_type": 32, "children": []},
        ],
    )
    await service._apply_partial_update(
        document_id="doc-table",
        root_block_id="root",
        current_children=["c1"],
        current_blocks=current_blocks,
        convert=convert,
        user_id_type="open_id",
        force=True,
    )
    assert service.children_map is not None
    assert service.children_map.get("t1") == ["cell1", "cell2"]


@pytest.mark.asyncio
async def test_partial_update_table_children_flattens_nested_cells() -> None:
    class SpyDocxService(DocxService):
        def __init__(self) -> None:
            super().__init__(client=FakeClient([]))
            self.children_map = None

        async def delete_children(self, *args, **kwargs) -> None:
            return None

        async def _create_children_recursive(self, *args, **kwargs) -> None:
            self.children_map = kwargs.get("children_map")

    service = SpyDocxService()
    current_blocks = [
        {"block_id": "root", "block_type": 1, "children": ["c1"]},
        {
            "block_id": "c1",
            "block_type": 2,
            "text": {"elements": [{"text_run": {"content": "old"}}]},
        },
    ]
    convert = ConvertResult(
        first_level_block_ids=["t1"],
        blocks=[
            {
                "block_id": "t1",
                "block_type": 31,
                "table": {"cells": [["cell1", "cell2"], ["cell3"]]},
            },
            {"block_id": "cell1", "block_type": 32, "children": []},
            {"block_id": "cell2", "block_type": 32, "children": []},
            {"block_id": "cell3", "block_type": 32, "children": []},
        ],
    )
    await service._apply_partial_update(
        document_id="doc-table",
        root_block_id="root",
        current_children=["c1"],
        current_blocks=current_blocks,
        convert=convert,
        user_id_type="open_id",
        force=True,
    )
    assert service.children_map is not None
    assert service.children_map.get("t1") == ["cell1", "cell2", "cell3"]


def test_sanitize_block_strips_table_cells() -> None:
    block = {
        "block_id": "tbl1",
        "block_type": BLOCK_TYPE_TABLE,
        "table": {
            "property": {
                "row_size": 2,
                "column_size": 2,
                "column_width": [365, 365],
                "merge_info": [{"row_span": 2, "col_span": 1}],
            },
            "cells": [["c1", "c2"], ["c3", "c4"]],
        },
        "children": ["c1", "c2", "c3", "c4"],
    }
    cleaned = DocxService._sanitize_block(block)
    assert "block_id" not in cleaned
    assert "children" not in cleaned
    assert "cells" not in cleaned["table"]
    assert "merge_info" not in cleaned["table"]["property"]
    assert cleaned["table"]["property"]["column_width"] == [365, 365]


def test_patch_table_properties_reshapes_flat_cells() -> None:
    convert = ConvertResult(
        first_level_block_ids=["t1"],
        blocks=[
            {
                "block_id": "t1",
                "block_type": BLOCK_TYPE_TABLE,
                "table": {
                    "cells": [
                        "row1colA",
                        "row1colB",
                        "row2colA",
                        "row2colB",
                    ]
                },
            },
        ],
    )
    markdown = "| a | b |\n| --- | --- |\n| 1 | 2 |"
    patched = _patch_table_properties(convert, markdown)
    table = next(block for block in patched.blocks if block.get("block_id") == "t1")["table"]
    assert table["cells"] == [["row1colA", "row1colB"], ["row2colA", "row2colB"]]
    assert table["property"]["row_size"] == 2
    assert table["property"]["column_size"] == 2


def test_patch_table_properties_leaves_table_cell_horizontal_alignment_default() -> None:
    convert = ConvertResult(
        first_level_block_ids=["t1", "outside"],
        blocks=[
            {
                "block_id": "t1",
                "block_type": BLOCK_TYPE_TABLE,
                "children": ["cell1", "cell2"],
                "table": {"cells": ["cell1", "cell2"]},
            },
            {"block_id": "cell1", "block_type": 32, "children": ["p1"]},
            {"block_id": "cell2", "block_type": 32, "children": ["p2"]},
            {
                "block_id": "p1",
                "block_type": 2,
                "text": {"elements": [{"text_run": {"content": "A"}}]},
            },
            {
                "block_id": "p2",
                "block_type": 2,
                "text": {"elements": [{"text_run": {"content": "B"}}]},
            },
            {
                "block_id": "outside",
                "block_type": 2,
                "text": {"elements": [{"text_run": {"content": "outside"}}]},
            },
        ],
    )

    patched = _patch_table_properties(convert, "| A | B |\n| --- | --- |")
    block_map = {block["block_id"]: block for block in patched.blocks}

    assert "style" not in block_map["p1"]["text"]
    assert "style" not in block_map["p2"]["text"]
    assert "style" not in block_map["outside"]["text"]


def test_patch_table_properties_overrides_narrow_convert_width() -> None:
    markdown = "\n".join(
        [
            "| 序号  | 《软件设计说明书 V1.4》存在的问题（评审意见）                                                 | 《软件设计说明书（修订版）》修订情况                                                                                     | 对应的章、节                   | 备注                        |",
            "| --- | ------------------------------------------------------------------------- | ------------------------------------------------------------------------------------------------------ | ------------------------ | ------------------------- |",
            "| 一   | **明良才：**                                                                  |                                                                                                        |                          |                           |",
            "| 1   | 进一步论证项目合同相关要求，对明确提出内容，应用充足支撑材料说明完成情况。                                     | 已完善。修订版补充合同约定内容与系统设计能力、验收支撑材料之间的承接关系，说明合同 5 大类建设内容如何通过 14 个系统模块、运行记录、模型调用记录、调度执行记录、节电报告、证据清单和审计日志进行支撑。 | 见 1.5、12.2               | 补充合同承接关系和证明路径。            |",
            "| 二   | **刘佳林：**                                                                  |                                                                                                        |                          |                           |",
            "| 1   | 加速卡之间通信时延问题。                                                              | 已完善。修订版明确加速卡之间通信时延作为训练/推理优化的重要考量因素，用于处理方式选择、运行结果解释和异常分析。                                               | 见 3.6、5.10.6             | 已纳入训练/推理优化说明和运行结果分析。      |",
            "| 2   | 完成任务编排带来的能耗提升。                                                            | 已在会议现场明确回复。任务编排优化通过基线运行与优化运行对比，体现为降低能耗、提高执行效率和降低电费成本；现有设计已覆盖执行时长、能耗、电费成本、性能指标和节电结果的对比口径。               | 见 5.10.2、5.10.5、8.9、12.5 | 以既有章节作为答复依据。              |",
            "| 3   | 避免用户确认，提升智能性。                                                             | 已完善。修订版明确单任务在默认规则、权限校验和约束校验通过后，可自动应用处理方式并形成执行安排；批量任务、任务集和算能协同调度方案因影响范围较大，仍需用户确认并保留审计记录。                | 见 5.3、5.12、8.3、8.7、10.1  | 区分单任务和批量任务确认边界，减少单任务重复确认。 |",
            "| 三   | **李永辉：**                                                                  |                                                                                                        |                          |                           |",
        ]
    )
    convert = ConvertResult(
        first_level_block_ids=["t1"],
        blocks=[
            {
                "block_id": "t1",
                "block_type": BLOCK_TYPE_TABLE,
                "table": {
                    "property": {
                        "row_size": 9,
                        "column_size": 5,
                        "column_width": [146, 146, 146, 146, 146],
                    }
                },
            }
        ],
    )

    patched = _patch_table_properties(convert, markdown)
    table = next(block for block in patched.blocks if block.get("block_id") == "t1")["table"]
    widths = table["property"]["column_width"]

    assert widths != [146, 146, 146, 146, 146]
    assert sum(widths) == _TABLE_PREFERRED_TOTAL_WIDTH
    assert widths[1] > widths[0]
    assert widths[2] > widths[0]


def test_patch_table_properties_caps_long_table_width_to_enable_wrapping() -> None:
    markdown = "\n".join(
        [
            "| 序号 | 修订意见 | 修订情况 | 章节 | 备注 |",
            "| --- | --- | --- | --- | --- |",
            "| 1 | 进一步论证项目合同相关要求，对明确提出内容，应用充足支撑材料说明完成情况。 | 已完善。修订版补充合同约定内容与系统设计能力、验收支撑材料之间的承接关系，说明合同建设内容如何通过系统模块、运行记录、模型调用记录、调度执行记录、节电报告、证据清单和审计日志进行支撑。 | 见 1.5、12.2 | 补充合同承接关系和证明路径。 |",
        ]
    )
    convert = ConvertResult(
        first_level_block_ids=["t1"],
        blocks=[
            {
                "block_id": "t1",
                "block_type": BLOCK_TYPE_TABLE,
                "table": {
                    "property": {
                        "row_size": 2,
                        "column_size": 5,
                        "column_width": [146, 146, 146, 146, 146],
                    }
                },
            }
        ],
    )

    patched = _patch_table_properties(convert, markdown)
    table = next(block for block in patched.blocks if block.get("block_id") == "t1")["table"]
    widths = table["property"]["column_width"]

    assert sum(widths) == _TABLE_PREFERRED_TOTAL_WIDTH
    assert max(widths) < _TABLE_MAX_TOTAL_WIDTH
    assert widths[1] > widths[0]
    assert widths[2] > widths[0]


def test_patch_table_properties_expands_common_tables_to_preferred_width() -> None:
    markdown = "\n\n".join(
        [
            "\n".join(
                [
                    "| 字段 | 说明 |",
                    "| --- | --- |",
                    "| 节电闭环验证工作台 | 单任务在不同资源、时间窗、运行配置或优化方式下的执行方式 |",
                ]
            ),
            "\n".join(
                [
                    "| 角色 | 章节 | 用途 |",
                    "| --- | --- | --- |",
                    "| 采集与模型服务集成人员 | 第 6 章、第 7 章、第 8 章、第 11 章、第 12 章 | 理解分层职责、模块边界、数据对象和接口契约 |",
                ]
            ),
        ]
    )
    convert = ConvertResult(
        first_level_block_ids=["t1", "t2"],
        blocks=[
            {
                "block_id": "t1",
                "block_type": BLOCK_TYPE_TABLE,
                "table": {
                    "property": {
                        "row_size": 2,
                        "column_size": 2,
                        "column_width": [365, 365],
                    }
                },
            },
            {
                "block_id": "t2",
                "block_type": BLOCK_TYPE_TABLE,
                "table": {
                    "property": {
                        "row_size": 2,
                        "column_size": 3,
                        "column_width": [244, 244, 244],
                    }
                },
            },
        ],
    )

    patched = _patch_table_properties(convert, markdown)
    block_map = {block["block_id"]: block for block in patched.blocks}
    first_widths = block_map["t1"]["table"]["property"]["column_width"]
    second_widths = block_map["t2"]["table"]["property"]["column_width"]

    assert sum(first_widths) == _TABLE_PREFERRED_TOTAL_WIDTH
    assert sum(second_widths) == _TABLE_PREFERRED_TOTAL_WIDTH
    assert first_widths[1] > first_widths[0]
    assert second_widths[1] > second_widths[0]


def test_patch_table_properties_keeps_multicolumn_tables_compact() -> None:
    markdown = "\n".join(
        [
            "| 序号 | 问题 | 修订情况 | 章节 | 备注 |",
            "| --- | --- | --- | --- | --- |",
            "| 1 | 进一步论证项目合同相关要求，对明确提出内容，应用充足支撑材料说明完成情况。 | 已完善。补充合同约定内容与系统设计能力、验收支撑材料之间的承接关系。 | 见 1.5、12.2 | 补充合同承接关系和证明路径。 |",
        ]
    )
    convert = ConvertResult(
        first_level_block_ids=["t1"],
        blocks=[
            {
                "block_id": "t1",
                "block_type": BLOCK_TYPE_TABLE,
                "table": {
                    "property": {
                        "row_size": 2,
                        "column_size": 5,
                        "column_width": [216, 216, 216, 216, 216],
                    }
                },
            }
        ],
    )

    patched = _patch_table_properties(convert, markdown)
    table = next(block for block in patched.blocks if block.get("block_id") == "t1")["table"]
    widths = table["property"]["column_width"]

    assert sum(widths) == _TABLE_PREFERRED_TOTAL_WIDTH
    assert sum(widths) < _TABLE_MAX_TOTAL_WIDTH
    assert widths[1] > widths[0]
    assert widths[2] > widths[0]


def test_patch_table_properties_matches_tables_by_document_order() -> None:
    markdown = "\n\n".join(
        [
            "\n".join(
                [
                    "| Long column | Tiny |",
                    "| --- | --- |",
                    "| 这是一段明显更长的中文内容用于撑开第一列 | x |",
                ]
            ),
            "\n".join(
                [
                    "| A | B |",
                    "| --- | --- |",
                    "| x | 这是一段明显更长的中文内容用于撑开第二列 |",
                ]
            ),
        ]
    )
    convert = ConvertResult(
        first_level_block_ids=["t1", "t2"],
        blocks=[
            {
                "block_id": "t2",
                "block_type": BLOCK_TYPE_TABLE,
                "table": {
                    "property": {
                        "row_size": 2,
                        "column_size": 2,
                        "column_width": [180, 180],
                    }
                },
            },
            {
                "block_id": "t1",
                "block_type": BLOCK_TYPE_TABLE,
                "table": {
                    "property": {
                        "row_size": 2,
                        "column_size": 2,
                        "column_width": [180, 180],
                    }
                },
            },
        ],
    )

    patched = _patch_table_properties(convert, markdown)
    block_map = {block["block_id"]: block for block in patched.blocks}

    assert block_map["t1"]["table"]["property"]["column_width"][0] > block_map["t1"]["table"]["property"]["column_width"][1]
    assert block_map["t2"]["table"]["property"]["column_width"][1] > block_map["t2"]["table"]["property"]["column_width"][0]


def test_patch_table_properties_adds_readable_column_width() -> None:
    convert = ConvertResult(
        first_level_block_ids=["t1"],
        blocks=[
            {
                "block_id": "t1",
                "block_type": BLOCK_TYPE_TABLE,
                "table": {"cells": ["row1colA", "row1colB"]},
            },
        ],
    )

    patched = _patch_table_properties(convert, "| a |\n| --- |\n| 1 |")
    table = next(block for block in patched.blocks if block.get("block_id") == "t1")["table"]
    prop = table["property"]

    assert prop["row_size"] == 2
    assert prop["column_size"] == 1
    assert prop["column_width"] == [600]


@pytest.mark.asyncio
async def test_convert_markdown_with_images_keeps_large_table_intact_for_row_insert_strategy() -> None:
    markdown = "\n".join(
        [
            "| H1 | H2 |",
            "| --- | --- |",
            *[f"| r{i}c1 | r{i}c2 |" for i in range(1, 13)],
        ]
    )
    client = FakeClient(
        [{"code": 0, "data": {"first_level_block_ids": [], "blocks": []}}]
    )
    service = DocxService(client=client)

    await service.convert_markdown_with_images(markdown, document_id="doc-table")

    convert_call = client.requests[0]
    assert convert_call[2]["json"]["content"].count("| H1 | H2 |") == 1


def test_sanitize_block_caps_large_table_rows_on_create() -> None:
    block = {
        "block_id": "t1",
        "block_type": BLOCK_TYPE_TABLE,
        "children": [f"c{i}" for i in range(24)],
        "table": {
            "cells": [[f"c{r}_{c}" for c in range(2)] for r in range(12)],
            "property": {
                "row_size": 12,
                "column_size": 2,
                "column_width": [365, 365],
            },
        },
    }

    cleaned = DocxService._sanitize_block(block)

    assert "children" not in cleaned
    assert "cells" not in cleaned["table"]
    assert cleaned["table"]["property"]["row_size"] == TABLE_BLOCK_CREATE_MAX_ROWS
    assert cleaned["table"]["property"]["column_width"] == [365, 365]


def test_split_large_markdown_tables_for_convert_repeats_header() -> None:
    markdown = "\n".join(
        [
            "# 标题",
            "",
            "| H1 | H2 |",
            "| --- | --- |",
            *[f"| r{i}c1 | r{i}c2 |" for i in range(1, 10)],
            "",
            "结尾",
        ]
    )

    normalized = _split_large_markdown_tables_for_convert(markdown)

    assert normalized.count("| H1 | H2 |") == 2
    assert "```" not in normalized
    chunks = normalized.split("| H1 | H2 |")
    assert "| r8c1 | r8c2 |" in chunks[1]
    assert "| r9c1 | r9c2 |" in chunks[2]


def test_has_markdown_table_exceeding_create_limit() -> None:
    within_limit = "\n".join(
        [
            "| H1 | H2 |",
            "| --- | --- |",
            *[f"| r{i}c1 | r{i}c2 |" for i in range(1, 8)],
        ]
    )
    over_limit = "\n".join(
        [
            "| H1 | H2 |",
            "| --- | --- |",
            *[f"| r{i}c1 | r{i}c2 |" for i in range(1, 10)],
        ]
    )

    assert has_markdown_table_exceeding_create_limit(within_limit) is False
    assert has_markdown_table_exceeding_create_limit(over_limit) is True


class LargeTableFillService(DocxService):
    def __init__(self, refreshed_blocks: list[dict]) -> None:
        super().__init__(client=FakeClient([]))
        self.refreshed_blocks = refreshed_blocks
        self.calls: list[tuple[str, str, dict]] = []

    async def list_blocks(self, document_id: str, user_id_type: str = "open_id"):
        self.calls.append(("GET_BLOCKS", document_id, {"user_id_type": user_id_type}))
        return self.refreshed_blocks

    async def _request_json(self, method: str, url: str, **kwargs):
        self.calls.append((method, url, kwargs))
        if method == "POST" and url.endswith("/children"):
            created = [
                {"block_id": f"created-{len(self.calls)}-{idx}"}
                for idx, _ in enumerate(kwargs["json"].get("children", []))
            ]
            return {"data": {"children": created}}
        return {"data": {}}


@pytest.mark.asyncio
async def test_populate_large_table_inserts_rows_and_removes_default_cell_paragraph() -> None:
    rows = 11
    cols = 2
    source_cells = [f"s{row}_{col}" for row in range(rows) for col in range(cols)]
    target_cells = [f"t{row}_{col}" for row in range(rows) for col in range(cols)]
    source_table = {
        "block_id": "source_table",
        "block_type": BLOCK_TYPE_TABLE,
        "children": source_cells,
        "table": {"property": {"row_size": rows, "column_size": cols}},
    }
    target_table = {
        "block_id": "new_table",
        "block_type": BLOCK_TYPE_TABLE,
        "children": target_cells[: TABLE_BLOCK_CREATE_MAX_ROWS * cols],
        "table": {
            "property": {
                "row_size": TABLE_BLOCK_CREATE_MAX_ROWS,
                "column_size": cols,
            }
        },
    }
    refreshed_blocks = [
        {
            "block_id": "new_table",
            "block_type": BLOCK_TYPE_TABLE,
            "children": target_cells,
            "table": {"property": {"row_size": rows, "column_size": cols}},
        },
        *[
            {"block_id": cell_id, "block_type": 32, "children": [f"default-{cell_id}"]}
            for cell_id in target_cells
        ],
    ]
    block_map: dict[str, dict] = {"source_table": source_table}
    children_map: dict[str, list[str]] = {"source_table": source_cells}
    for source_cell in source_cells:
        text_id = f"p-{source_cell}"
        block_map[source_cell] = {
            "block_id": source_cell,
            "block_type": 32,
            "children": [text_id],
            "table_cell": {},
        }
        block_map[text_id] = {
            "block_id": text_id,
            "block_type": 2,
            "text": {"elements": [{"text_run": {"content": source_cell}}]},
        }
        children_map[source_cell] = [text_id]
        children_map[text_id] = []

    service = LargeTableFillService(refreshed_blocks)

    await service._populate_table_cells(
        document_id="doc-table",
        table_block=target_table,
        source_table_block=source_table,
        block_map=block_map,
        children_map=children_map,
        user_id_type="open_id",
        image_paths=None,
        file_paths=None,
    )

    insert_row_calls = [
        call
        for call in service.calls
        if call[0] == "PATCH" and call[2].get("json", {}).get("insert_table_row")
    ]
    create_cell_calls = [
        call
        for call in service.calls
        if call[0] == "POST" and "/blocks/t" in call[1] and call[1].endswith("/children")
    ]
    cleanup_calls = [
        call
        for call in service.calls
        if call[0] == "DELETE" and call[1].endswith("/children/batch_delete")
    ]

    assert len(insert_row_calls) == rows - TABLE_BLOCK_CREATE_MAX_ROWS
    assert all(call[2]["json"]["insert_table_row"]["row_index"] == -1 for call in insert_row_calls)
    assert len(create_cell_calls) == rows * cols
    assert all(call[2]["json"]["index"] == 0 for call in create_cell_calls)
    assert len(cleanup_calls) == rows * cols
    assert all(call[2]["json"] == {"start_index": 1, "end_index": 2} for call in cleanup_calls)


@pytest.mark.asyncio
async def test_replace_document_content_populates_table_cells_without_creating_cells() -> None:
    responses = [
        {
            "code": 0,
            "data": {
                "items": [{"block_id": "root", "block_type": 1, "children": []}],
                "has_more": False,
            },
        },
        {
            "code": 0,
            "data": {
                "first_level_block_ids": ["t1"],
                "blocks": [
                    {
                        "block_id": "t1",
                        "block_type": 31,
                        "children": ["c1", "c2"],
                        "table": {"property": {"row_size": 1, "column_size": 2}},
                    },
                    {
                        "block_id": "c1",
                        "block_type": 32,
                        "children": ["p1"],
                        "table_cell": {},
                    },
                    {
                        "block_id": "c2",
                        "block_type": 32,
                        "children": ["p2"],
                        "table_cell": {},
                    },
                    {
                        "block_id": "p1",
                        "block_type": 2,
                        "text": {"elements": [{"text_run": {"content": "A"}}]},
                    },
                    {
                        "block_id": "p2",
                        "block_type": 2,
                        "text": {"elements": [{"text_run": {"content": "B"}}]},
                    },
                ],
            },
        },
        {
            "code": 0,
            "data": {
                "children": [
                    {
                        "block_id": "new_table",
                        "block_type": 31,
                        "children": ["cellA", "cellB"],
                        "table": {"property": {"row_size": 1, "column_size": 2}},
                    }
                ]
            },
        },
        {"code": 0, "data": {"children": [{"block_id": "np1"}]}},
        {"code": 0, "data": {}},
        {"code": 0, "data": {"children": [{"block_id": "np2"}]}},
        {"code": 0, "data": {}},
    ]
    client = FakeClient(responses)
    service = DocxService(client=client)

    await service.replace_document_content("doc-table", "| A | B |", update_mode="full")

    urls = [req[1] for req in client.requests]
    create_call = next(req for req in client.requests if req[1].endswith("/blocks/root/children"))
    table_payload = create_call[2]["json"]["children"][0]["table"]
    assert table_payload["property"]["row_size"] == 1
    assert table_payload["property"]["column_size"] == 2
    assert table_payload["property"]["column_width"] == [366, 366]
    assert "cells" not in table_payload
    assert any(url.endswith("/blocks/cellA/children/batch_delete") for url in urls)
    assert any(url.endswith("/blocks/cellB/children/batch_delete") for url in urls)
    assert any(url.endswith("/blocks/cellA/children") for url in urls)
    assert any(url.endswith("/blocks/cellB/children") for url in urls)
    assert not any(url.endswith("/blocks/new_table/children") for url in urls)


@pytest.mark.asyncio
async def test_replace_document_content_falls_back_to_plain_text_when_table_create_invalid() -> None:
    class TableFallbackService(DocxService):
        def __init__(self) -> None:
            super().__init__(client=FakeClient([]))
            self.calls: list[tuple[str, str, dict]] = []
            self.convert_contents: list[str] = []

        async def _request_json(self, method: str, url: str, **kwargs):
            self.calls.append((method, url, kwargs))
            if method == "GET" and url.endswith("/open-apis/docx/v1/documents/doc-fallback/blocks"):
                return {
                    "data": {
                        "items": [{"block_id": "root", "block_type": 1, "children": []}],
                        "has_more": False,
                    }
            }
            if method == "POST" and url.endswith("/open-apis/docx/v1/documents/blocks/convert"):
                content = kwargs["json"]["content"]
                self.convert_contents.append(content)
                return {
                    "data": {
                        "first_level_block_ids": ["t1"],
                        "blocks": [
                            {
                                "block_id": "t1",
                                "block_type": 31,
                                "children": ["c1", "c2"],
                                "table": {"property": {"row_size": 1, "column_size": 2}},
                            },
                            {"block_id": "c1", "block_type": 32, "children": ["p1"], "table_cell": {}},
                            {"block_id": "c2", "block_type": 32, "children": ["p2"], "table_cell": {}},
                            {"block_id": "p1", "block_type": 2, "text": {"elements": [{"text_run": {"content": "A"}}]}},
                            {"block_id": "p2", "block_type": 2, "text": {"elements": [{"text_run": {"content": "B"}}]}},
                        ],
                    }
                }
            if method == "POST" and url.endswith("/open-apis/docx/v1/documents/doc-fallback/blocks/root/children"):
                child = kwargs["json"]["children"][0]
                if child.get("block_type") == 31:
                    request = httpx.Request(method, url)
                    response = httpx.Response(
                        400,
                        json={"code": 1770001, "msg": "invalid param"},
                        request=request,
                    )
                    raise httpx.HTTPStatusError("invalid", request=request, response=response)
                return {"data": {"children": [{"block_id": "ok1"}]}}
            raise AssertionError(f"unexpected call: {method} {url}")

    service = TableFallbackService()

    await service.replace_document_content("doc-fallback", "| A | B |\n| --- | --- |\n| 1 | 2 |", update_mode="full")

    root_creates = [
        call for call in service.calls
        if call[0] == "POST"
        and call[1].endswith("/open-apis/docx/v1/documents/doc-fallback/blocks/root/children")
    ]
    assert len(root_creates) == 2
    assert root_creates[0][2]["json"]["children"][0]["block_type"] == 31
    assert root_creates[1][2]["json"]["children"][0]["block_type"] == 2
    assert all(not content.startswith("```markdown") for content in service.convert_contents)


@pytest.mark.asyncio
async def test_delete_children_batches_large_range() -> None:
    responses = [
        {"code": 0, "data": {"document_revision_id": 1}},
        {"code": 0, "data": {"document_revision_id": 1}},
        {"code": 0, "data": {"document_revision_id": 1}},
    ]
    client = FakeClient(responses)
    service = DocxService(client=client)

    await service.delete_children("doc-batch", "root", start_index=0, end_index=120)

    assert len(client.requests) == 3
    payloads = [req[2]["json"] for req in client.requests]
    assert payloads[0] == {"start_index": 70, "end_index": 120}
    assert payloads[1] == {"start_index": 20, "end_index": 70}
    assert payloads[2] == {"start_index": 0, "end_index": 20}


def test_replace_placeholders_keeps_list_text_and_appends_image(tmp_path) -> None:
    image_path = tmp_path / "inline.png"
    image_path.write_bytes(b"img")
    placeholder = "[[LARKSYNC_IMAGE:test-inline]]"
    convert = ConvertResult(
        first_level_block_ids=["b1"],
        blocks=[
            {
                "block_id": "b1",
                "block_type": 12,
                "bullet": {
                    "elements": [
                        {
                            "text_run": {
                                "content": f"客户回复\n{placeholder}",
                                "text_element_style": {
                                    "bold": False,
                                    "inline_code": False,
                                    "italic": False,
                                    "strikethrough": False,
                                    "underline": False,
                                },
                            }
                        }
                    ]
                },
            }
        ],
    )
    service = DocxService(client=FakeClient([]))
    patched = service._replace_placeholders_with_images(
        convert,
        placeholders={placeholder: "assets/inline.png"},
        image_paths={placeholder: image_path},
    )

    block_map = {block["block_id"]: block for block in patched.blocks}
    parser = DocxParser(patched.blocks)
    assert block_map["b1"]["block_type"] == 12
    assert parser.text_from_block(block_map["b1"]) == "客户回复"
    assert patched.first_level_block_ids == ["b1"]
    image_id = block_map["b1"]["children"][0]
    assert block_map[image_id]["block_type"] == BLOCK_TYPE_IMAGE
    assert all("LARKSYNC_IMAGE" not in str(block) for block in patched.blocks)


def test_replace_placeholders_turns_empty_list_item_into_image(tmp_path) -> None:
    image_path = tmp_path / "list.png"
    image_path.write_bytes(b"img")
    placeholder = "[[LARKSYNC_IMAGE:list-only]]"
    convert = ConvertResult(
        first_level_block_ids=["b1"],
        blocks=[
            {
                "block_id": "b1",
                "block_type": 12,
                "bullet": {
                    "elements": [
                        {
                            "text_run": {
                                "content": placeholder,
                                "text_element_style": {
                                    "bold": False,
                                    "inline_code": False,
                                    "italic": False,
                                    "strikethrough": False,
                                    "underline": False,
                                },
                            }
                        }
                    ]
                },
            }
        ],
    )
    service = DocxService(client=FakeClient([]))
    patched = service._replace_placeholders_with_images(
        convert,
        placeholders={placeholder: "assets/list.png"},
        image_paths={placeholder: image_path},
    )

    block_map = {block["block_id"]: block for block in patched.blocks}
    assert len(patched.first_level_block_ids) == 1
    assert block_map["b1"]["block_type"] == BLOCK_TYPE_IMAGE


def test_replace_placeholders_turns_pure_text_into_image_blocks(tmp_path) -> None:
    image_a = tmp_path / "a.png"
    image_b = tmp_path / "b.png"
    image_a.write_bytes(b"a")
    image_b.write_bytes(b"b")
    placeholder_a = "[[LARKSYNC_IMAGE:hash-a]]"
    placeholder_b = "[[LARKSYNC_IMAGE:hash-b]]"
    convert = ConvertResult(
        first_level_block_ids=["t1"],
        blocks=[
            {
                "block_id": "t1",
                "block_type": 2,
                "text": {
                    "elements": [
                        {
                            "text_run": {
                                "content": f"{placeholder_a}\n{placeholder_b}",
                                "text_element_style": {
                                    "bold": False,
                                    "inline_code": False,
                                    "italic": False,
                                    "strikethrough": False,
                                    "underline": False,
                                },
                            }
                        }
                    ]
                },
            }
        ],
    )
    service = DocxService(client=FakeClient([]))
    patched = service._replace_placeholders_with_images(
        convert,
        placeholders={
            placeholder_a: "assets/a.png",
            placeholder_b: "assets/b.png",
        },
        image_paths={
            placeholder_a: image_a,
            placeholder_b: image_b,
        },
    )

    block_map = {block["block_id"]: block for block in patched.blocks}
    assert patched.first_level_block_ids[0] == "t1"
    assert len(patched.first_level_block_ids) == 2
    first = patched.first_level_block_ids[0]
    second = patched.first_level_block_ids[1]
    assert block_map[first]["block_type"] == BLOCK_TYPE_IMAGE
    assert block_map[second]["block_type"] == BLOCK_TYPE_IMAGE
    assert all("LARKSYNC_IMAGE" not in str(block) for block in patched.blocks)


def test_replace_placeholders_in_text_inserts_image_sibling(tmp_path) -> None:
    image_path = tmp_path / "text.png"
    image_path.write_bytes(b"img")
    placeholder = "[[LARKSYNC_IMAGE:text-inline]]"
    convert = ConvertResult(
        first_level_block_ids=["t1"],
        blocks=[
            {
                "block_id": "t1",
                "block_type": 2,
                "text": {
                    "elements": [
                        {
                            "text_run": {
                                "content": f"前缀 {placeholder} 后缀",
                                "text_element_style": {
                                    "bold": False,
                                    "inline_code": False,
                                    "italic": False,
                                    "strikethrough": False,
                                    "underline": False,
                                },
                            }
                        }
                    ]
                },
            }
        ],
    )
    service = DocxService(client=FakeClient([]))
    patched = service._replace_placeholders_with_images(
        convert,
        placeholders={placeholder: "assets/text.png"},
        image_paths={placeholder: image_path},
    )

    block_map = {block["block_id"]: block for block in patched.blocks}
    parser = DocxParser(patched.blocks)
    assert parser.text_from_block(block_map["t1"]) == "前缀  后缀"
    assert len(patched.first_level_block_ids) == 2
    image_id = patched.first_level_block_ids[1]
    assert block_map[image_id]["block_type"] == BLOCK_TYPE_IMAGE
