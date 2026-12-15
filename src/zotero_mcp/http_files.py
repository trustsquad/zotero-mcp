"""One-use HTTP transfers. Only authenticated MCP calls access Zotero."""

import asyncio
import contextvars
import hashlib
import secrets
from dataclasses import dataclass, field
from tempfile import TemporaryFile
from time import time
from typing import Annotated, Any, BinaryIO
from urllib.parse import quote

from fastmcp import Context
from fastmcp.exceptions import ToolError
from fastmcp.tools import tool
from pydantic import Field
from starlette.requests import ClientDisconnect, Request
from starlette.responses import Response, StreamingResponse

from . import files
from .client import session_grant
from .common import GroupID, Key, WriteToken, get_client, write_tool

MAX_BYTES = 256 * 1024 * 1024
TTL = 300
ROUTE = "/transfers/{transfer_id}/{token}"
NO_STORE = {"Cache-Control": "no-store", "Referrer-Policy": "no-referrer"}


@dataclass
class Transfer:
    owner: str
    file: BinaryIO = field(default_factory=TemporaryFile)
    id: str = field(default_factory=lambda: secrets.token_hex(16))
    token: str = field(default_factory=lambda: secrets.token_urlsafe(32))
    metadata: dict[str, Any] = field(default_factory=dict)
    action: str | None = None
    timer: asyncio.TimerHandle | None = None

    def claim(self, action: str) -> bool:
        # Check and consume before the first await so parallel requests cannot
        # share a file or finalize the same upload twice.
        if self.action != action or not self.timer:
            return False
        if self.timer.when() <= asyncio.get_running_loop().time():
            return False
        self.timer.cancel()
        self.timer = None
        self.action = None
        return True


class Transfers:
    """Bounded, process-local staging; files have no user-controlled paths."""

    def __init__(self, base_url: str):
        self.base_url = base_url.rstrip("/")
        self.entries: dict[str, Transfer] = {}

    def reserve(self) -> Transfer:
        owner = session_grant()
        if (
            len(self.entries) >= 16
            or sum(t.owner == owner for t in self.entries.values()) >= 4
        ):
            raise ToolError(
                "Too many pending transfers. Finish a transfer or retry later."
            )
        try:
            transfer = Transfer(owner)
        except OSError:
            raise ToolError("Cannot create a temporary attachment file.") from None
        self.entries[transfer.id] = transfer
        return transfer

    def offer(self, transfer: Transfer, action: str) -> None:
        transfer.action = action
        # Don't retain the request context (including OAuth credentials) until expiry.
        transfer.timer = asyncio.get_running_loop().call_later(
            TTL, self.discard, transfer, context=contextvars.Context()
        )

    def url(self, transfer: Transfer) -> str:
        return f"{self.base_url}/transfers/{transfer.id}/{transfer.token}"

    def discard(self, transfer: Transfer) -> None:
        self.entries.pop(transfer.id, None)
        if transfer.timer:
            transfer.timer.cancel()
        transfer.file.close()

    def close(self) -> None:
        for transfer in list(self.entries.values()):
            self.discard(transfer)

    async def handle(self, request: Request) -> Response:
        transfer = self.entries.get(request.path_params["transfer_id"])
        token = request.path_params["token"]
        if (
            not transfer
            or not token.isascii()
            or not secrets.compare_digest(transfer.token, token)
            or not transfer.claim(request.method)
        ):
            return Response(status_code=404, headers=NO_STORE)
        if request.method == "GET":
            return Download(self, transfer)
        try:
            async with asyncio.timeout(TTL):
                status = await _receive(request, transfer)
            if status == 204:
                self.offer(transfer, "finalize")
            return Response(status_code=status, headers=NO_STORE)
        except (TimeoutError, ClientDisconnect):
            return Response(status_code=408, headers=NO_STORE)
        except OSError:
            return Response(status_code=507, headers=NO_STORE)
        finally:
            if transfer.action is None:
                self.discard(transfer)


async def _receive(request: Request, transfer: Transfer) -> int:
    expected = transfer.metadata["filesize"]
    length = request.headers.get("content-length")
    if length is not None and length != str(expected):
        return 400
    size = 0
    digest = hashlib.md5(usedforsecurity=False)
    async for chunk in request.stream():
        size += len(chunk)
        if size > expected:
            return 413
        digest.update(chunk)
        await asyncio.to_thread(transfer.file.write, chunk)
    if size != expected or digest.hexdigest() != transfer.metadata["md5"]:
        return 422
    await asyncio.to_thread(transfer.file.flush)
    return 204


class Download(StreamingResponse):
    def __init__(self, store: Transfers, transfer: Transfer):
        self.store = store
        self.transfer = transfer
        filename = quote(transfer.metadata["filename"], safe="")
        super().__init__(
            files.chunks(transfer.file),
            media_type="application/octet-stream",
            headers={
                **NO_STORE,
                "Content-Disposition": f"attachment; filename*=UTF-8''{filename}",
                "Content-Length": str(transfer.metadata["filesize"]),
                "X-Content-Type-Options": "nosniff",
            },
        )

    async def __call__(self, scope, receive, send):
        try:
            async with asyncio.timeout(TTL):
                await super().__call__(scope, receive, send)
        finally:
            # A background task alone is not guaranteed to run on disconnect.
            self.store.discard(self.transfer)


@tool(annotations={"readOnlyHint": False, "destructiveHint": False})
async def prepare_attachment_upload(
    ctx: Context,
    filename: Annotated[str, Field(min_length=1, max_length=255)],
    filesize: Annotated[int, Field(ge=0, le=MAX_BYTES, description="Exact byte count")],
    md5: files.MD5,
    mtime: Annotated[int, Field(ge=0, description="Unix time in milliseconds")]
    | None = None,
) -> dict[str, Any]:
    """Prepare a Zotero upload using a bare filename and the new file's MD5.

    PUT the raw file to upload_url once (curl --fail --upload-file FILE URL,
    no credentials or redirects). After HTTP 204 call upload_attachment with
    upload_id and the destination. Failed or expired transfers need a fresh URL.
    """
    files.validate_filename(filename)
    store: Transfers = ctx.lifespan_context["transfers"]
    transfer = store.reserve()
    transfer.metadata = {
        "filename": filename,
        "filesize": filesize,
        "md5": md5,
        "mtime": int(time() * 1000) if mtime is None else mtime,
    }
    store.offer(transfer, "PUT")
    return {
        "upload_id": transfer.id,
        "upload_url": store.url(transfer),
        "expires_in": TTL,
    }


@write_tool
async def upload_attachment(
    ctx: Context,
    upload_id: Annotated[str, Field(pattern=r"^[a-f0-9]{32}$")],
    attachment_key: Key | None = None,
    previous_md5: files.MD5 | None = None,
    parent_key: Key | None = None,
    title: str | None = None,
    content_type: str | None = None,
    source_url: str | None = None,
    write_token: WriteToken | None = None,
    group_id: GroupID | None = None,
) -> dict[str, Any]:
    """Finalize a successful PUT from prepare_attachment_upload (one use).

    Create a standalone attachment or pass parent_key. To replace a stored
    file, supply attachment_key and the old previous_md5 from download_attachment.
    Without that hash, only an empty attachment can receive a file.
    """
    target = files.UploadTarget(
        attachment_key=attachment_key,
        previous_md5=previous_md5,
        parent_key=parent_key,
        title=title,
        content_type=content_type,
        source_url=source_url,
        write_token=write_token,
        group_id=group_id,
    )
    store: Transfers = ctx.lifespan_context["transfers"]
    transfer = store.entries.get(upload_id)
    if (
        not transfer
        or transfer.owner != session_grant()
        or not transfer.claim("finalize")
    ):
        raise ToolError("Upload not found, expired or not yet complete.")
    try:
        return await files.upload_file(
            get_client(ctx), transfer.file, transfer.metadata, target
        )
    finally:
        store.discard(transfer)


@tool(annotations={"readOnlyHint": True, "openWorldHint": True})
async def download_attachment(
    ctx: Context, attachment_key: Key, group_id: GroupID | None = None
) -> dict[str, Any]:
    """Get a verified attachment's metadata and a one-use download_url.

    GET the URL once (curl --fail --output FILE URL, no credentials or redirects).
    Check filesize and md5. Save previous_md5 if replacing the file later.
    """
    store: Transfers = ctx.lifespan_context["transfers"]
    transfer = store.reserve()
    try:
        transfer.metadata = await files.download_file(
            get_client(ctx), attachment_key, group_id, transfer.file, max_size=MAX_BYTES
        )
        transfer.file.seek(0)
        store.offer(transfer, "GET")
        return {
            "attachment_key": attachment_key,
            "download_url": store.url(transfer),
            "expires_in": TTL,
            "previous_md5": transfer.metadata["md5"],
            **transfer.metadata,
        }
    finally:
        if transfer.action is None:
            store.discard(transfer)
