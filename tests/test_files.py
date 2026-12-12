import hashlib
import json
from urllib.parse import parse_qs

import httpx
import pytest
from fastmcp import Client
from fastmcp.exceptions import ToolError

from zotero_mcp.server import mcp

pytestmark = pytest.mark.asyncio

CONTENT = b"%PDF-1.6\x00\xff\n"
MD5 = hashlib.md5(CONTENT, usedforsecurity=False).hexdigest()
AUTH = {
    "url": "https://storage.example/upload?signature=hidden",
    "prefix": "--upload\r\n",
    "suffix": "\r\n--upload--",
    "contentType": "multipart/form-data; boundary=upload",
    "uploadKey": "upload-key",
}


async def test_create_and_upload_attachment(authenticated, tmp_path):
    requests, responses = authenticated
    file = tmp_path / "café & tea.pdf"
    file.write_bytes(CONTENT)
    template = {
        "itemType": "attachment",
        "linkMode": "imported_file",
        "md5": None,
        "mtime": None,
    }
    responses.extend(
        [
            httpx.Response(200, json=template),
            httpx.Response(200, json={"successful": {"0": {"key": "FILE2345"}}}),
            httpx.Response(200, json=AUTH),
            httpx.Response(201),
            httpx.Response(204, headers={"Zotero-Library-Version": "8"}),
        ]
    )
    async with Client(mcp) as client:
        result = await client.call_tool(
            "upload_attachment",
            {"file_path": str(file), "parent_key": "BKAA2345", "group_id": 55},
        )
    assert result.structured_content["library_version"] == 8
    assert result.structured_content["attachment_key"] == "FILE2345"
    assert "upload-key" not in str(result.content)
    template_request, create, authorize, store, register = requests
    assert template_request.url.params["linkMode"] == "imported_file"
    assert create.url.path == "/groups/55/items"
    assert len(create.headers["Zotero-Write-Token"]) == 32
    (item,) = json.loads(create.content)
    assert item["parentItem"] == "BKAA2345"
    assert item["contentType"] == "application/pdf"
    assert item["md5"] is None and item["mtime"] is None
    assert authorize.url.path == register.url.path == "/groups/55/items/FILE2345/file"
    assert (
        authorize.headers["If-None-Match"] == register.headers["If-None-Match"] == "*"
    )
    assert parse_qs(authorize.content.decode()) == {
        "filename": [file.name],
        "md5": [MD5],
        "filesize": [str(len(CONTENT))],
        "mtime": [str(file.stat().st_mtime_ns // 1_000_000)],
    }
    assert store.method == "POST"
    assert str(store.url) == AUTH["url"]
    assert store.content == AUTH["prefix"].encode() + CONTENT + AUTH["suffix"].encode()
    assert int(store.headers["content-length"]) == len(store.content)
    assert store.headers["content-type"] == AUTH["contentType"]
    assert "Zotero-API-Key" not in store.headers
    assert register.headers["Zotero-API-Key"] == "private-key"
    assert register.content == b"upload=upload-key"


async def test_existing_file_deduplication_and_diff(authenticated, tmp_path):
    requests, responses = authenticated
    file = tmp_path / "doc.pdf"
    file.write_bytes(CONTENT)
    diff = tmp_path / "patch"
    diff.write_bytes(b"\x00diff\xab")
    responses.extend(
        [
            httpx.Response(
                200, json={"exists": 1}, headers={"Last-Modified-Version": "4"}
            ),
            httpx.Response(200, json=AUTH),
            httpx.Response(204),
        ]
    )
    args = {
        "file_path": str(file),
        "attachment_key": "FILE2345",
        "previous_md5": "a" * 32,
    }
    async with Client(mcp) as client:
        result = await client.call_tool("upload_attachment", args)
        assert result.structured_content["transfer"] == "deduplicated"
        assert len(requests) == 1
        await client.call_tool(
            "upload_attachment", {**args, "diff_path": str(diff), "algorithm": "bsdiff"}
        )
    assert all(r.headers["If-Match"] == "a" * 32 for r in requests)
    assert all("If-None-Match" not in r.headers for r in requests)
    assert requests[2].method == "PATCH"
    assert requests[2].content == diff.read_bytes()
    assert dict(requests[2].url.params) == {
        "algorithm": "bsdiff",
        "upload": "upload-key",
    }
    assert len(requests) == 3


@pytest.mark.parametrize("changed", [True, False])
async def test_patch_failure_rechecks_hash_before_full_upload(
    authenticated, tmp_path, changed
):
    requests, responses = authenticated
    file = tmp_path / "doc.pdf"
    file.write_bytes(CONTENT)
    diff = tmp_path / "delta"
    diff.write_bytes(b"diff")
    original = "a" * 32
    responses.extend(
        [
            httpx.Response(200, json=AUTH),
            httpx.Response(500),
            httpx.Response(
                200, json={"data": {"md5": "b" * 32 if changed else original}}
            ),
            httpx.Response(201),
            httpx.Response(204),
        ]
    )
    args = {
        "file_path": str(file),
        "attachment_key": "FILE2345",
        "previous_md5": original,
        "diff_path": str(diff),
    }
    async with Client(mcp) as client:
        if changed:
            with pytest.raises(ToolError, match="File changed"):
                await client.call_tool("upload_attachment", args)
            assert len(requests) == 3
            return
        result = await client.call_tool("upload_attachment", args)
    assert result.structured_content["patch_status"] == 500
    assert result.structured_content["transfer"] == "full"
    assert requests[2].url.path == "/users/42/items/FILE2345"
    assert CONTENT in requests[3].content
    assert requests[4].headers["If-Match"] == original


async def test_failed_storage_upload_is_not_registered(authenticated, tmp_path):
    requests, responses = authenticated
    file = tmp_path / "doc.pdf"
    file.write_bytes(CONTENT)
    responses.extend(
        [
            httpx.Response(
                200, json={"itemType": "attachment", "linkMode": "imported_url"}
            ),
            httpx.Response(200, json={"success": {"0": "FILE2345"}}),
            httpx.Response(200, json=AUTH),
            httpx.Response(403, text="hidden"),
        ]
    )
    async with Client(mcp) as client:
        with pytest.raises(ToolError, match="FILE2345") as error:
            await client.call_tool(
                "upload_attachment",
                {
                    "file_path": str(file),
                    "source_url": "https://example.org/doc.pdf",
                },
            )
    assert "hidden" not in str(error.value)
    assert len(requests) == 4
    assert json.loads(requests[1].content)[0]["url"] == "https://example.org/doc.pdf"


@pytest.mark.parametrize("storage_headers", [{"ETag": f'"{MD5}"'}, {}])
async def test_download_rechecks_checksum_and_restores_mtime(
    authenticated, tmp_path, storage_headers
):
    requests, responses = authenticated
    item = {"itemType": "attachment", "filename": "doc.pdf", "mtime": "1700000000123"}
    responses.extend(
        [
            httpx.Response(200, json={"data": {**item, "md5": "stale"}}),
            httpx.Response(
                302,
                headers={
                    "Location": "https://storage.example/file",
                    "Zotero-File-MD5": MD5,
                },
            ),
            httpx.Response(200, content=CONTENT, headers=storage_headers),
            httpx.Response(200, json={"data": {**item, "md5": MD5}}),
        ]
    )
    async with Client(mcp) as client:
        result = await client.call_tool(
            "download_attachment",
            {"directory": str(tmp_path), "attachment_key": "FILE2345"},
        )
    assert result.structured_content["previous_md5"] == MD5
    assert "Zotero-API-Key" not in requests[2].headers
    file = tmp_path / "doc.pdf"
    assert file.read_bytes() == CONTENT
    assert file.stat().st_mtime_ns // 1_000_000 == int(item["mtime"])


@pytest.mark.parametrize(
    ("filename", "body", "error"),
    [
        ("../escape", CONTENT, "filename"),
        ("doc.pdf", CONTENT, "already exists"),
        ("bad.pdf", b"corrupt", "MD5"),
    ],
)
async def test_download_never_publishes_invalid_files(
    authenticated, tmp_path, filename, body, error
):
    _, responses = authenticated
    item = {
        "itemType": "attachment",
        "filename": filename,
        "mtime": 1700000000123,
        "md5": MD5,
    }
    responses.extend(
        [
            httpx.Response(200, json={"data": item}),
            httpx.Response(200, content=body, headers={"ETag": MD5}),
        ]
    )
    original = tmp_path / "doc.pdf"
    original.write_bytes(b"original")
    async with Client(mcp) as client:
        with pytest.raises(ToolError, match=error):
            await client.call_tool(
                "download_attachment",
                {"directory": str(tmp_path), "attachment_key": "FILE2345"},
            )
    assert list(tmp_path.iterdir()) == [original]
    assert original.read_bytes() == b"original"
