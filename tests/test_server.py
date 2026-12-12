import httpx
import pytest
from fastmcp import Client
from fastmcp.exceptions import ToolError

from zotero_mcp import server

pytestmark = pytest.mark.asyncio


async def test_empty_tag_search_with_blank_total(api):
    _, responses = api
    responses.append(httpx.Response(200, json=[], headers={"Total-Results": ""}))
    async with Client(server.mcp) as client:
        page = await client.call_tool("list_tags", {"group_id": 25, "query": "absent"})
    assert page.structured_content["total"] == 0
    assert page.structured_content["next_start"] is None


async def test_key_only_search_and_pagination(api, monkeypatch):
    requests, responses = api
    key = "test-key-not-for-output"
    monkeypatch.setenv("ZOTERO_API_KEY", key)
    item = {
        "data": {"key": "ABCD1234", "title": "Café", "abstractNote": "Long text"},
        "meta": {"creatorSummary": "Lee"},
    }
    headers = {"Total-Results": "2", "Last-Modified-Version": "19"}
    responses.extend(
        [
            httpx.Response(200, json={"userID": 42, "key": key}),
            httpx.Response(200, json=[item], headers=headers),
            httpx.Response(200, json=[item], headers=headers),
        ]
    )
    args = {
        "query": "Café & tea",
        "tags": ["in progress", "-read"],
        "collection_key": "AAAA2222",
        "limit": 1,
    }
    async with Client(server.mcp) as client:
        page = await client.call_tool("search_items", args)
        assert page.structured_content == {
            "results": [{"key": "ABCD1234", "title": "Café", "creatorSummary": "Lee"}],
            "total": 2,
            "next_start": 1,
            "library_version": 19,
        }
        assert key not in str(page.content)
        last = await client.call_tool(
            "search_items", {**args, "start": 1, "full": True}
        )
        assert last.structured_content["results"] == [item]
        assert last.structured_content["next_start"] is None

    assert [r.url.path for r in requests] == [
        "/keys/current",
        "/users/42/collections/AAAA2222/items/top",
        "/users/42/collections/AAAA2222/items/top",
    ]
    for r in requests:
        assert r.method == "GET"
        assert r.url.scheme == "https" and r.url.host == "api.zotero.org"
        assert r.headers["Zotero-API-Version"] == "3"
        assert r.headers["Zotero-API-Key"] == key
        assert key not in str(r.url)
    params = requests[-1].url.params
    assert params.get_list("tag") == args["tags"]
    assert params["q"] == args["query"]
    assert params["start"] == "1"


async def test_public_group_and_attachment_text(api):
    requests, responses = api
    responses.extend(
        [
            httpx.Response(200, json={"content": "αβγδε", "indexedPages": 2}),
            httpx.Response(404),
        ]
    )
    args = {"group_id": 25, "attachment_key": "ABCD2345", "offset": 1, "length": 2}
    async with Client(server.mcp) as client:
        result = await client.call_tool("get_fulltext", args)
        assert result.structured_content == {
            "content": "βγ",
            "indexedPages": 2,
            "total_chars": 5,
            "next_offset": 3,
        }
        with pytest.raises(ToolError, match="No synced full text"):
            await client.call_tool("get_fulltext", args)
    assert requests[0].url.path == "/groups/25/items/ABCD2345/fulltext"
    assert "Zotero-API-Key" not in requests[0].headers


async def test_bibliography_and_machine_export(api, monkeypatch):
    requests, responses = api
    monkeypatch.setenv("ZOTERO_GROUP_ID", "72")
    responses.extend(
        [
            httpx.Response(200, text="<div>Lee</div>"),
            httpx.Response(200, text="@book{lee}"),
        ]
    )
    args = {"item_keys": ["ABCD2345", "BQWE2345"]}
    async with Client(server.mcp) as client:
        bib = await client.call_tool("export_items", {**args, "format": "bib"})
        assert bib.content[0].text == "<div>Lee</div>"
        await client.call_tool("export_items", {**args, "group_id": 73})
    assert requests[0].url.path == "/groups/72/items"
    assert requests[1].url.path == "/groups/73/items"
    assert requests[0].url.params["style"] == "apa"
    assert "limit" not in requests[0].url.params
    assert dict(requests[1].url.params) == {
        "format": "bibtex",
        "itemKey": "ABCD2345,BQWE2345",
        "limit": "2",
    }


async def test_invalid_inputs_do_not_send_requests(api):
    requests, _ = api
    async with Client(server.mcp) as client:
        with pytest.raises(ToolError, match="ZOTERO_USER_ID"):
            await client.call_tool("search_items", {})
        for tool, args in [
            ("get_item", {"item_key": "../keys/current"}),
            ("list_collections", {"limit": 101}),
            ("search_items", {"scope": "trash", "collection_key": "ABCD2345"}),
            ("export_items", {"item_keys": []}),
        ]:
            with pytest.raises(ToolError):
                await client.call_tool(tool, {**args, "group_id": 42})
    assert not requests


async def test_errors_do_not_leak_response_or_follow_redirects(api, monkeypatch):
    requests, responses = api
    monkeypatch.setenv("ZOTERO_API_KEY", "secret")
    monkeypatch.setenv("ZOTERO_USER_ID", "42")
    responses.extend(
        [
            httpx.Response(302, headers={"Location": "https://example.org/"}),
            httpx.Response(403, text="Rejected key: secret"),
        ]
    )
    async with Client(server.mcp) as client:
        for message in ("HTTP 302", "denied access"):
            with pytest.raises(ToolError, match=message) as error:
                await client.call_tool("list_groups", {})
            assert "secret" not in str(error.value)
    assert len(requests) == 2
    assert all(r.url.host == "api.zotero.org" for r in requests)


async def test_backoff_is_shared_between_tools(api, monkeypatch):
    requests, responses = api
    monkeypatch.setenv("ZOTERO_USER_ID", "42")
    now = 100
    monkeypatch.setattr("zotero_mcp.client.monotonic", lambda: now)
    responses.extend(
        [
            httpx.Response(
                200, json=[], headers={"Total-Results": "0", "Backoff": "5"}
            ),
            httpx.Response(429, headers={"Retry-After": "30"}),
            httpx.Response(200, json=[], headers={"Total-Results": "0"}),
        ]
    )
    async with Client(server.mcp) as client:
        await client.call_tool("list_tags", {})
        with pytest.raises(ToolError, match="5s"):
            await client.call_tool("search_items", {})
        now += 5
        with pytest.raises(ToolError, match="HTTP 429"):
            await client.call_tool("search_items", {})
        now += 10
        with pytest.raises(ToolError, match="20s"):
            await client.call_tool("list_tags", {})
        now += 20
        await client.call_tool("list_tags", {})
    assert len(requests) == 3
