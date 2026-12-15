# Zotero MCP

A [FastMCP](https://github.com/PrefectHQ/fastmcp) server for the
[Zotero Web API v3](https://www.zotero.org/support/dev/web_api/v3/basics).
It runs over stdio or Streamable HTTP and reads and edits online libraries at
`https://api.zotero.org`.
File transfers also use HTTPS storage URLs provided by Zotero, without forwarding
your API key. The server never uses the Zotero desktop API.

Use [Streamable HTTP](#streamable-http) to sign in from an MCP client, or
[stdio](#stdio-default) for a local process. Both support searching, reading
and editing libraries, including [attachment files](#attachment-files).

## Streamable HTTP

1. [Register a Zotero OAuth app](https://www.zotero.org/oauth/apps) with the
   callback `http://127.0.0.1:8888/callback` for local use. Copy the **Client Key**
   and **Client Secret** into the server's environment as `ZOTERO_CLIENT_KEY`
   and `ZOTERO_CLIENT_SECRET`.
2. Install [uv](https://docs.astral.sh/uv/getting-started/installation/) and Git,
   or use [Docker](#docker). With uv, run:

   ```sh
   uvx --from git+https://github.com/trustsquad/zotero-mcp.git zotero-mcp serve
   ```

3. Add **`http://127.0.0.1:8888/mcp`** as a Streamable HTTP server in your MCP
   client. Connect, review the library, notes, write and group permissions on
   Zotero's sign-in page, and approve access. Try `search_items` with `{}`.

Each user signs in separately. FastMCP handles OAuth with PKCE for MCP clients.
The server uses [Zotero's OAuth 1.0a exchange](https://www.zotero.org/support/dev/web_api/v3/oauth)
to obtain a Web API key for each grant. The key stays on the server; clients
receive short-lived MCP access tokens and rotating refresh tokens. HTTP ignores
the stdio environment variables below. To revoke access, remove the key in
[Zotero settings](https://www.zotero.org/settings/keys).

FastMCP stores encrypted grants and client registrations under `oauth-proxy/`
in its user data directory. Set `FASTMCP_HOME` to choose a private, persistent
directory. Keep it, the app credentials and the public origin stable across
restarts so clients can reconnect.

Use `--host` and `--port` to change the listener. Behind an HTTPS reverse
proxy, pass `--base-url https://mcp.example.com` and forward the entire origin,
including OAuth and discovery routes. Register `https://mcp.example.com/callback`
with Zotero and connect to `https://mcp.example.com/mcp`. Only loopback client
callbacks are trusted by default. For hosted clients, add each trusted callback
with `--client-redirect-uri https://client.example.com/callback` (repeatable).

Client ID Metadata Documents (CIMD) are enabled by default. If a client's
metadata URL resolves to a private address, add `--disable-cimd` to use Dynamic
Client Registration at `/register` with compatible clients. Keep the
`--client-redirect-uri` options for hosted callbacks.

### Docker

With the OAuth app credentials exported in your shell, run:

```sh
docker run --rm -p 127.0.0.1:8888:8888 \
  -e ZOTERO_CLIENT_KEY -e ZOTERO_CLIENT_SECRET \
  -v zotero-mcp-data:/data \
  ghcr.io/trustsquad/zotero-mcp:latest
```

Connect to `http://127.0.0.1:8888/mcp`. For a reverse proxy, append
`--base-url https://mcp.example.com` after the image name. The volume at
`/data` preserves OAuth sessions across container replacements. The container
runs as UID `10001`, which needs write access to `/data` for bind mounts.

GitHub Actions builds Linux AMD64 and ARM64 images on pull requests to `main`.
Pushes to `main` publish `latest` to GHCR, and Git tags matching `v*` publish
the matching image tag. Both also publish a `sha-<short-commit>` tag.

## Stdio (default)

Install [uv](https://docs.astral.sh/uv/getting-started/installation/) and Git.
Configure your MCP client to launch a **stdio** server with this command:

```sh
uvx --from git+https://github.com/trustsquad/zotero-mcp.git zotero-mcp
```

`uvx` comes with uv and fetches the server directly from GitHub. To try it
without an API key, set `ZOTERO_USER_ID` to `475425` in the server's environment
to use Zotero's public example library. For clients that use `mcpServers` JSON:

```json
{
  "mcpServers": {
    "zotero": {
      "command": "uvx",
      "args": ["--from", "git+https://github.com/trustsquad/zotero-mcp.git", "zotero-mcp"],
      "env": { "ZOTERO_USER_ID": "475425" }
    }
  }
}
```

Restart the client and ask: “Search Zotero for ‘Zotero’, then give me an APA
reference for the first result.” If the client can't find `uvx`, set `command`
to the absolute path of the `uvx` executable.

### Connect your library

For a private library, [create a dedicated Zotero API key](https://www.zotero.org/settings/keys/new)
with read access to the relevant library and, if needed, notes and files.
Enable **write access** for edits and **file editing** for uploads. Group
permissions and the library owner's storage quota also apply.
**Remove the example `ZOTERO_USER_ID`** and supply `ZOTERO_API_KEY` through
the client's environment or secret settings. The server resolves your user
ID from `/keys/current` once per process. Keys are sent as headers.

Alternatively, with the OAuth app credentials and local callback from
[Streamable HTTP](#streamable-http), run this once to create a key in your browser:

```sh
uvx --from git+https://github.com/trustsquad/zotero-mcp.git zotero-mcp login
```

Copy the printed `ZOTERO_API_KEY` into your client's secret settings. The
stdio server only needs the key, not the app credentials.

| Environment variable | Purpose |
| --- | --- |
| `ZOTERO_API_KEY` | Required for private data and all writes. Enough on its own for your personal library. |
| `ZOTERO_USER_ID` | Numeric [user ID](https://www.zotero.org/settings/keys), not username. Overrides key-based ID discovery. |
| `ZOTERO_GROUP_ID` | Optional numeric group ID to use as the default library. |

Pass `group_id` on any library tool to override the default for that call.
Use `list_groups` to find group IDs for the configured user. Public groups
with public library access can be queried by ID without any configuration.

To keep credentials in a local file, put `ZOTERO_API_KEY=...` in a `.env` file.
Add `--env-file` and the file's absolute path as separate arguments before
`--from` in your client's `uvx` configuration.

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

The [Zotero File Storage protocol](https://www.zotero.org/support/dev/web_api/v3/file_upload)
handles file hashes, timestamps and registration separately from item edits.
Use the **attachment** key, not its parent paper's key, for downloads and
replacements. Pass `group_id` to `download_attachment` or `upload_attachment`
for a group library.

### HTTP transfers

The MCP tools return one-use URLs for transferring bytes outside the conversation.
Use an HTTP client such as `curl` on the machine with the file. The URLs are
temporary bearer credentials: anyone with the URL can perform that one transfer.
Keep them private, omit credentials and do not follow redirects.

**Download:** Call `download_attachment` with `{"attachment_key":"FILE2345"}`.
The server checks Zotero's file metadata and MD5 before returning `download_url`,
`filename`, `filesize`, `mtime` (Unix milliseconds), `md5` and `previous_md5`.
Use the URL for a single GET, choosing a new local filename:

```sh
curl --fail --no-clobber --output paper.pdf "$DOWNLOAD_URL"
```

Check the byte count and MD5 against the result. Keep `previous_md5` to replace
the file later.

**Upload:**

1. Call `prepare_attachment_upload` with `filename` (no path), `filesize` in
   bytes, and the new file's lowercase `md5`. Optionally include `mtime` in
   Unix milliseconds. For example, on macOS, get the size and hash with
   `wc -c < paper.pdf` and `md5 -q paper.pdf`.
2. PUT the raw bytes to the returned `upload_url`:

   ```sh
   curl --fail --upload-file paper.pdf "$UPLOAD_URL"
   ```

3. After HTTP `204`, call `upload_attachment` with the returned `upload_id`
   using the same OAuth grant. Include `parent_key` for a child attachment,
   or omit it for a standalone file. To **replace** a file, pass `attachment_key`
   and the original `previous_md5` instead. Only this final call writes to Zotero.

Each URL expires after five minutes. A successful PUT gives you five minutes
to finalize the upload. A failed transfer or finalization requires a fresh
upload or download. If Zotero already created the attachment, reuse its key
when retrying.

Files are limited to 256 MiB each, with up to four transfers per grant and
16 per server. The server streams through private temporary files, cleaned up
on completion, error, expiry or shutdown. Pending transfers are local to one
process. Route `/transfers/` to the same instance as `/mcp`, allow PUT and GET,
and exclude transfer URLs from proxy access logs.

### Stdio transfers

Use absolute paths on the machine running the MCP server.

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
