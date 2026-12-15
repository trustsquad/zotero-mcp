"""Bridge FastMCP's OAuth 2.1 endpoints to Zotero's OAuth 1.0a key exchange."""

import hashlib
import secrets
from contextlib import asynccontextmanager
from contextvars import ContextVar
from urllib.parse import parse_qs, urlencode, urlsplit

import httpx
from fastmcp.server.auth import (
    AccessToken,
    OAuthProxy,
    TokenVerificationError,
    TokenVerifier,
)
from fastmcp.server.auth.jwt_issuer import derive_jwt_key
from fastmcp.server.auth.oauth_proxy.upstream import OAuthError
from fastmcp.utilities.token_cache import TokenCache
from starlette.requests import Request
from starlette.responses import PlainTextResponse, Response
from starlette.routing import Route

from .auth import (
    ACCESS_URL,
    AUTHORIZE_URL,
    CALLBACK_PATH,
    AuthError,
    ZoteroApp,
    authorize_url,
)

_PENDING = "zotero-request-tokens"
_request_token: ContextVar[tuple[str, str]] = ContextVar("zotero_request_token")


class ZoteroVerifier(TokenVerifier):
    def __init__(self):
        super().__init__()
        self.cache = TokenCache(ttl_seconds=60)

    async def verify_token(self, token: str) -> AccessToken | None:
        hit, cached = self.cache.get(token)
        if hit:
            return cached
        try:
            async with httpx.AsyncClient(timeout=15) as http:
                response = await http.get(
                    "https://api.zotero.org/keys/current",
                    headers={"Zotero-API-Key": token, "Zotero-API-Version": "3"},
                )
            if response.status_code in (401, 403, 404):
                return None
            response.raise_for_status()
            user_id = str(response.json()["userID"])
            if not user_id.isdecimal() or int(user_id) < 1:
                raise ValueError
        except (httpx.HTTPError, KeyError, TypeError, ValueError):
            raise TokenVerificationError(
                "Could not verify the Zotero account."
            ) from None
        result = AccessToken(token=token, client_id=user_id, subject=user_id, scopes=[])
        self.cache.set(token, result)
        return result


class _TokenExchange:
    """FastMCP upstream client. Only the proxy sees the non-expiring API key."""

    def __init__(self, app: ZoteroApp, verifier: ZoteroVerifier):
        self.app = app
        self.verifier = verifier

    async def fetch_token(self, *, code: str, **kwargs) -> dict[str, str]:
        token, secret = _request_token.get()
        key = await self.app.access_key(token, secret, code)
        # FastMCP stores both fields encrypted and issues its own short-lived
        # access token and rotating refresh token to the MCP client.
        return {
            "access_token": key,
            "refresh_token": key,
            "grant_id": secrets.token_hex(16),
        }

    async def refresh_token(self, *, refresh_token: str, **kwargs) -> dict[str, str]:
        # Zotero keys don't rotate. Check the grant instead of exchanging it.
        if not await self.verifier.verify_token(refresh_token):
            raise OAuthError("invalid_grant")
        return {"access_token": refresh_token}


class ZoteroOAuth(OAuthProxy):
    def __init__(
        self,
        app: ZoteroApp,
        base_url: str,
        client_redirect_uris: list[str] | None = None,
        *,
        enable_cimd: bool = True,
    ):
        verifier = ZoteroVerifier()
        self._exchange = _TokenExchange(app, verifier)
        super().__init__(
            base_url=base_url,
            enable_cimd=enable_cimd,
            redirect_path=CALLBACK_PATH,
            upstream_authorization_endpoint=AUTHORIZE_URL,
            upstream_token_endpoint=ACCESS_URL,
            upstream_client_id=app.client_key,
            jwt_signing_key=derive_jwt_key(
                high_entropy_material=app.client_secret,
                salt=f"zotero-mcp:{app.client_key}:{base_url}",
            ),
            token_verifier=verifier,
            forward_pkce=False,  # PKCE is between the MCP client and FastMCP.
            forward_resource=False,
            require_authorization_consent="external",
            allowed_client_redirect_uris=[
                "http://127.0.0.1:*",
                "http://localhost:*",
                "http://[::1]:*",
                *(client_redirect_uris or []),
            ],
        )

    @asynccontextmanager
    async def _upstream_oauth_client(self):
        yield self._exchange

    async def _extract_upstream_claims(self, idp_tokens):
        # Keep the same grant identity across MCP token refreshes, even if
        # multiple authorizations belong to the same Zotero user.
        if grant_id := idp_tokens.get("grant_id"):
            return {"grant_id": grant_id}
        return None

    def get_routes(self, mcp_path: str | None = None) -> list[Route]:
        routes = super().get_routes(mcp_path)
        route = next(route for route in routes if route.path == "/authorize")

        async def start(request: Request) -> Response:
            response = await route.endpoint(request)
            location = response.headers.get("location", "")
            if not location.startswith(AUTHORIZE_URL + "?"):
                return response
            # Zotero returns the temporary token instead of an OAuth 2 state.
            # Bind it to FastMCP's transaction and the initiating browser.
            params = parse_qs(urlsplit(location).query)
            state = params["state"][0]
            try:
                token, secret = await self._exchange.app.request_token(
                    params["redirect_uri"][0]
                )
            except AuthError as exc:
                return PlainTextResponse(str(exc), status_code=502)
            await self._client_storage.put(
                collection=_PENDING,
                key=hashlib.sha256(token.encode()).hexdigest(),
                value={"state": state, "secret": secret},
                ttl=15 * 60,
            )
            response.headers["location"] = authorize_url(token)
            self._set_consent_binding_cookie(response, state, state)
            return response

        routes[routes.index(route)] = Route(route.path, start, methods=route.methods)
        return routes

    async def _handle_idp_callback(self, request: Request) -> Response:
        token = request.query_params.get("oauth_token", "")
        verifier = request.query_params.get("oauth_verifier")
        key = hashlib.sha256(token.encode()).hexdigest()
        pending = await self._client_storage.get(collection=_PENDING, key=key)
        if (
            not pending
            or not self._verify_consent_binding_cookie(
                request, pending["state"], pending["state"]
            )
            or not await self._client_storage.delete(collection=_PENDING, key=key)
        ):
            return PlainTextResponse("Invalid Zotero sign-in session.", status_code=400)

        # Pass only the verifier as the authorization code. Keep the signing
        # credential local to this callback while FastMCP validates the
        # transaction, exchanges the code and redirects to the MCP client.
        params = {"state": pending["state"]}
        if verifier:
            params["code"] = verifier
        else:
            params["error"] = "access_denied"
        callback = Request(
            {**request.scope, "query_string": urlencode(params).encode()}
        )
        context = _request_token.set((token, pending["secret"]))
        try:
            return await super()._handle_idp_callback(callback)
        finally:
            _request_token.reset(context)
