"""Versioned Zotero object writes and creation helpers."""

import re
import secrets
from typing import Annotated, Any, Literal

from fastmcp import Context
from fastmcp.exceptions import ToolError
from fastmcp.tools import tool
from pydantic import Field

from .client import Zotero, json_object, response_version
from .common import GroupID, Key, Keys, Version, WriteToken, get_client, write_tool

Resource = Literal["items", "collections", "searches"]
LinkMode = Literal["imported_file", "imported_url", "linked_file", "linked_url"]
Objects = Annotated[list[dict[str, Any]], Field(min_length=1, max_length=50)]
KEY_ALPHABET = "23456789ABCDEFGHIJKLMNPQRSTUVWXYZ"
KEY_PARAMS = {
    "items": "itemKey",
    "collections": "collectionKey",
    "searches": "searchKey",
}


@tool(annotations={"readOnlyHint": True})
async def get_item_template(
    ctx: Context, item_type: str, link_mode: LinkMode | None = None
) -> dict[str, Any]:
    """Fetch editable JSON for a new Zotero item. Attachments require link_mode."""
    if (item_type == "attachment") != (link_mode is not None):
        raise ToolError(
            "link_mode is required for attachments and invalid for other item types."
        )
    return await get_client(ctx).object(
        "items/new", itemType=item_type, linkMode=link_mode
    )


@tool(annotations={"readOnlyHint": True, "openWorldHint": False})
def generate_object_keys(count: Annotated[int, Field(ge=1, le=50)] = 1) -> list[str]:
    """Generate Zotero keys to reference new parents and children in one batch."""
    return [
        "".join(secrets.choice(KEY_ALPHABET) for _ in range(8)) for _ in range(count)
    ]


def _editable(obj: dict[str, Any]) -> dict[str, Any]:
    data = obj.get("data", obj)
    if not isinstance(data, dict) or not data:
        raise ToolError(
            "Provide nonempty editable Zotero JSON or a record containing data."
        )
    if "key" in data and (
        not isinstance(data["key"], str)
        or not re.fullmatch(r"[A-Z0-9]{8}", data["key"])
    ):
        raise ToolError("Expected an eight-character Zotero key.")
    if "version" in data and (type(data["version"]) is not int or data["version"] < 0):
        raise ToolError("Object versions must be nonnegative integers.")
    return data.copy()


def _precondition(version: int) -> dict[str, str]:
    return {"If-Unmodified-Since-Version": str(version)}


async def post_objects(
    api: Zotero,
    path: str,
    objects: list[dict[str, Any]],
    library_version: int | None = None,
    write_token: str | None = None,
) -> dict[str, Any]:
    versioned = library_version is not None or any("version" in obj for obj in objects)
    if versioned and write_token:
        raise ToolError("Omit write_token when using library or object versions.")
    headers = _precondition(library_version) if library_version is not None else {}
    if not versioned:
        write_token = write_token or secrets.token_hex(16)
        headers["Zotero-Write-Token"] = write_token
    response = await api.request("POST", path, json=objects, headers=headers)
    report = json_object(response)
    report["library_version"] = response_version(response)
    if write_token:
        report["write_token"] = write_token
    return report


@write_tool
async def write_objects(
    ctx: Context,
    resource: Resource,
    objects: Objects,
    library_version: Version | None = None,
    write_token: WriteToken | None = None,
    group_id: GroupID | None = None,
) -> dict[str, Any]:
    """Create or partially update 1–50 items, collections or saved searches.

    Send editable JSON or full Zotero records. For new objects use itemType,
    name (collections), or name and conditions (searches). Put parents before
    children; keys without any version are treated as new (version 0). For updates
    include key and version per object or key and the prior library_version.
    Supplied arrays replace entire lists. Unversioned creates use a random
    write_token unless supplied. Check failed by zero-based index even on success.
    """
    api = get_client(ctx)
    data = [_editable(obj) for obj in objects]
    for obj in data:
        if "version" in obj and "key" not in obj:
            raise ToolError("A versioned object requires a key.")
        if "key" in obj and library_version is None:
            # The Web API requires a version even for newly generated keys.
            obj.setdefault("version", 0)
        if resource == "items" and ("key" not in obj or obj.get("version") == 0):
            if not obj.get("itemType"):
                raise ToolError("New items require itemType. See get_item_template.")
            obj.setdefault("tags", [])
            obj.setdefault("relations", {})
            if not obj.get("parentItem"):
                obj.setdefault("collections", [])
    library = await api.library(group_id)
    return await post_objects(
        api, f"{library}/{resource}", data, library_version, write_token
    )


@write_tool
async def update_object(
    ctx: Context,
    resource: Resource,
    key: Key,
    version: Version,
    data: dict[str, Any],
    replace: bool = False,
    group_id: GroupID | None = None,
) -> dict[str, Any]:
    """PATCH changed fields using the object's current version, or PUT complete
    editable JSON with replace=true (omitted fields are removed). Arrays such as
    tags and collections replace the full list even for PATCH. Use an item's
    collections array to change membership. Accepts a full record or its data.
    """
    obj = _editable(data)
    if obj.get("key", key) != key or obj.get("version", version) != version:
        raise ToolError("The record key and version must match the target object.")
    api = get_client(ctx)
    library = await api.library(group_id)
    response = await api.request(
        "PUT" if replace else "PATCH",
        f"{library}/{resource}/{key}",
        headers=_precondition(version),
        json=obj,
        expected=(200, 204),
    )
    return {"key": key, "version": response_version(response)}


@write_tool
async def delete_object(
    ctx: Context,
    resource: Resource,
    key: Key,
    version: Version,
    group_id: GroupID | None = None,
) -> dict[str, Any]:
    """Permanently delete one object using its current object version."""
    api = get_client(ctx)
    library = await api.library(group_id)
    response = await api.request(
        "DELETE",
        f"{library}/{resource}/{key}",
        headers=_precondition(version),
        expected=(204,),
    )
    return {"deleted": key, "library_version": response_version(response)}


async def _delete_many(
    api: Zotero,
    group_id: int | None,
    resource: str,
    params: dict[str, str],
    version: int,
) -> dict[str, Any]:
    library = await api.library(group_id)
    response = await api.request(
        "DELETE",
        f"{library}/{resource}",
        params=params,
        headers=_precondition(version),
        expected=(204,),
    )
    return {"library_version": response_version(response)}


@write_tool
async def delete_objects(
    ctx: Context,
    resource: Resource,
    keys: Keys,
    library_version: Version,
    group_id: GroupID | None = None,
) -> dict[str, Any]:
    """Permanently delete 1–50 objects. Use library_version from a recent list or search."""
    params = {KEY_PARAMS[resource]: ",".join(keys)}
    return await _delete_many(
        get_client(ctx), group_id, resource, params, library_version
    )


@write_tool
async def delete_tags(
    ctx: Context,
    tags: Annotated[list[str], Field(min_length=1, max_length=50)],
    library_version: Version,
    group_id: GroupID | None = None,
) -> dict[str, Any]:
    """Delete 1–50 named tags across the library, using the last library version."""
    if any(not tag.strip() or "||" in tag for tag in tags):
        raise ToolError("Provide individual nonempty tag names without ||.")
    return await _delete_many(
        get_client(ctx), group_id, "tags", {"tag": " || ".join(tags)}, library_version
    )
