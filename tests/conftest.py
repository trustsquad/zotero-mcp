from functools import partial

import httpx
import pytest

from zotero_mcp import server
from zotero_mcp.client import Zotero


@pytest.fixture
def api(monkeypatch):
    for name in ("ZOTERO_USER_ID", "ZOTERO_GROUP_ID", "ZOTERO_API_KEY"):
        monkeypatch.delenv(name, raising=False)

    requests = []
    responses = []

    def handle(request):
        requests.append(request)
        return responses.pop(0)

    monkeypatch.setattr(
        server, "Zotero", partial(Zotero, transport=httpx.MockTransport(handle))
    )
    return requests, responses


@pytest.fixture
def authenticated(api, monkeypatch):
    monkeypatch.setenv("ZOTERO_USER_ID", "42")
    monkeypatch.setenv("ZOTERO_API_KEY", "private-key")
    return api
