import argparse
import asyncio
import os
from ipaddress import ip_address
from urllib.parse import urlsplit

from pydantic import AnyHttpUrl

from .auth import REDIRECT_URI, AuthError, ZoteroApp, login


def _serve(args: argparse.Namespace, app: ZoteroApp) -> None:
    if not 1 <= args.port <= 65535:
        raise AuthError("--port must be between 1 and 65535.")
    host = "127.0.0.1" if args.host == "localhost" else args.host
    address = f"[{host}]" if ":" in host else host
    url = AnyHttpUrl(args.base_url or f"http://{address}:{args.port}")
    if url.path != "/" or url.query or url.fragment or url.username or url.password:
        raise AuthError(
            "--base-url must be an origin such as https://zotero.example.com."
        )
    if url.scheme == "http":
        try:
            loopback = ip_address(url.host.strip("[]")).is_loopback
        except ValueError:
            loopback = False
        if not loopback:
            raise AuthError("Use an HTTPS --base-url outside loopback IP addresses.")

    from .http_auth import ZoteroOAuth
    from .server import create_server

    auth = ZoteroOAuth(
        app,
        str(url).rstrip("/"),
        args.client_redirect_uri,
        enable_cimd=args.enable_cimd,
    )
    create_server(auth=auth).run(
        transport="http",
        host=host,
        port=args.port,
        path="/mcp",
        allowed_hosts=[url.host],
        stateless_http=True,
        show_banner=False,
        # Callback URLs contain OAuth credentials.
        uvicorn_config={"access_log": False},
    )


def main() -> None:
    parser = argparse.ArgumentParser(
        description="Run Zotero MCP over stdio (default) or Streamable HTTP."
    )
    commands = parser.add_subparsers(dest="command")
    commands.add_parser(
        "login",
        help=f"Sign in via {REDIRECT_URI} and print a Zotero API key for stdio",
    )
    serve = commands.add_parser(
        "serve",
        help="Serve /mcp over HTTP with Zotero OAuth",
        description="Serve /mcp using ZOTERO_CLIENT_KEY and ZOTERO_CLIENT_SECRET. Register /callback.",
    )
    redirect = urlsplit(REDIRECT_URI)
    serve.add_argument(
        "--host", default=redirect.hostname, help="Bind address (default: %(default)s)"
    )
    serve.add_argument(
        "--port", type=int, default=redirect.port, help="Port (default: %(default)s)"
    )
    serve.add_argument(
        "--base-url", help="Public origin behind a proxy, e.g. https://mcp.example.com"
    )
    serve.add_argument(
        "--client-redirect-uri",
        action="append",
        help="Trust an additional MCP client callback URI (repeatable; loopback is built in)",
    )
    serve.add_argument(
        "--disable-cimd",
        dest="enable_cimd",
        action="store_false",
        help="Disable Client ID Metadata Documents and keep dynamic registration at /register",
    )
    args = parser.parse_args()
    if not args.command:
        from .server import mcp

        mcp.run(transport="stdio", show_banner=False)
        return

    try:
        key = os.getenv("ZOTERO_CLIENT_KEY", "").strip()
        secret = os.getenv("ZOTERO_CLIENT_SECRET", "").strip()
        if not key or not secret:
            raise AuthError("Set ZOTERO_CLIENT_KEY and ZOTERO_CLIENT_SECRET.")
        app = ZoteroApp(key, secret)
        if args.command == "serve":
            _serve(args, app)
        else:
            print(f"ZOTERO_API_KEY={asyncio.run(login(app))}")
    except (AuthError, OSError, ValueError) as exc:
        parser.exit(1, f"Zotero: {exc}\n")
