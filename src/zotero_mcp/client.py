"""Shared Zotero Web API v3 client."""

import asyncio
import hashlib
import math
import os
from time import monotonic
from typing import Any

import httpx
from fastmcp.exceptions import ToolError
from fastmcp.server.auth import AccessToken
from fastmcp.server.dependencies import get_access_token
from pydantic import BaseModel


class Page(BaseModel):
    results: list[dict[str, Any]]
    total: int
    next_start: int | None
    library_version: int | None


def _configured_id(name: str) -> int | None:
    value = os.getenv(name, "").strip()
    if not value:
        return None
    if not value.isdecimal() or int(value) < 1:
        raise ValueError(f"{name} must be a positive numeric Zotero ID.")
    return int(value)


def _seconds(response: httpx.Response, header: str) -> int:
    value = response.headers.get(header, "")
    return int(value) if value.isdecimal() else 0


def json_object(response: httpx.Response) -> dict[str, Any]:
    try:
        data = response.json()
    except ValueError:
        data = None
    if not isinstance(data, dict):
        raise ToolError("Expected a JSON object from Zotero.")
    return data


def response_version(response: httpx.Response) -> int | None:
    value = response.headers.get("Zotero-Library-Version") or response.headers.get(
        "Last-Modified-Version", ""
    )
    return int(value) if value.isdecimal() else None


def _session_token() -> AccessToken:
    token = get_access_token()
    if (
        not token
        or not token.token
        or not token.subject
        or not token.subject.isdecimal()
    ):
        raise ToolError("Reconnect your MCP client to sign in to Zotero.")
    return token


def session_grant() -> str:
    token = _session_token()
    if grant := token.claims.get("upstream_claims", {}).get("grant_id"):
        return grant
    # Grants created before file transfers were added have no explicit ID.
    return hashlib.sha256(token.token.encode()).hexdigest()


class Zotero:
    def __init__(
        self,
        *,
        session: bool = False,
        transport: httpx.AsyncBaseTransport | None = None,
    ):
        self._session = session
        self._user_id = None if session else _configured_id("ZOTERO_USER_ID")
        self._group_id = None if session else _configured_id("ZOTERO_GROUP_ID")
        self._identity_lock = asyncio.Lock()
        self._slots = asyncio.Semaphore(4)
        self._resume_at = 0.0
        self._retry_delay = 1
        headers = {"Zotero-API-Version": "3", "User-Agent": "zotero-mcp/0.1.0"}
        if not session and (key := os.getenv("ZOTERO_API_KEY", "").strip()):
            if not key.isascii() or not key.isprintable() or " " in key:
                raise ValueError("Invalid ZOTERO_API_KEY. Check your Zotero key.")
            headers["Zotero-API-Key"] = key
        self.http = httpx.AsyncClient(
            headers=headers, timeout=30, follow_redirects=False, transport=transport
        )

    async def user_path(self) -> str:
        if self._session:
            return f"users/{_session_token().subject}"
        async with self._identity_lock:
            if self._user_id is None:
                if "Zotero-API-Key" not in self.http.headers:
                    raise ToolError(
                        "Set ZOTERO_API_KEY or ZOTERO_USER_ID, or specify a group_id "
                        "for a group library."
                    )
                # The key response includes credentials. Keep only the numeric ID.
                identity = await self.object("keys/current")
                user_id = str(identity.get("userID", ""))
                if not user_id.isdecimal() or int(user_id) < 1:
                    raise ToolError("Could not resolve user ID. Set ZOTERO_USER_ID.")
                self._user_id = int(user_id)
            return f"users/{self._user_id}"

    async def library(self, group_id: int | None) -> str:
        if group := group_id or self._group_id:
            return f"groups/{group}"
        return await self.user_path()

    def _record_backoff(self, response: httpx.Response) -> None:
        delay = max(_seconds(response, "Backoff"), _seconds(response, "Retry-After"))
        if response.status_code == 429:
            delay = delay or self._retry_delay
            self._retry_delay = min(self._retry_delay * 2, 60)
        elif response.is_success:
            self._retry_delay = 1
        if delay:
            self._resume_at = max(self._resume_at, monotonic() + delay)

    def require_key(self) -> None:
        if not self._session and "Zotero-API-Key" not in self.http.headers:
            raise ToolError("Set ZOTERO_API_KEY with write access to this library.")

    async def storage(
        self,
        method: str,
        url: str,
        *,
        expected: int,
        stream: bool = False,
        **kwargs: Any,
    ) -> httpx.Response:
        """Only for transfer URLs returned directly by Zotero; omit client defaults."""
        try:
            target = httpx.URL(url)
            if target.scheme != "https" or not target.host or target.userinfo:
                raise ToolError("Zotero returned an invalid storage URL.")
            # A standalone request never inherits Zotero headers or cookies.
            request = httpx.Request(method, target, **kwargs)
            request.extensions["timeout"] = httpx.Timeout(120).as_dict()
            async with self._slots:
                response = await self.http.send(request, stream=stream)
        except (httpx.HTTPError, httpx.InvalidURL):
            raise ToolError("Zotero storage transfer failed.") from None
        if response.status_code != expected:
            await response.aclose()
            raise ToolError(f"Zotero storage returned HTTP {response.status_code}.")
        return response

    async def request(
        self,
        method: str,
        path: str,
        *,
        expected: tuple[int, ...] = (200,),
        stream: bool = False,
        **kwargs: Any,
    ) -> httpx.Response:
        if method != "GET":
            self.require_key()
        request = self.http.build_request(
            method, f"https://api.zotero.org/{path}", **kwargs
        )
        if self._session:
            # Only the connection pool is shared between signed-in accounts.
            request.headers.pop("Cookie", None)
            request.headers["Zotero-API-Key"] = _session_token().token
        async with self._slots:
            remaining = math.ceil(self._resume_at - monotonic())
            if remaining > 0:
                raise ToolError(f"Zotero requested a pause. Retry in {remaining}s.")
            try:
                response = await self.http.send(request, stream=stream)
            except httpx.TimeoutException:
                raise ToolError(
                    "Zotero timed out. Check for changes before retrying."
                ) from None
            except httpx.HTTPError:
                raise ToolError("Could not reach the Zotero Web API.") from None
            self._record_backoff(response)

        status = response.status_code
        if status in expected:
            return response
        await response.aclose()
        if status in (401, 403):
            raise ToolError("Zotero denied access. Check the API key and permissions.")
        if status == 404:
            if path.endswith("/fulltext"):
                raise ToolError("No synced full text found for this attachment key.")
            raise ToolError("Zotero object not found. Check the library and key.")
        if status == 400:
            raise ToolError(
                "Zotero rejected the request (HTTP 400). Check fields and parameters."
            )
        if status == 409:
            raise ToolError(
                "Zotero conflict (HTTP 409). Library locked or invalid file diff."
            )
        if status == 412:
            raise ToolError(
                "Zotero precondition failed (HTTP 412). The version or file hash "
                "changed, or the write token was already used. Re-read before retrying."
            )
        if status == 413:
            raise ToolError(
                "Zotero request too large or storage quota exceeded (HTTP 413)."
            )
        if status == 428:
            raise ToolError(
                "Zotero requires a version or file precondition (HTTP 428)."
            )
        if status in (429, 503):
            delay = math.ceil(self._resume_at - monotonic())
            retry = f"in {delay}s" if delay > 0 else "later"
            raise ToolError(f"Zotero is busy (HTTP {status}). Retry {retry}.")
        raise ToolError(f"Unexpected Zotero Web API response (HTTP {status}).")

    async def get(self, path: str, **params: Any) -> httpx.Response:
        return await self.request(
            "GET", path, params={k: v for k, v in params.items() if v is not None}
        )

    async def object(self, path: str, **params: Any) -> dict[str, Any]:
        return json_object(await self.get(path, **params))

    async def page(self, path: str, start: int, limit: int, **params: Any) -> Page:
        response = await self.get(path, start=start, limit=limit, **params)
        try:
            results = response.json()
            if not isinstance(results, list):
                raise ToolError("Expected a JSON array from Zotero.")
            # Zotero sometimes returns an empty Total-Results for zero tag matches.
            raw_total = response.headers["Total-Results"]
            total = 0 if not raw_total and not results else int(raw_total)
            end = start + len(results)
            return Page(
                results=results,
                total=total,
                next_start=end if results and end < total else None,
                library_version=response_version(response),
            )
        except (ValueError, KeyError):
            raise ToolError("Expected a paginated JSON response from Zotero.") from None
