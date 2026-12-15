"""Zotero OAuth 1.0a key exchange, shared by login and Streamable HTTP."""

import asyncio
import sys
import threading
import webbrowser
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import parse_qs, urlencode, urlsplit

import httpx
from oauthlib.oauth1 import SIGNATURE_TYPE_BODY, Client

REQUEST_URL = "https://www.zotero.org/oauth/request"
AUTHORIZE_URL = "https://www.zotero.org/oauth/authorize"
ACCESS_URL = "https://www.zotero.org/oauth/access"
CALLBACK_PATH = "/callback"
REDIRECT_URI = f"http://127.0.0.1:8888{CALLBACK_PATH}"


class AuthError(Exception):
    """An authorization error safe to display to the user."""


class ZoteroApp:
    def __init__(self, client_key: str, client_secret: str):
        self.client_key = client_key
        self.client_secret = client_secret

    async def _exchange(self, url: str, **params: str) -> tuple[str, str]:
        client = Client(
            self.client_key,
            client_secret=self.client_secret,
            signature_type=SIGNATURE_TYPE_BODY,
            **params,
        )
        _, headers, body = client.sign(
            url,
            http_method="POST",
            headers={"Content-Type": "application/x-www-form-urlencoded"},
            body="",
        )
        try:
            async with httpx.AsyncClient(timeout=15) as http:
                response = await http.post(url, headers=headers, content=body)
        except httpx.HTTPError:
            raise AuthError("Could not reach Zotero for sign-in.") from None
        if not response.is_success:
            raise AuthError(f"Zotero sign-in failed (HTTP {response.status_code}).")
        data = parse_qs(response.text)
        try:
            (token,) = data["oauth_token"]
            (secret,) = data["oauth_token_secret"]
        except (KeyError, ValueError):
            raise AuthError("Invalid OAuth response from Zotero.") from None
        return token, secret

    async def request_token(self, callback: str) -> tuple[str, str]:
        return await self._exchange(REQUEST_URL, callback_uri=callback)

    async def access_key(self, token: str, secret: str, verifier: str) -> str:
        # Zotero issues a permanent Web API key as the OAuth token secret.
        _, key = await self._exchange(
            ACCESS_URL,
            resource_owner_key=token,
            resource_owner_secret=secret,
            verifier=verifier,
        )
        if not key.isascii() or not key.isprintable() or " " in key:
            raise AuthError("Invalid API key returned by Zotero.")
        return key


def authorize_url(token: str) -> str:
    query = urlencode(
        {
            "oauth_token": token,
            "name": "Zotero MCP",
            "library_access": 1,
            "notes_access": 1,
            "write_access": 1,
        }
    )
    return f"{AUTHORIZE_URL}?{query}"


def _browser_verifier(token: str) -> str:
    redirect = urlsplit(REDIRECT_URI)
    done = threading.Event()
    verifier = None

    class Callback(BaseHTTPRequestHandler):
        def log_message(self, *args):
            # The request line contains a one-time verifier.
            pass

        def do_GET(self):
            nonlocal verifier
            target = urlsplit(self.path)
            params = parse_qs(target.query)
            if target.path != CALLBACK_PATH:
                self.send_error(404)
                return
            if params.get("oauth_token") != [token] or done.is_set():
                self.send_error(400, "Invalid sign-in session")
                return
            verifier = params.get("oauth_verifier", [None])[0]
            self.send_response(200 if verifier else 400)
            self.send_header("Content-Type", "text/plain; charset=utf-8")
            self.send_header("Cache-Control", "no-store")
            self.end_headers()
            done.set()
            self.wfile.write(b"Return to the terminal to check Zotero sign-in.")

    with ThreadingHTTPServer((redirect.hostname, redirect.port), Callback) as server:
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        try:
            url = authorize_url(token)
            print(f"Sign in to Zotero in your browser:\n{url}", file=sys.stderr)
            webbrowser.open(url)
            if not done.wait(timeout=180):
                raise AuthError(f"Login timed out. Check the callback: {REDIRECT_URI}")
        finally:
            server.shutdown()
            thread.join()
    if not verifier:
        raise AuthError("Zotero authorization was denied.")
    return verifier


async def login(app: ZoteroApp) -> str:
    token, secret = await app.request_token(REDIRECT_URI)
    verifier = await asyncio.to_thread(_browser_verifier, token)
    return await app.access_key(token, secret, verifier)
