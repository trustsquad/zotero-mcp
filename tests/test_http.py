import asyncio
import base64
import hashlib
import json
import sys
from contextlib import asynccontextmanager
from unittest.mock import patch
from urllib.parse import parse_qs, urlencode, urlsplit

import httpx
import pytest
from fastmcp import FastMCP, settings

from zotero_mcp import auth, cli, http_files
from zotero_mcp.http_auth import ZoteroOAuth
from zotero_mcp.server import create_server

ORIGIN = "http://127.0.0.1:8888"
CLIENT_CALLBACK = "http://localhost:4217/oauth/callback"


@pytest.fixture
def zotero(monkeypatch, tmp_path):
    monkeypatch.setattr(settings, "home", tmp_path)
    monkeypatch.setenv("ZOTERO_CLIENT_KEY", "app")
    monkeypatch.setenv("ZOTERO_CLIENT_SECRET", "app-secret")
    monkeypatch.setenv("ZOTERO_API_KEY", "never-use")
    monkeypatch.setenv("ZOTERO_USER_ID", "invalid")
    monkeypatch.setenv("ZOTERO_GROUP_ID", "123")
    issued = []
    revoked = set()

    async def exchange(self, request):
        if request.method == "GET":
            assert str(request.url) == "https://api.zotero.org/keys/current"
            key = request.headers["Zotero-API-Key"]
            if key in revoked:
                return httpx.Response(403)
            assert key.startswith("private-")
            return httpx.Response(
                200, json={"userID": int(key.removeprefix("private-")), "key": key}
            )
        assert request.method == "POST"
        form = parse_qs(request.content.decode())
        assert form["oauth_consumer_key"] == ["app"]
        assert form["oauth_signature_method"] == ["HMAC-SHA1"]
        assert form["oauth_signature"]
        assert b"app-secret" not in request.content
        if str(request.url) == auth.REQUEST_URL:
            assert form["oauth_callback"] == [auth.REDIRECT_URI]
            token = f"request-{len(issued)}"
            issued.append(token)
            secret = "temporary-secret"
        else:
            assert str(request.url) == auth.ACCESS_URL
            assert form["oauth_token"][0] in issued
            token = secret = "private-" + form["oauth_verifier"][0]
        return httpx.Response(
            200, text=urlencode({"oauth_token": token, "oauth_token_secret": secret})
        )

    monkeypatch.setattr(httpx.AsyncHTTPTransport, "handle_async_request", exchange)
    return revoked


@asynccontextmanager
async def running_server(handler=None):
    def api(request):
        user = request.headers["Zotero-API-Key"].removeprefix("private-")
        assert "Cookie" not in request.headers
        assert request.url.host == "api.zotero.org"
        if request.method == "POST":
            assert request.url.path == "/groups/25/items"
            return httpx.Response(200, json={"successful": {"0": {"user": user}}})
        assert request.url.path == f"/users/{user}/items/top"
        return httpx.Response(
            200,
            json=[{"data": {"title": user}}],
            headers={"Total-Results": "1", "Set-Cookie": f"user={user}; Path=/"},
        )

    server = create_server(
        auth=ZoteroOAuth(auth.ZoteroApp("app", "app-secret"), ORIGIN),
        transport=httpx.MockTransport(handler or api),
    )
    app = server.http_app(path="/mcp", stateless_http=True, json_response=True)
    async with (
        app.router.lifespan_context(app),
        httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app), base_url=ORIGIN
        ) as http,
    ):
        yield http


async def sign_in(http, user):
    registration = await http.post(
        "/register",
        json={"redirect_uris": [CLIENT_CALLBACK], "token_endpoint_auth_method": "none"},
    )
    client_id = registration.raise_for_status().json()["client_id"]
    verifier = "a" * 64
    digest = hashlib.sha256(verifier.encode()).digest()
    response = await http.get(
        "/authorize",
        params={
            "response_type": "code",
            "client_id": client_id,
            "redirect_uri": CLIENT_CALLBACK,
            "state": "client-state",
            "code_challenge": base64.urlsafe_b64encode(digest).decode().rstrip("="),
            "code_challenge_method": "S256",
            "resource": ORIGIN + "/mcp",
        },
    )
    location = response.headers["location"]
    assert location.startswith(auth.AUTHORIZE_URL + "?")
    params = parse_qs(urlsplit(location).query)
    assert not {"client_id", "state", "code_challenge", "resource"} & params.keys()
    assert "temporary-secret" not in str(response.headers)
    callback = {"oauth_token": params["oauth_token"][0], "oauth_verifier": user}
    request = http.build_request("GET", "/callback", params=callback)
    del request.headers["cookie"]
    assert (await http.send(request)).status_code == 400
    response = await http.get("/callback", params=callback)
    assert response.headers["location"].startswith(CLIENT_CALLBACK + "?")
    assert (await http.get("/callback", params=callback)).status_code == 400
    returned = parse_qs(urlsplit(response.headers["location"]).query)
    assert returned["state"] == ["client-state"]
    data = {
        "grant_type": "authorization_code",
        "code": returned["code"][0],
        "client_id": client_id,
        "redirect_uri": CLIENT_CALLBACK,
        "code_verifier": verifier,
    }
    bad = await http.post("/token", data={**data, "code_verifier": "b" * 64})
    assert bad.status_code in (400, 401)
    tokens = await http.post("/token", data=data)
    assert "private-" not in tokens.text
    return client_id, tokens.raise_for_status().json()


async def mcp(http, token, method="tools/call", **params):
    return await http.post(
        "/mcp",
        headers={
            "Authorization": f"Bearer {token}",
            "Accept": "application/json, text/event-stream",
        },
        json={"jsonrpc": "2.0", "id": 1, "method": method, "params": params},
    )


async def search(http, tokens):
    response = await mcp(http, tokens["access_token"], name="search_items")
    result = response.raise_for_status().json()["result"]["structuredContent"]
    return result["results"][0]["title"]


@pytest.mark.asyncio
async def test_http_discovery_and_rejection(zotero):
    async with running_server() as http:
        response = await http.post("/mcp")
        assert response.status_code == 401
        assert (
            "/.well-known/oauth-protected-resource/mcp"
            in response.headers["www-authenticate"]
        )
        assert (await mcp(http, "private-42")).status_code == 401
        metadata = await http.get("/.well-known/oauth-authorization-server")
        assert metadata.json()["authorization_endpoint"] == ORIGIN + "/authorize"
        assert (await http.get("/callback?state=bad&code=x")).status_code == 400
        bad = await http.post(
            "/register", json={"redirect_uris": ["https://untrusted.example/"]}
        )
        assert bad.status_code == 400


@pytest.mark.asyncio
async def test_sessions_survive_restart_and_refresh_independently(zotero, tmp_path):
    async with running_server() as http:
        client_id, alice = await sign_in(http, "42")
        _, bob = await sign_in(http, "99")
        assert await asyncio.gather(search(http, alice), search(http, bob)) == [
            "42",
            "99",
        ]
        response = await mcp(http, alice["access_token"], "tools/list")
        schemas = {
            t["name"]: t["inputSchema"]["properties"]
            for t in response.json()["result"]["tools"]
        }
        assert "get_fulltext" in schemas
        assert "prepare_attachment_upload" in schemas
        assert "directory" not in schemas["download_attachment"]
        assert "upload_id" in schemas["upload_attachment"]
        assert not {"file_path", "diff_path"} & schemas["upload_attachment"].keys()
        response = await mcp(
            http,
            bob["access_token"],
            name="write_objects",
            arguments={
                "resource": "items",
                "objects": [{"itemType": "book"}],
                "group_id": 25,
            },
        )
        assert (
            response.json()["result"]["structuredContent"]["successful"]["0"]["user"]
            == "99"
        )
    for path in tmp_path.rglob("*"):
        if path.is_file():
            assert b"private-42" not in path.read_bytes()
    async with running_server() as http:
        assert await search(http, bob) == "99"
        response = await http.post(
            "/token",
            data={
                "grant_type": "refresh_token",
                "client_id": client_id,
                "refresh_token": alice["refresh_token"],
            },
        )
        renewed = response.raise_for_status().json()
        assert renewed["refresh_token"] != alice["refresh_token"]
        assert await search(http, renewed) == "42"
    zotero.add("private-42")
    async with running_server() as http:
        assert (
            await mcp(http, renewed["access_token"], "tools/list")
        ).status_code == 401
        assert await search(http, bob) == "99"


@pytest.mark.asyncio
@pytest.mark.parametrize("flags, cimd", [([], True), (["--disable-cimd"], False)])
async def test_serve_cimd_and_dynamic_registration(monkeypatch, zotero, flags, cimd):
    callback = "https://client.example.com/api/apps/callback"
    monkeypatch.setattr(
        sys, "argv", ["zotero-mcp", "serve", "--client-redirect-uri", callback, *flags]
    )
    with patch.object(FastMCP, "run", autospec=True) as run:
        cli.main()
    server = run.call_args.args[0]
    app = server.http_app(path="/mcp", stateless_http=True)
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url=ORIGIN
    ) as http:
        metadata = (await http.get("/.well-known/oauth-authorization-server")).json()
        assert metadata.get("client_id_metadata_document_supported", False) is cimd
        assert metadata["registration_endpoint"] == ORIGIN + "/register"
        registered = await http.post(
            metadata["registration_endpoint"],
            json={"redirect_uris": [callback], "token_endpoint_auth_method": "none"},
        )
        assert registered.raise_for_status().json()["client_id"]


def test_login(monkeypatch, capsys, zotero):
    monkeypatch.setattr(sys, "argv", ["zotero-mcp", "login"])
    monkeypatch.setattr(auth, "_browser_verifier", lambda token: "42")
    cli.main()
    assert capsys.readouterr().out == "ZOTERO_API_KEY=private-42\n"


def test_serve_requires_credentials(monkeypatch, capsys):
    monkeypatch.delenv("ZOTERO_CLIENT_SECRET", raising=False)
    monkeypatch.setattr(sys, "argv", ["zotero-mcp", "serve"])
    with pytest.raises(SystemExit, match="1"):
        cli.main()
    assert "ZOTERO_CLIENT_SECRET" in capsys.readouterr().err


@pytest.mark.parametrize("url", ["http://0.0.0.0:8888", "https://example.com/mcp"])
def test_invalid_base_url(monkeypatch, zotero, url):
    monkeypatch.setattr(sys, "argv", ["zotero-mcp", "serve", "--base-url", url])
    with pytest.raises(SystemExit, match="1"):
        cli.main()


PDF = b"%PDF-1.6\x00\xff\n"
FILE = {
    "filename": "café & tea.pdf",
    "filesize": len(PDF),
    "md5": hashlib.md5(PDF, usedforsecurity=False).hexdigest(),
    "mtime": 1700000000123,
}


async def call(http, tokens, name, **arguments):
    response = await mcp(http, tokens["access_token"], name=name, arguments=arguments)
    assert "private-" not in response.text
    return response.raise_for_status().json()["result"]


@pytest.mark.asyncio
async def test_download_verified_one_use_and_replacement(zotero):
    requests = []
    responses = [
        httpx.Response(200, json={"data": {"itemType": "attachment", **FILE}}),
        httpx.Response(
            302, headers={"Location": "https://storage.example/file?sig=hidden"}
        ),
        httpx.Response(200, content=PDF, headers={"ETag": FILE["md5"]}),
        httpx.Response(200, json={"exists": 1}),
    ]

    def api(request):
        requests.append(request)
        return responses.pop(0)

    async with running_server(api) as http:
        _, user = await sign_in(http, "42")
        result = await call(
            http, user, "download_attachment", attachment_key="FILE2345", group_id=25
        )
        assert "hidden" not in str(result)
        download = result["structuredContent"]
        assert download["previous_md5"] == FILE["md5"]
        assert FILE.items() <= download.items()
        url = download["download_url"]
        assert url.startswith(ORIGIN + "/transfers/")
        assert (await http.put(url, content=PDF)).status_code == 404
        assert (await http.get(url + "bad")).status_code == 404
        first, second = await asyncio.gather(http.get(url), http.get(url))
        assert sorted([first.status_code, second.status_code]) == [200, 404]
        response = first if first.is_success else second
        assert response.content == PDF
        assert response.headers["cache-control"] == "no-store"
        assert response.headers["content-disposition"].startswith("attachment;")
        assert requests[0].url.path == "/groups/25/items/FILE2345"
        assert "Zotero-API-Key" not in requests[2].headers
        prepared = await call(http, user, "prepare_attachment_upload", **FILE)
        upload = prepared["structuredContent"]
        assert (await http.put(upload["upload_url"], content=PDF)).status_code == 204
        saved = await call(
            http,
            user,
            "upload_attachment",
            upload_id=upload["upload_id"],
            attachment_key="FILE2345",
            previous_md5=download["previous_md5"],
            group_id=25,
        )
        assert saved["structuredContent"]["transfer"] == "deduplicated"
        assert requests[-1].url.path == "/groups/25/items/FILE2345/file"
        assert requests[-1].headers["If-Match"] == FILE["md5"]


@pytest.mark.asyncio
async def test_upload_bound_to_grant_and_finalized_once(zotero):
    requests = []
    responses = [
        httpx.Response(
            200, json={"itemType": "attachment", "linkMode": "imported_file"}
        ),
        httpx.Response(200, json={"successful": {"0": {"key": "FILE2345"}}}),
        httpx.Response(
            200,
            json={
                "uploadKey": "internal",
                "url": "https://storage.example/upload",
                "prefix": "--start",
                "suffix": "--end",
                "contentType": "multipart/form-data",
            },
        ),
        httpx.Response(201),
        httpx.Response(204),
    ]

    def api(request):
        requests.append(request)
        return responses.pop(0)

    async with running_server(api) as http:
        client_id, user = await sign_in(http, "42")
        _, other_grant = await sign_in(http, "42")
        prepared = await call(http, user, "prepare_attachment_upload", **FILE)
        upload = prepared["structuredContent"]
        url = upload["upload_url"]
        args = {"upload_id": upload["upload_id"], "parent_key": "PAPR2345"}
        assert (await call(http, user, "upload_attachment", **args))["isError"]
        assert (await http.get(url)).status_code == 404
        assert (await http.put(url, content=PDF)).status_code == 204
        assert (await http.put(url, content=PDF)).status_code == 404
        assert (await call(http, other_grant, "upload_attachment", **args))["isError"]
        assert not requests
        renewed = await http.post(
            "/token",
            data={
                "grant_type": "refresh_token",
                "client_id": client_id,
                "refresh_token": user["refresh_token"],
            },
        )
        user = renewed.raise_for_status().json()
        results = await asyncio.gather(
            call(http, user, "upload_attachment", **args),
            call(http, user, "upload_attachment", **args),
        )
        assert sum(bool(r.get("isError")) for r in results) == 1
        saved = next(r["structuredContent"] for r in results if not r.get("isError"))
        assert FILE.items() <= saved.items()
        assert saved["attachment_key"] == "FILE2345"
        assert "internal" not in str(results)
        _, create, authorize, store, register = requests
        assert create.url.path == "/users/42/items"
        assert json.loads(create.content)[0]["parentItem"] == "PAPR2345"
        assert parse_qs(authorize.content.decode())["filename"] == [FILE["filename"]]
        assert store.content == b"--start" + PDF + b"--end"
        assert "Zotero-API-Key" not in store.headers
        assert register.headers["Zotero-API-Key"] == "private-42"


@pytest.mark.asyncio
async def test_failed_or_expired_uploads_are_discarded(zotero, monkeypatch):
    async def oversized():
        yield PDF
        yield b"x"

    closed = []
    discard = http_files.Transfers.discard

    def track(self, transfer):
        discard(self, transfer)
        closed.append(transfer.file.closed)

    monkeypatch.setattr(http_files.Transfers, "discard", track)
    async with running_server() as http:
        _, user = await sign_in(http, "42")
        for invalid in [{"filename": "../bad"}, {"filesize": http_files.MAX_BYTES + 1}]:
            result = await call(
                http, user, "prepare_attachment_upload", **(FILE | invalid)
            )
            assert result["isError"]
        for body, status in [
            (b"small", 400),
            (oversized(), 413),
            (b"x" * len(PDF), 422),
        ]:
            result = await call(http, user, "prepare_attachment_upload", **FILE)
            upload = result["structuredContent"]
            assert (
                await http.put(upload["upload_url"], content=body)
            ).status_code == status
            assert (
                await http.put(upload["upload_url"], content=PDF)
            ).status_code == 404
            assert (
                await call(
                    http, user, "upload_attachment", upload_id=upload["upload_id"]
                )
            )["isError"]
        monkeypatch.setattr(http_files, "TTL", 0)
        result = await call(http, user, "prepare_attachment_upload", **FILE)
        assert (
            await http.put(result["structuredContent"]["upload_url"], content=PDF)
        ).status_code == 404
        assert closed == [True] * 4


@pytest.mark.asyncio
async def test_download_size_limit_and_staging_quota(zotero, monkeypatch):
    def api(request):
        if request.url.path.endswith("/file"):
            return httpx.Response(200, content=PDF, headers={"ETag": FILE["md5"]})
        return httpx.Response(200, json={"data": {"itemType": "attachment", **FILE}})

    async with running_server(api) as http:
        _, user = await sign_in(http, "42")
        _, other = await sign_in(http, "99")
        with monkeypatch.context() as limits:
            limits.setattr(http_files, "MAX_BYTES", len(PDF) - 1)
            result = await call(
                http, user, "download_attachment", attachment_key="FILE2345"
            )
            assert result["isError"] and "byte limit" in result["content"][0]["text"]
        downloads = [
            await call(http, user, "download_attachment", attachment_key="FILE2345")
            for _ in range(4)
        ]
        assert all("structuredContent" in result for result in downloads)
        assert (await call(http, user, "prepare_attachment_upload", **FILE))["isError"]
        assert "structuredContent" in await call(
            http, other, "prepare_attachment_upload", **FILE
        )
        url = downloads[0]["structuredContent"]["download_url"]
        assert (await http.get(url)).content == PDF
        assert "structuredContent" in await call(
            http, user, "prepare_attachment_upload", **FILE
        )
