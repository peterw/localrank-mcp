"""HTTP app: Streamable HTTP at /mcp, legacy SSE, and OAuth 2.1."""

from __future__ import annotations

import os
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from pydantic import AnyHttpUrl
import uvicorn
from starlette.authentication import AuthCredentials
from starlette.applications import Starlette
from starlette.middleware import Middleware
from starlette.middleware.authentication import AuthenticationMiddleware
from starlette.middleware.cors import CORSMiddleware
from starlette.requests import HTTPConnection, Request
from starlette.responses import JSONResponse, Response
from starlette.routing import Route
from starlette.types import ASGIApp, Receive, Scope, Send

from mcp.server.auth.middleware.bearer_auth import (
    AuthenticatedUser,
    BearerAuthBackend,
    RequireAuthMiddleware,
)
from mcp.server.auth.provider import AccessToken, TokenVerifier
from mcp.server.auth.routes import (
    build_metadata,
    build_resource_metadata_url,
    create_auth_routes,
    create_protected_resource_routes,
)
from mcp.server.auth.settings import ClientRegistrationOptions, RevocationOptions
from mcp.server.sse import SseServerTransport
from mcp.server.streamable_http_manager import StreamableHTTPSessionManager
from .context import current_api_key, current_scopes, current_token, set_transport
from .oauth import (
    DEFAULT_SCOPES,
    VALID_SCOPES,
    LocalRankOAuthProvider,
    OAuthStore,
    make_api_key_validator,
    public_urls,
)
from .tools import READ, WRITE

MCP_JSON_RESPONSE = os.getenv("LOCALRANK_MCP_JSON_RESPONSE", "").lower() in {"1", "true", "yes"}


class ApiKeyOrBearerBackend(BearerAuthBackend):
    """OAuth Bearer tokens, plus LocalRank API keys in header or legacy query param."""

    def __init__(self, token_verifier: TokenVerifier, *, resource_server_url: AnyHttpUrl | None = None):
        super().__init__(token_verifier, resource_server_url=resource_server_url)
        self._resource = str(resource_server_url) if resource_server_url else None

    async def authenticate(self, conn: HTTPConnection):
        result = await super().authenticate(conn)
        if result:
            return result
        api_key = extract_api_key(conn)
        if not api_key:
            return None
        token = AccessToken(
            token=api_key,
            client_id="api-key",
            scopes=[READ, WRITE],
            resource=self._resource,
            subject="localrank-user",
            claims={"api_key": api_key},
        )
        return AuthCredentials(token.scopes), AuthenticatedUser(token)


def extract_api_key(conn: HTTPConnection) -> str:
    authorization = conn.headers.get("authorization") or ""
    lowered = authorization.lower()
    if lowered.startswith("api-key "):
        return authorization[8:].strip()
    if lowered.startswith("apikey "):
        return authorization[7:].strip()
    for header in ("x-api-key", "x-apikey"):
        value = conn.headers.get(header)
        if value:
            return value.strip()
    return (conn.query_params.get("api_key") or "").strip()


class LocalRankTokenVerifier:
    def __init__(self, provider: LocalRankOAuthProvider):
        self.provider = provider

    async def verify_token(self, token: str) -> AccessToken | None:
        if token.startswith("lr_") and not token.startswith("lrm_"):
            return AccessToken(
                token=token,
                client_id="api-key",
                scopes=[READ, WRITE],
                resource=self.provider.resource,
                subject="localrank-user",
                claims={"api_key": token, "iss": self.provider.issuer},
            )
        return await self.provider.load_access_token(token)


class BindLocalRankAuthMiddleware:
    """Copy the verified identity into context vars used by tool handlers."""

    def __init__(self, app: ASGIApp):
        self.app = app

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] == "http":
            user = scope.get("user")
            if isinstance(user, AuthenticatedUser):
                access = user.access_token
                claims = access.claims or {}
                api_key = str(claims.get("api_key") or "")
                if api_key:
                    current_api_key.set(api_key)
                current_token.set("")
                current_scopes.set(tuple(access.scopes or ()))
            else:
                current_scopes.set(())
        await self.app(scope, receive, send)


def create_http_app(
    mcp_server,
    *,
    public_base: str,
    api_base: str,
    oauth_db_path: str,
    user_agent: str,
    json_response: bool | None = None,
    stateless: bool = False,
    validate_api_key=None,
    store: OAuthStore | None = None,
):
    issuer, resource = public_urls(public_base)
    issuer_url = AnyHttpUrl(issuer)
    resource_url = AnyHttpUrl(resource)
    oauth_store = store or OAuthStore(oauth_db_path)
    provider = LocalRankOAuthProvider(
        issuer=issuer,
        resource=resource,
        store=oauth_store,
        validate_api_key=validate_api_key or make_api_key_validator(api_base, user_agent),
    )
    verifier = LocalRankTokenVerifier(provider)
    registration = ClientRegistrationOptions(
        enabled=True,
        valid_scopes=VALID_SCOPES,
        default_scopes=DEFAULT_SCOPES,
    )
    revocation = RevocationOptions(enabled=True)
    metadata = build_metadata(
        issuer_url,
        AnyHttpUrl("https://github.com/peterw/localrank-mcp"),
        registration,
        revocation,
    )
    auth_routes = [
        route
        for route in create_auth_routes(
            provider=provider,
            issuer_url=issuer_url,
            service_documentation_url=AnyHttpUrl("https://github.com/peterw/localrank-mcp"),
            client_registration_options=registration,
            revocation_options=revocation,
        )
        if route.path != "/.well-known/oauth-authorization-server"
    ]
    resource_routes = create_protected_resource_routes(
        resource_url=resource_url,
        authorization_servers=[issuer_url],
        scopes_supported=VALID_SCOPES,
        resource_name="LocalRank",
        resource_documentation=AnyHttpUrl("https://github.com/peterw/localrank-mcp"),
    )

    session_manager = StreamableHTTPSessionManager(
        app=mcp_server,
        json_response=MCP_JSON_RESPONSE if json_response is None else json_response,
        stateless=stateless,
    )
    resource_metadata_url = build_resource_metadata_url(resource_url)
    mcp_asgi = RequireAuthMiddleware(
        session_manager.handle_request,
        required_scopes=[READ],
        resource_metadata_url=resource_metadata_url,
    )
    sse = SseServerTransport("/messages/")

    async def handle_sse(request: Request):
        set_transport("sse")
        _bind_legacy_sse_auth(request)
        async with sse.connect_sse(request.scope, request.receive, request._send) as streams:
            await mcp_server.run(streams[0], streams[1], mcp_server.create_initialization_options())

    async def handle_messages(request: Request):
        set_transport("sse")
        _bind_legacy_sse_auth(request)
        await sse.handle_post_message(request.scope, request.receive, request._send)

    async def health(_request: Request) -> JSONResponse:
        return JSONResponse({"status": "ok", "transport": ["mcp", "sse"]})

    async def authorization_server_metadata(_request: Request) -> JSONResponse:
        payload = metadata.model_dump(mode="json", exclude_none=True)
        payload["client_id_metadata_document_supported"] = True
        payload["token_endpoint_auth_methods_supported"] = [
            "none",
            "client_secret_post",
            "client_secret_basic",
        ]
        payload["authorization_response_iss_parameter_supported"] = True
        payload["code_challenge_methods_supported"] = ["S256"]
        payload["scopes_supported"] = VALID_SCOPES
        return JSONResponse(payload)

    async def protected_resource_root(_request: Request) -> JSONResponse:
        return JSONResponse(
            {
                "resource": resource,
                "authorization_servers": [issuer],
                "scopes_supported": VALID_SCOPES,
                "bearer_methods_supported": ["header"],
                "resource_name": "LocalRank",
                "resource_documentation": "https://github.com/peterw/localrank-mcp",
                "resource_policy_uri": "https://localrank.so/privacy",
            }
        )

    async def consent_get(request: Request) -> Response:
        state = request.query_params.get("state")
        if not state:
            return JSONResponse({"error": "invalid_request", "error_description": "Missing state"}, 400)
        return provider.consent_page(state)

    async def consent_post(request: Request) -> Response:
        return await provider.handle_consent(request)

    @asynccontextmanager
    async def lifespan(_app: Starlette) -> AsyncIterator[None]:
        set_transport("http")
        async with session_manager.run():
            yield

    routes = [
        Route("/.well-known/oauth-authorization-server", authorization_server_metadata, methods=["GET", "OPTIONS"]),
        Route("/.well-known/oauth-protected-resource", protected_resource_root, methods=["GET", "OPTIONS"]),
        *resource_routes,
        *auth_routes,
        Route("/consent", consent_get, methods=["GET"]),
        Route("/consent", consent_post, methods=["POST"]),
        Route("/mcp", endpoint=mcp_asgi, methods=["GET", "POST", "DELETE", "OPTIONS"]),
        Route("/sse", endpoint=handle_sse),
        Route("/messages/", endpoint=handle_messages, methods=["POST"]),
        Route("/health", endpoint=health),
    ]

    app = Starlette(
        routes=routes,
        lifespan=lifespan,
        middleware=[
            Middleware(
                CORSMiddleware,
                allow_origins=["*"],
                allow_methods=["GET", "POST", "DELETE", "OPTIONS"],
                allow_headers=["*"],
                expose_headers=["Mcp-Session-Id", "WWW-Authenticate"],
            ),
            Middleware(
                AuthenticationMiddleware,
                backend=ApiKeyOrBearerBackend(verifier, resource_server_url=resource_url),
            ),
            Middleware(BindLocalRankAuthMiddleware),
        ],
    )
    app.state.oauth_provider = provider
    app.state.session_manager = session_manager
    app.state.resource = resource
    app.state.issuer = issuer
    app.state.resource_metadata_url = str(resource_metadata_url)
    return app


def _bind_legacy_sse_auth(request: Request) -> None:
    api_key = extract_api_key(request)
    if api_key:
        current_api_key.set(api_key)
        current_scopes.set((READ, WRITE))
    authorization = request.headers.get("authorization") or ""
    if authorization.lower().startswith("bearer "):
        current_token.set(authorization[7:])


def serve_http(mcp_server, port: int, **kwargs) -> None:
    app = create_http_app(mcp_server, **kwargs)
    uvicorn.run(app, host="0.0.0.0", port=port)
