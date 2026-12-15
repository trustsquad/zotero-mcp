from contextlib import asynccontextmanager
from typing import Annotated, Any, Literal

import httpx
from fastmcp import Context, FastMCP
from fastmcp.exceptions import ToolError
from fastmcp.server.auth import AuthProvider
from fastmcp.tools import tool
from pydantic import Field

from . import files, http_files, writes
from .client import Page, Zotero
from .common import GroupID, Key, Keys
from .common import get_client as _client

Start = Annotated[int, Field(ge=0, description="Zero-based result offset")]
Limit = Annotated[int, Field(ge=1, le=100)]
Style = Annotated[str, Field(pattern=r"^[a-zA-Z0-9_-]+$", description="CSL style ID")]
Sort = Literal[
    "dateAdded",
    "dateModified",
    "title",
    "creator",
    "itemType",
    "date",
    "publisher",
    "publicationTitle",
    "journalAbbreviation",
    "language",
    "accessDate",
    "libraryCatalog",
    "callNumber",
    "rights",
    "addedBy",
]
ExportFormat = Literal[
    "bib",
    "bibtex",
    "biblatex",
    "csljson",
    "ris",
    "csv",
    "mods",
    "tei",
    "wikipedia",
    "bookmarks",
    "coins",
    "refer",
    "rdf_bibliontology",
    "rdf_dc",
    "rdf_zotero",
]


read_tool = tool(annotations={"readOnlyHint": True, "openWorldHint": True})


def _summary(item: dict[str, Any]) -> dict[str, Any]:
    data = item["data"]
    fields = (
        "key",
        "version",
        "itemType",
        "title",
        "date",
        "publicationTitle",
        "DOI",
        "url",
        "parentItem",
        "contentType",
        "filename",
        "citationKey",
    )
    summary = {k: data[k] for k in fields if data.get(k)}
    summary.update(item.get("meta", {}))
    for field in ("note", "annotationText", "annotationComment"):
        if data.get(field):
            summary[field] = data[field][:300]
    return summary


@read_tool
async def search_items(
    ctx: Context,
    query: str | None = None,
    collection_key: Key | None = None,
    item_type: str | None = None,
    tags: list[str] | None = None,
    item_keys: Keys | None = None,
    scope: Literal["top", "all", "trash", "publications"] = "top",
    mode: Literal["titleCreatorYear", "everything"] = "titleCreatorYear",
    sort: Sort = "dateModified",
    direction: Literal["asc", "desc"] = "desc",
    since: Annotated[int, Field(ge=0)] | None = None,
    full: bool = False,
    start: Start = 0,
    limit: Limit = 25,
    group_id: GroupID | None = None,
) -> Page:
    """Find items by phrase or browse recent items by omitting query.

    Use mode=everything to search indexed text and scope=all to include child
    notes, attachments and annotations. Tags are ANDed. Each tag or item_type
    supports Zotero syntax, e.g. 'book || journalArticle' or '-attachment'.
    Use since with a prior library_version. Set full=true for complete records
    instead of summaries (note and annotation previews are 300 characters).
    """
    api = _client(ctx)
    if collection_key and scope not in ("top", "all"):
        raise ToolError("A collection requires scope=top or scope=all.")
    library = await api.library(group_id)
    if scope == "publications" and library.startswith("groups/"):
        raise ToolError("My Publications is only available for user libraries.")
    if collection_key:
        library += f"/collections/{collection_key}"
    endpoint = {
        "top": "items/top",
        "all": "items",
        "trash": "items/trash",
        "publications": "publications/items",
    }[scope]
    page = await api.page(
        f"{library}/{endpoint}",
        start,
        limit,
        q=query,
        qmode=mode if query else None,
        itemType=item_type,
        tag=tags,
        itemKey=",".join(item_keys) if item_keys else None,
        sort=sort,
        direction=direction,
        since=since,
    )
    if not full:
        page.results = [_summary(item) for item in page.results]
    return page


@read_tool
async def get_item(
    ctx: Context,
    item_key: Key,
    style: Style | None = None,
    locale: str = "en-US",
    group_id: GroupID | None = None,
) -> dict[str, Any]:
    """Read an entire item, note, annotation or attachment record by key.

    Supply a style such as 'apa' to also get an HTML citation and reference.
    """
    api = _client(ctx)
    library = await api.library(group_id)
    return await api.object(
        f"{library}/items/{item_key}",
        include="data,bib,citation" if style else "data",
        style=style,
        locale=locale if style else None,
    )


@read_tool
async def list_children(
    ctx: Context,
    item_key: Key,
    item_type: Literal["attachment", "note", "annotation"] | None = None,
    start: Start = 0,
    limit: Limit = 25,
    group_id: GroupID | None = None,
) -> Page:
    """Get child notes and attachments, or annotations on a PDF, EPUB or snapshot."""
    api = _client(ctx)
    library = await api.library(group_id)
    return await api.page(
        f"{library}/items/{item_key}/children", start, limit, itemType=item_type
    )


@read_tool
async def get_fulltext(
    ctx: Context,
    attachment_key: Key,
    offset: Annotated[int, Field(ge=0)] = 0,
    length: Annotated[int, Field(ge=1, le=50000)] = 12000,
    group_id: GroupID | None = None,
) -> dict[str, Any]:
    """Read synced indexed text by attachment key (not parent paper key).

    Use next_offset for the next chunk. Offsets and lengths are in characters.
    Text may be partial or unavailable if the attachment hasn't been indexed and synced.
    """
    api = _client(ctx)
    library = await api.library(group_id)
    data = await api.object(f"{library}/items/{attachment_key}/fulltext")
    text = data.pop("content", None)
    if not isinstance(text, str):
        raise ToolError("No indexed text returned for this attachment.")
    end = offset + length
    return {
        **data,
        "content": text[offset:end],
        "total_chars": len(text),
        "next_offset": end if end < len(text) else None,
    }


@read_tool
async def export_items(
    ctx: Context,
    item_keys: Keys,
    format: ExportFormat = "bibtex",
    style: Style = "apa",
    locale: str = "en-US",
    group_id: GroupID | None = None,
) -> str:
    """Export 1–50 items as text. Use format=bib for a style-sorted XHTML
    bibliography; style and locale apply only to bib. Other formats include
    bibtex, biblatex, ris, csv and csljson.
    """
    api = _client(ctx)
    library = await api.library(group_id)
    options = (
        {"style": style, "locale": locale}
        if format == "bib"
        else {"limit": len(item_keys)}
    )
    response = await api.get(
        f"{library}/items", itemKey=",".join(item_keys), format=format, **options
    )
    return response.text


@read_tool
async def list_collections(
    ctx: Context,
    parent_key: Key | None = None,
    top_only: bool = False,
    start: Start = 0,
    limit: Limit = 25,
    group_id: GroupID | None = None,
) -> Page:
    """List all collections, top-level collections, or immediate children of parent_key."""
    if parent_key and top_only:
        raise ToolError("Use either parent_key or top_only, not both.")
    api = _client(ctx)
    path = f"{await api.library(group_id)}/collections"
    if parent_key:
        path += f"/{parent_key}/collections"
    elif top_only:
        path += "/top"
    return await api.page(path, start, limit)


@read_tool
async def get_collection(
    ctx: Context, collection_key: Key, group_id: GroupID | None = None
) -> dict[str, Any]:
    """Read one collection's metadata. Use search_items to browse its contents."""
    api = _client(ctx)
    return await api.object(
        f"{await api.library(group_id)}/collections/{collection_key}"
    )


@read_tool
async def list_tags(
    ctx: Context,
    query: str | None = None,
    mode: Literal["contains", "startsWith"] = "contains",
    collection_key: Key | None = None,
    item_key: Key | None = None,
    start: Start = 0,
    limit: Limit = 25,
    group_id: GroupID | None = None,
) -> Page:
    """Browse or search tags in a library, collection or item, most used first."""
    if collection_key and item_key:
        raise ToolError("Choose either a collection or an item to list tags.")
    api = _client(ctx)
    path = await api.library(group_id)
    if collection_key:
        path += f"/collections/{collection_key}"
    elif item_key:
        path += f"/items/{item_key}"
    return await api.page(
        f"{path}/tags",
        start,
        limit,
        q=query,
        qmode=mode if query else None,
        sort="numItems",
        direction="desc",
    )


@read_tool
async def list_saved_searches(
    ctx: Context, start: Start = 0, limit: Limit = 25, group_id: GroupID | None = None
) -> Page:
    """List saved search definitions. Zotero's Web API cannot run saved searches."""
    api = _client(ctx)
    return await api.page(f"{await api.library(group_id)}/searches", start, limit)


@read_tool
async def get_saved_search(
    ctx: Context, search_key: Key, group_id: GroupID | None = None
) -> dict[str, Any]:
    """Read one saved search's name and conditions, given its key."""
    api = _client(ctx)
    return await api.object(f"{await api.library(group_id)}/searches/{search_key}")


@read_tool
async def list_groups(ctx: Context, start: Start = 0, limit: Limit = 25) -> Page:
    """List the configured user's groups. Use each group's id as group_id on other tools."""
    api = _client(ctx)
    return await api.page(f"{await api.user_path()}/groups", start, limit)


def create_server(
    *,
    auth: AuthProvider | None = None,
    transport: httpx.AsyncBaseTransport | None = None,
) -> FastMCP:
    transfers = http_files.Transfers(str(auth.base_url)) if auth is not None else None

    @asynccontextmanager
    async def lifespan(_: FastMCP):
        zotero = Zotero(session=auth is not None, transport=transport)
        async with zotero.http:
            try:
                yield {"zotero": zotero, "transfers": transfers}
            finally:
                if transfers:
                    transfers.close()

    tools = [
        search_items,
        get_item,
        list_children,
        get_fulltext,
        export_items,
        list_collections,
        get_collection,
        list_tags,
        list_saved_searches,
        get_saved_search,
        list_groups,
        writes.get_item_template,
        writes.generate_object_keys,
        writes.write_objects,
        writes.update_object,
        writes.delete_object,
        writes.delete_objects,
        writes.delete_tags,
    ]
    if auth is None:
        # These tools accept arbitrary paths on the machine running the server.
        tools.extend([files.download_attachment, files.upload_attachment])
    else:
        tools.extend(
            [
                http_files.download_attachment,
                http_files.prepare_attachment_upload,
                http_files.upload_attachment,
            ]
        )
    server = FastMCP(
        "Zotero",
        instructions=(
            "Read and edit synced Zotero libraries. Start with search_items or list_collections. "
            "Pass the same group_id through subsequent calls. For paginated results, "
            "pass next_start as start until null. Use list_children on a paper to find "
            "attachment keys for get_fulltext, or on an attachment to read annotations. "
            "Use get_item_template and write_objects for creation. Read current versions "
            "before editing and check failed indexes in batch responses."
        ),
        tools=tools,
        lifespan=lifespan,
        auth=auth,
        mask_error_details=True,
    )
    if transfers:
        server.custom_route(http_files.ROUTE, methods=["PUT", "GET"])(transfers.handle)
    return server


mcp = create_server()
