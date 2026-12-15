"""Zotero File Storage transfers for imported attachments."""

import asyncio
import hashlib
import mimetypes
import os
import re
from collections.abc import AsyncIterator
from dataclasses import dataclass
from pathlib import Path
from tempfile import NamedTemporaryFile
from typing import Annotated, Any, BinaryIO, Literal

import httpx
from fastmcp import Context
from fastmcp.exceptions import ToolError
from fastmcp.tools import tool
from pydantic import Field

from .client import Zotero, json_object, response_version
from .common import GroupID, Key, WriteToken, get_client, write_tool
from .writes import post_objects

MD5 = Annotated[str, Field(pattern=r"^[a-f0-9]{32}$")]
Algorithm = Literal["xdelta", "vcdiff", "bsdiff"]


@dataclass(frozen=True, kw_only=True)
class UploadTarget:
    attachment_key: str | None
    previous_md5: str | None
    parent_key: str | None
    title: str | None
    content_type: str | None
    source_url: str | None
    write_token: str | None
    group_id: int | None

    def __post_init__(self):
        if self.attachment_key and any(
            (
                self.parent_key,
                self.title,
                self.content_type,
                self.source_url,
                self.write_token,
            )
        ):
            raise ToolError(
                "Use attachment metadata and write_token only when creating an attachment."
            )
        if self.previous_md5 and not self.attachment_key:
            raise ToolError("A replacement requires attachment_key.")


async def _create_attachment(
    api: Zotero, library: str, filename: str, target: UploadTarget
) -> str:
    mode = "imported_url" if target.source_url else "imported_file"
    item = await api.object("items/new", itemType="attachment", linkMode=mode)
    item.update(
        title=target.title or filename,
        filename=filename,
        contentType=target.content_type
        or mimetypes.guess_type(filename)[0]
        or "application/octet-stream",
    )
    if target.source_url:
        item["url"] = target.source_url
    if target.parent_key:
        item["parentItem"] = target.parent_key
        item.pop("collections", None)
    report = await post_objects(
        api, f"{library}/items", [item], write_token=target.write_token
    )
    if report.get("failed"):
        raise ToolError(
            f"Zotero rejected the attachment: {report['failed']['0']['message']}"
        )
    saved = report.get("successful", {}).get("0") or report.get("success", {}).get("0")
    key = saved.get("key") if isinstance(saved, dict) else saved
    if not isinstance(key, str) or not re.fullmatch(r"[A-Z0-9]{8}", key):
        raise ToolError(
            "Zotero did not return the attachment key. Check the library before retrying."
        )
    return key


async def chunks(
    file: BinaryIO, prefix: bytes = b"", suffix: bytes = b""
) -> AsyncIterator[bytes]:
    if prefix:
        yield prefix
    while chunk := await asyncio.to_thread(file.read, 1024 * 1024):
        yield chunk
    if suffix:
        yield suffix


async def _transfer(
    api: Zotero,
    path: str,
    file: BinaryIO,
    metadata: dict[str, Any],
    previous_md5: str | None,
    diff_path: Path | None,
    algorithm: Algorithm,
) -> dict[str, Any]:
    condition = {"If-Match": previous_md5} if previous_md5 else {"If-None-Match": "*"}
    response = await api.request("POST", path, headers=condition, data=metadata)
    auth = json_object(response)
    if auth.get("exists") == 1:
        return {
            "transfer": "deduplicated",
            "library_version": response_version(response),
        }
    if not auth.get("uploadKey"):
        raise ToolError("Missing Zotero upload authorization.")
    fallback = {}
    if diff_path:
        with diff_path.open("rb") as diff:
            response = await api.request(
                "PATCH",
                path,
                params={"algorithm": algorithm, "upload": auth["uploadKey"]},
                headers={
                    **condition,
                    "Content-Type": "application/octet-stream",
                    "Content-Length": str(os.fstat(diff.fileno()).st_size),
                },
                content=chunks(diff),
                expected=(204, 405, 500),
                timeout=120,
            )
        if response.status_code == 204:
            return {
                "transfer": algorithm,
                "library_version": response_version(response),
            }
        # A failed PATCH can have an ambiguous outcome. Check the original
        # hash before reusing this authorization, and retain If-Match at commit.
        current = await api.object(path.removesuffix("/file"))
        if current.get("data", {}).get("md5") != previous_md5:
            raise ToolError(
                f"File changed after PATCH returned HTTP {response.status_code}. "
                "Check the attachment before retrying."
            )
        fallback = {"fallback_from": algorithm, "patch_status": response.status_code}

    if not all(
        isinstance(auth.get(k), str) for k in ("url", "contentType", "prefix", "suffix")
    ):
        raise ToolError("Incomplete Zotero storage authorization.")
    prefix, suffix = auth["prefix"].encode(), auth["suffix"].encode()
    await api.storage(
        "POST",
        auth["url"],
        expected=201,
        headers={
            "Content-Type": auth["contentType"],
            "Content-Length": str(len(prefix) + metadata["filesize"] + len(suffix)),
        },
        content=chunks(file, prefix, suffix),
    )
    response = await api.request(
        "POST",
        path,
        headers=condition,
        data={"upload": auth["uploadKey"]},
        expected=(204,),
    )
    return {
        "transfer": "full",
        "library_version": response_version(response),
        **fallback,
    }


async def upload_file(
    api: Zotero,
    file: BinaryIO,
    metadata: dict[str, Any],
    target: UploadTarget,
    *,
    diff_path: Path | None = None,
    algorithm: Algorithm = "xdelta",
) -> dict[str, Any]:
    library = await api.library(target.group_id)
    attachment_key = target.attachment_key
    try:
        file.seek(0)
        if not attachment_key:
            attachment_key = await _create_attachment(
                api, library, metadata["filename"], target
            )
        result = await _transfer(
            api,
            f"{library}/items/{attachment_key}/file",
            file,
            metadata,
            target.previous_md5,
            diff_path,
            algorithm,
        )
    except (OSError, ToolError) as error:
        reason = (
            str(error)
            if isinstance(error, ToolError)
            else "Cannot read the local file."
        )
        if attachment_key:
            reason = (
                f"Attachment {attachment_key}: {reason} Check this key before retrying."
            )
        raise ToolError(reason) from None
    return {"attachment_key": attachment_key, **metadata, **result}


@write_tool
async def upload_attachment(
    ctx: Context,
    file_path: Path,
    attachment_key: Key | None = None,
    previous_md5: MD5 | None = None,
    parent_key: Key | None = None,
    title: str | None = None,
    content_type: str | None = None,
    source_url: str | None = None,
    write_token: WriteToken | None = None,
    diff_path: Path | None = None,
    algorithm: Algorithm = "xdelta",
    group_id: GroupID | None = None,
) -> dict[str, Any]:
    """Upload a file from the server filesystem to Zotero File Storage.

    Omit attachment_key to create an imported file, optionally under parent_key;
    source_url creates an imported URL attachment. To replace a stored file pass
    its attachment_key and previous_md5 from download_attachment. Without a hash,
    only an empty attachment can receive a file. For a partial upload, also pass
    a precomputed binary diff_path and algorithm; file_path is the complete new file.
    If PATCH returns 405 or 500, falls back to a full upload only if the old hash still matches.
    """
    api = get_client(ctx)
    api.require_key()
    target = UploadTarget(
        attachment_key=attachment_key,
        previous_md5=previous_md5,
        parent_key=parent_key,
        title=title,
        content_type=content_type,
        source_url=source_url,
        write_token=write_token,
        group_id=group_id,
    )
    if diff_path and not previous_md5:
        raise ToolError("A binary diff requires attachment_key and previous_md5.")
    file_path = file_path.expanduser()
    if diff_path:
        diff_path = diff_path.expanduser()
    if not file_path.is_file() or (diff_path and not diff_path.is_file()):
        raise ToolError(
            "Provide existing regular files for the upload and any binary diff."
        )
    try:
        with file_path.open("rb") as file:
            stat = os.fstat(file.fileno())
            digest = await asyncio.to_thread(hashlib.file_digest, file, "md5")
            metadata = {
                "filename": file_path.name,
                "filesize": stat.st_size,
                "mtime": stat.st_mtime_ns // 1_000_000,
                "md5": digest.hexdigest(),
            }
            return await upload_file(
                api, file, metadata, target, diff_path=diff_path, algorithm=algorithm
            )
    except OSError:
        raise ToolError("Cannot read the local file.") from None


async def _download(api: Zotero, path: str) -> tuple[httpx.Response, str]:
    response = await api.request(
        "GET", f"{path}/file", stream=True, expected=(200, 301, 302, 303, 307, 308)
    )
    # Storage responses can omit ETag. Zotero also reports the file's MD5
    # on the initial redirect; the caller checks the downloaded bytes too.
    file_md5 = response.headers.get("Zotero-File-MD5", "")
    if response.status_code != 200:
        await response.aclose()
        response = await api.storage(
            "GET", response.headers.get("Location", ""), expected=200, stream=True
        )
    checksum = response.headers.get("ETag") or file_md5
    return response, checksum.strip('"').lower()


def validate_filename(filename: str) -> None:
    if (
        not isinstance(filename, str)
        or not filename
        or filename in (".", "..")
        or "/" in filename
        or "\\" in filename
        or not filename.isprintable()
    ):
        raise ToolError(
            "Invalid attachment filename. Use a single filename without a path."
        )


async def download_file(
    api: Zotero,
    attachment_key: str,
    group_id: int | None,
    out: BinaryIO,
    *,
    max_size: int | None = None,
) -> dict[str, Any]:
    path = f"{await api.library(group_id)}/items/{attachment_key}"
    data = (await api.object(path))["data"]
    if data.get("itemType") != "attachment":
        raise ToolError("An attachment key is required.")
    response, checksum = await _download(api, path)
    try:
        if checksum != data.get("md5"):
            data = (await api.object(path))["data"]
        if not checksum or checksum != data.get("md5"):
            raise ToolError(
                "Stored file checksum is missing or differs from attachment metadata. Check WebDAV or sync status."
            )
        filename = data.get("filename", "")
        validate_filename(filename)
        size = 0
        digest = hashlib.md5(usedforsecurity=False)
        async for chunk in response.aiter_bytes(1024 * 1024):
            size += len(chunk)
            if max_size is not None and size > max_size:
                raise ToolError(f"Attachment exceeds the {max_size} byte limit.")
            digest.update(chunk)
            await asyncio.to_thread(out.write, chunk)
        if digest.hexdigest() != checksum:
            raise ToolError("Downloaded bytes do not match the stored MD5.")
        out.flush()
        return {
            "filename": filename,
            "filesize": size,
            "md5": checksum,
            "mtime": int(data["mtime"]),
        }
    except (OSError, httpx.HTTPError):
        raise ToolError("Could not download or save the attachment.") from None
    finally:
        await response.aclose()


@tool(annotations={"readOnlyHint": False, "destructiveHint": False})
async def download_attachment(
    ctx: Context, attachment_key: Key, directory: Path, group_id: GroupID | None = None
) -> dict[str, Any]:
    """Save an attachment in an existing server directory without overwriting files.

    Verify its storage checksum and MD5, restore its filename and modification time, and
    return the previous_md5 to use for a later replacement or binary diff.
    """
    api = get_client(ctx)
    directory = directory.expanduser().resolve()
    if not directory.is_dir():
        raise ToolError("Specify an existing download directory.")
    try:
        with NamedTemporaryFile(dir=directory) as out:
            metadata = await download_file(api, attachment_key, group_id, out)
            destination = directory / metadata["filename"]
            mtime = metadata["mtime"] * 1_000_000
            os.utime(out.name, ns=(mtime, mtime))
            # Atomic publication without replacing a pre-existing file or symlink.
            os.link(out.name, destination)
    except FileExistsError:
        raise ToolError(
            "The destination file already exists. Choose another directory."
        ) from None
    except OSError:
        raise ToolError("Could not download or save the attachment.") from None
    return {
        "attachment_key": attachment_key,
        "file_path": str(destination),
        "previous_md5": metadata["md5"],
    }
