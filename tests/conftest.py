import httpx
import pytest


@pytest.fixture
def api(monkeypatch):
    for name in ("ZOTERO_USER_ID", "ZOTERO_GROUP_ID", "ZOTERO_API_KEY"):
        monkeypatch.delenv(name, raising=False)

    requests = []
    responses = []

    async def handle(self, request):
        await request.aread()
        requests.append(request)
        return responses.pop(0)

    monkeypatch.setattr(httpx.AsyncHTTPTransport, "handle_async_request", handle)
    return requests, responses


@pytest.fixture
def authenticated(api, monkeypatch):
    monkeypatch.setenv("ZOTERO_USER_ID", "42")
    monkeypatch.setenv("ZOTERO_API_KEY", "private-key")
    return api
