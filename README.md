# Zotero MCP

A [FastMCP](https://github.com/PrefectHQ/fastmcp) server for the
[Zotero Web API v3](https://www.zotero.org/support/dev/web_api/v3/basics).
It runs over stdio and reads and edits online libraries at `https://api.zotero.org`.
File transfers also use HTTPS storage URLs provided by Zotero, without forwarding
your API key. The server never uses the Zotero desktop API.

## Setup

Install [uv](https://docs.astral.sh/uv/getting-started/installation/) and run
`uv sync --locked` from this checkout. uv manages Python and the dependencies.

Add the following to a client that supports `mcpServers`. Replace the directory
with the absolute path to this checkout. This configuration uses Zotero's
public example library, so you can test it without a key.

```json
{
  "mcpServers": {
    "zotero": {
      "command": "uv",
      "args": ["--directory", "/absolute/path/to/zotero-mcp", "run", "--locked", "zotero-mcp"],
      "env": { "ZOTERO_USER_ID": "475425" }
    }
  }
}
```

Restart the client and ask: “Search Zotero for ‘Zotero’, then give me an APA
reference for the first result.” If the client can't find `uv`, use the
absolute path from `which uv` as `command`.

### Connect your library

For a private library, [create a dedicated Zotero API key](https://www.zotero.org/settings/keys/new)
with read access to the relevant library and, if needed, notes and files.
Enable **write access** for edits and **file editing** for uploads. Group
permissions and the library owner's storage quota also apply.
**Remove the example `ZOTERO_USER_ID`** and supply `ZOTERO_API_KEY` through
the client's environment or secret settings. The server resolves your user
ID from `/keys/current` once per process. Keys are sent as headers.

| Environment variable | Purpose |
| --- | --- |
| `ZOTERO_API_KEY` | Required for private data and all writes. Enough on its own for your personal library. |
| `ZOTERO_USER_ID` | Numeric [user ID](https://www.zotero.org/settings/keys), not username. Overrides key-based ID discovery. |
| `ZOTERO_GROUP_ID` | Optional numeric group ID to use as the default library. |

Pass `group_id` on any library tool to override the default for that call.
Use `list_groups` to find group IDs for the configured user. Public groups
with public library access can be queried by ID without any configuration.

To keep credentials in a local file, put `ZOTERO_API_KEY=...` in an ignored
`.env` in the project directory and add `--env-file`, `.env` as separate
arguments after `run` in the client configuration. To launch manually:

```sh
uv run --env-file .env --locked zotero-mcp
```

The server waits for MCP messages on stdin.

## Tools

| Tool | Use |
| --- | --- |
| `search_items` | Browse recent items or search by phrase, item type, keys, tags, collection, or library version. Returns summaries by default; `full: true` returns complete records. |
| `get_item` | Read metadata, abstract, creators, note or annotation. Set `style` to a [CSL style ID](https://www.zotero.org/styles/) such as `apa` for a citation and reference. |
| `list_children` | Find a paper's attachments and notes, or annotations on a PDF, EPUB or snapshot. |
| `get_fulltext` | Read synced indexed text by attachment key. Follow `next_offset` with `offset` for more. Text may be partial or unavailable. |
| `export_items` | Export up to 50 keys as BibTeX, BibLaTeX, RIS, CSL JSON, CSV, or other Zotero formats. Use `format: "bib"` for an XHTML bibliography. |
| `list_collections`, `get_collection` | Browse the collection tree and inspect individual collections. |
| `list_tags` | Search tags across a library, collection, or item. |
| `list_saved_searches`, `get_saved_search` | Inspect saved search conditions. The Web API exposes definitions only. |
| `list_groups` | Discover the configured user's groups. |

Search example:

```json
{
  "query": "climate change",
  "mode": "everything",
  "scope": "all",
  "tags": ["to read", "-archived"],
  "sort": "date",
  "limit": 10
}
```

Zotero searches for a phrase. The default scope is top-level items;
`all` includes child items, and `everything` requests full-text search.
Each tag is a separate condition. Use `a || b` for alternatives.

Pages contain `results`, `total`, `next_start`, and `library_version`.
Pass `next_start` as `start` until it is null. `limit` is 1–100 (default 25).
For incremental searches, pass a previous `library_version` as `since`.
When Zotero requests a pause, tools report how long to wait before retrying.

## Editing libraries

The [write tools](https://www.zotero.org/support/dev/web_api/v3/write_requests)
use `resource: "items"`, `"collections"` or `"searches"`. Supply the same
`group_id` used when reading a group object.

| Tool | Use |
| --- | --- |
| `get_item_template` | Fetch blank editable JSON by `item_type`. For `attachment`, pass `link_mode` as well. |
| `generate_object_keys` | Generate 1–50 keys to reference new objects within the same batch. |
| `write_objects` | Create or partially update 1–50 records of one resource type. Accepts editable JSON or full Zotero records. |
| `update_object` | Update one `key` with its current `version` and `data`. Defaults to PATCH. Set `replace: true` for PUT, which clears omitted fields. |
| `delete_object` | Permanently delete one `key` using its object `version`. |
| `delete_objects` | Permanently delete 1–50 `keys` using `library_version`. |
| `delete_tags` | Remove 1–50 tag names from the whole library using `tags` and `library_version`. |

For example, call `write_objects` with a book followed by its child note.
Use a fresh key from `generate_object_keys` in place of `ABCD2345`:

```json
{
  "resource": "items",
  "objects": [
    {"key": "ABCD2345", "itemType": "book", "title": "My Book"},
    {"itemType": "note", "parentItem": "ABCD2345", "note": "<p>Read chapter 3.</p>"}
  ]
}
```

For collections, send `name` and optionally `parentCollection` (a key, or
`false` for top level). Saved searches take `name` and a `conditions` array
of objects such as `{"condition":"title","operator":"contains","value":"climate"}`.

For batch edits, provide `key` and `version` on each existing object, or
provide their keys and one `library_version` from a recent listing. A key
without either version is treated as new (version `0`). For unversioned
creates the server generates a write token; you can supply your own random
32-character alphanumeric `write_token` to reuse across retries. Zotero
rejects a repeated successful token for 12 hours. Check the `failed` map
even after a successful call: batch results use zero-based input indexes.

Example `update_object` to change collection membership:

```json
{
  "resource": "items",
  "key": "ABCD2345",
  "version": 42,
  "data": {"collections": ["BCDE3456", "CDEF4567"]}
}
```

Arrays replace the **entire** list, even in a partial update. Read current
memberships first and preserve the ones you want. On HTTP 412, check for a
previously applied write or conflicting changes before submitting a new edit.

## Attachment files

Paths refer to files on the machine running the MCP server. Use absolute paths.
The [Zotero File Storage protocol](https://www.zotero.org/support/dev/web_api/v3/file_upload)
handles file hashes, timestamps and registration separately from item edits.

- **New file:** call `upload_attachment` with `{"file_path":"/path/to/paper.pdf","parent_key":"ABCD2345"}`.
  Omit `parent_key` for a standalone attachment. `source_url` records the
  original URL for an imported web attachment. The bytes come from `file_path`.
  The server creates the attachment, requests upload authorization, then
  streams and registers the file unless Zotero already has it.
- **Download:** call `download_attachment` with `attachment_key` and an existing
  `directory`. It verifies the ETag (or `Zotero-File-MD5`) and the downloaded
  bytes against the attachment metadata, restores the filename
  and modification time, and returns `file_path` and `previous_md5`. It does
  not overwrite existing files.
- **Replace:** edit the downloaded file, then call `upload_attachment` with
  `file_path`, `attachment_key`, and the original `previous_md5`. Zotero
  rejects the upload if another client changed the stored file. Omitting
  the hash only works for an attachment with no stored file.
- **Binary diff:** keep the original file and generate a diff externally.
  In addition to the replacement arguments, pass `diff_path` and `algorithm`
  (`xdelta`, `vcdiff`, or `bsdiff`). Keep `file_path` pointing to the complete
  updated file so the server can authorize its final size and checksum.
  If Zotero returns HTTP 405 or 500 for the patch, the server rechecks the
  original hash before falling back to a full transfer. The result reports
  `fallback_from` and `patch_status` when this happens.

If a transfer fails after attachment creation, use the key in the error
to inspect the attachment and resume with `attachment_key` rather than
creating a second record.

## Development

```sh
uv run pytest
uv run ruff check .
uv run ruff format --check .
```

The tests use an in-process MCP client and a mock HTTP transport, with no
Zotero credentials or network access required.

## License

[MIT](LICENSE)
