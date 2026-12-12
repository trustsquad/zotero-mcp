import json
import re

import httpx
import pytest
from fastmcp import Client
from fastmcp.exceptions import ToolError

from zotero_mcp.server import mcp

pytestmark = pytest.mark.asyncio


async def test_batch_creation_preserves_indexes_and_parent_order(authenticated):
    requests, responses = authenticated
    report = {
        "successful": {"0": {"key": "BBBB2345", "version": 5}},
        "unchanged": {},
        "failed": {"1": {"code": 400, "message": "Invalid field"}},
    }
    responses.append(
        httpx.Response(200, json=report, headers={"Last-Modified-Version": "5"})
    )
    async with Client(mcp) as client:
        keys = await client.call_tool("generate_object_keys", {"count": 2})
        parent, child = json.loads(keys.content[0].text)
        assert re.fullmatch(r"[23456789ABCDEFGHIJKLMNPQRSTUVWXYZ]{8}", parent)
        objects = [
            {"itemType": "book", "key": parent, "title": "Title"},
            {"itemType": "note", "key": child, "parentItem": parent, "note": "Hello"},
        ]
        result = await client.call_tool(
            "write_objects", {"resource": "items", "objects": objects, "group_id": 25}
        )
    (request,) = requests
    assert request.method == "POST"
    assert request.url.path == "/groups/25/items"
    submitted = json.loads(request.content)
    assert [obj["key"] for obj in submitted] == [parent, child]
    assert submitted[1]["parentItem"] == parent
    assert all(obj["version"] == 0 for obj in submitted)
    assert "Zotero-Write-Token" not in request.headers
    assert result.structured_content == {**report, "library_version": 5}


async def test_unversioned_creation_reuses_explicit_token(authenticated):
    requests, responses = authenticated
    responses.extend(
        [httpx.Response(200, json={"success": {"0": "ABCD2345"}}), httpx.Response(412)]
    )
    args = {"resource": "collections", "objects": [{"name": "Reading list"}]}
    async with Client(mcp) as client:
        result = await client.call_tool("write_objects", args)
        token = result.structured_content["write_token"]
        assert re.fullmatch(r"[a-f0-9]{32}", token)
        with pytest.raises(ToolError, match="412"):
            await client.call_tool("write_objects", {**args, "write_token": token})
    assert all(r.headers["Zotero-Write-Token"] == token for r in requests)


async def test_versioned_writes_do_not_send_tokens(authenticated):
    requests, responses = authenticated
    responses.extend(
        [
            httpx.Response(200, json={"unchanged": {"0": "ABCD2345"}}),
            httpx.Response(200, json={"successful": {"0": {"key": "ABCD2345"}}}),
            httpx.Response(204, headers={"Last-Modified-Version": "9"}),
            httpx.Response(200),
            httpx.Response(412),
        ]
    )
    collection = {
        "key": "ABCD2345",
        "version": 7,
        "name": "Notes",
        "parentCollection": False,
    }
    record = {"data": collection, "links": {}}
    async with Client(mcp) as client:
        await client.call_tool(
            "write_objects", {"resource": "collections", "objects": [record]}
        )
        await client.call_tool(
            "write_objects",
            {
                "resource": "searches",
                "library_version": 8,
                "objects": [{"key": "ABCD2345", "name": "New name"}],
            },
        )
        patch = {
            "resource": "items",
            "key": "BOOK2345",
            "version": 2,
            "data": {"collections": []},
        }
        result = await client.call_tool("update_object", patch)
        assert result.structured_content["version"] == 9
        await client.call_tool(
            "update_object",
            {
                "resource": "collections",
                "key": "ABCD2345",
                "version": 7,
                "replace": True,
                "data": record,
            },
        )
        with pytest.raises(ToolError, match="412"):
            await client.call_tool("update_object", patch)
    assert all("Zotero-Write-Token" not in r.headers for r in requests)
    assert json.loads(requests[0].content) == [collection]
    assert requests[1].headers["If-Unmodified-Since-Version"] == "8"
    assert requests[2].headers["If-Unmodified-Since-Version"] == "2"
    assert requests[2].method == "PATCH"
    assert json.loads(requests[2].content) == {"collections": []}
    assert requests[3].method == "PUT"
    assert json.loads(requests[3].content) == collection
    assert len(requests) == 5


async def test_delete_uses_object_or_library_version(authenticated):
    requests, responses = authenticated
    responses.extend(httpx.Response(204) for _ in range(5))
    async with Client(mcp) as client:
        await client.call_tool(
            "delete_object", {"resource": "items", "key": "ABCD2345", "version": 4}
        )
        for resource in ("collections", "items", "searches"):
            await client.call_tool(
                "delete_objects",
                {
                    "resource": resource,
                    "keys": ["ABCD2345", "BBCC2345"],
                    "library_version": 12,
                },
            )
        await client.call_tool(
            "delete_tags", {"tags": ["R&D", "a + b"], "library_version": 12}
        )
    assert all(r.method == "DELETE" for r in requests)
    assert requests[0].url.path == "/users/42/items/ABCD2345"
    assert requests[0].headers["If-Unmodified-Since-Version"] == "4"
    for r, param in zip(
        requests[1:4], ["collectionKey", "itemKey", "searchKey"], strict=True
    ):
        assert r.url.params[param] == "ABCD2345,BBCC2345"
    assert all(r.headers["If-Unmodified-Since-Version"] == "12" for r in requests[1:])
    assert requests[-1].url.params["tag"] == "R&D || a + b"


async def test_invalid_or_unauthenticated_writes_do_not_reach_zotero(api):
    requests, _ = api
    async with Client(mcp) as client:
        for tool, args in [
            ("delete_tags", {"tags": ["a || b"], "library_version": 3}),
            (
                "write_objects",
                {"resource": "items", "objects": [{"itemType": "book"}] * 51},
            ),
            (
                "delete_objects",
                {"resource": "collections", "keys": [], "library_version": 3},
            ),
            (
                "update_object",
                {"resource": "items", "key": "ABCD2345", "data": {"title": "Hi"}},
            ),
        ]:
            with pytest.raises(ToolError):
                await client.call_tool(tool, {**args, "group_id": 7})
        with pytest.raises(ToolError, match="ZOTERO_API_KEY"):
            await client.call_tool(
                "write_objects",
                {
                    "resource": "collections",
                    "objects": [{"name": "new"}],
                    "group_id": 7,
                },
            )
    assert not requests
