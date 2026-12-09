"""MCP server acting as its own OAuth 2.1 authorization server.

LocalRank login lives in the main app (app.localrank.so), not here. Claude and
ChatGPT need an OAuth authorization server on the MCP host: protected resource
metadata, authorization-server metadata, PKCE S256, and either dynamic client
registration (RFC 7591) or Client ID Metadata Documents (CIMD).

Consent on this server asks the user to paste a LocalRank API key from
https://app.localrank.so/mcp. The issued access token is an MCP token that maps
to that key. LocalRank API keys still work as a fallback via Authorization
Api-Key / Bearer lr_... / X-Api-Key; they are never required in the URL.
"""

from __future__ import annotations

import json
import logging
import secrets
import sqlite3
import threading
import time
from pathlib import Path
from typing import Any, Callable
from urllib.parse import quote, urlparse

import httpx
from pydantic import AnyUrl, ValidationError
from starlette.exceptions import HTTPException
from starlette.requests import Request
from starlette.responses import HTMLResponse, RedirectResponse, Response

from mcp.server.auth.provider import (
    AccessToken,
    AuthorizationCode,
    AuthorizationParams,
    OAuthAuthorizationServerProvider,
    RefreshToken,
    TokenError,
    construct_redirect_uri,
)
from mcp.shared.auth import OAuthClientInformationFull, OAuthToken

from .tools import SCOPES

logger = logging.getLogger("localrank_mcp")

READ_SCOPE, WRITE_SCOPE = SCOPES
VALID_SCOPES = [READ_SCOPE, WRITE_SCOPE]
DEFAULT_SCOPES = [READ_SCOPE, WRITE_SCOPE]
ACCESS_TOKEN_TTL = 3600
REFRESH_TOKEN_TTL = 30 * 24 * 3600
AUTH_CODE_TTL = 300
STATE_TTL = 600

API_KEY_CREATE_URL = "https://app.localrank.so/mcp"
PRIVACY_URL = "https://localrank.so/privacy"


def public_urls(public_base: str) -> tuple[str, str]:
    """Return (issuer, resource) from the public MCP host URL."""
    base = public_base.rstrip("/")
    if base.endswith("/mcp"):
        issuer = base[: -len("/mcp")].rstrip("/") or base
        resource = base if base.endswith("/mcp") else f"{issuer}/mcp"
    else:
        issuer = base
        resource = f"{base}/mcp"
    return issuer, resource


def looks_like_cimd_client_id(client_id: str) -> bool:
    parsed = urlparse(client_id)
    if parsed.scheme not in ("https", "http") or not parsed.netloc or parsed.path in ("", "/"):
        return False
    if parsed.scheme == "http":
        host = (parsed.hostname or "").lower()
        return host in {"localhost", "127.0.0.1"}
    return True


class OAuthStore:
    """SQLite persistence for OAuth clients, codes, and tokens. No secrets in git."""

    def __init__(self, path: str):
        self.path = path
        if path != ":memory:":
            Path(path).parent.mkdir(parents=True, exist_ok=True)
        self._lock = threading.Lock()
        self._conn = sqlite3.connect(path, check_same_thread=False)
        self._conn.execute("PRAGMA journal_mode=WAL")
        self._conn.executescript(
            """
            CREATE TABLE IF NOT EXISTS clients (
                client_id TEXT PRIMARY KEY,
                payload TEXT NOT NULL
            );
            CREATE TABLE IF NOT EXISTS auth_codes (
                code TEXT PRIMARY KEY,
                payload TEXT NOT NULL,
                api_key TEXT NOT NULL,
                expires_at REAL NOT NULL
            );
            CREATE TABLE IF NOT EXISTS access_tokens (
                token TEXT PRIMARY KEY,
                payload TEXT NOT NULL,
                api_key TEXT NOT NULL,
                refresh_token TEXT,
                expires_at INTEGER
            );
            CREATE TABLE IF NOT EXISTS refresh_tokens (
                token TEXT PRIMARY KEY,
                payload TEXT NOT NULL,
                api_key TEXT NOT NULL,
                expires_at INTEGER
            );
            CREATE TABLE IF NOT EXISTS states (
                state TEXT PRIMARY KEY,
                payload TEXT NOT NULL,
                expires_at REAL NOT NULL
            );
            """
        )
        self._conn.commit()

    def close(self) -> None:
        with self._lock:
            self._conn.close()

    def _execute(self, sql: str, params: tuple = ()) -> sqlite3.Cursor:
        with self._lock:
            cur = self._conn.execute(sql, params)
            self._conn.commit()
            return cur

    def put_client(self, client: OAuthClientInformationFull) -> None:
        if not client.client_id:
            raise ValueError("client_id is required")
        self._execute(
            "INSERT OR REPLACE INTO clients(client_id, payload) VALUES (?, ?)",
            (client.client_id, json.dumps(client.model_dump(mode="json"))),
        )

    def get_client(self, client_id: str) -> OAuthClientInformationFull | None:
        cur = self._execute("SELECT payload FROM clients WHERE client_id = ?", (client_id,))
        row = cur.fetchone()
        if not row:
            return None
        return OAuthClientInformationFull.model_validate(json.loads(row[0]))

    def put_state(self, state: str, payload: dict[str, Any]) -> None:
        self._execute(
            "INSERT OR REPLACE INTO states(state, payload, expires_at) VALUES (?, ?, ?)",
            (state, json.dumps(payload), time.time() + STATE_TTL),
        )

    def pop_state(self, state: str) -> dict[str, Any] | None:
        cur = self._execute(
            "SELECT payload, expires_at FROM states WHERE state = ?",
            (state,),
        )
        row = cur.fetchone()
        self._execute("DELETE FROM states WHERE state = ?", (state,))
        if not row:
            return None
        payload, expires_at = row
        if expires_at < time.time():
            return None
        return json.loads(payload)

    def peek_state(self, state: str) -> dict[str, Any] | None:
        cur = self._execute(
            "SELECT payload, expires_at FROM states WHERE state = ?",
            (state,),
        )
        row = cur.fetchone()
        if not row:
            return None
        payload, expires_at = row
        if expires_at < time.time():
            return None
        return json.loads(payload)

    def put_code(self, code: AuthorizationCode, api_key: str) -> None:
        self._execute(
            "INSERT OR REPLACE INTO auth_codes(code, payload, api_key, expires_at) VALUES (?, ?, ?, ?)",
            (code.code, json.dumps(code.model_dump(mode="json")), api_key, code.expires_at),
        )

    def get_code(self, code: str) -> tuple[AuthorizationCode, str] | None:
        cur = self._execute(
            "SELECT payload, api_key, expires_at FROM auth_codes WHERE code = ?",
            (code,),
        )
        row = cur.fetchone()
        if not row:
            return None
        payload, api_key, expires_at = row
        if expires_at < time.time():
            self._execute("DELETE FROM auth_codes WHERE code = ?", (code,))
            return None
        return AuthorizationCode.model_validate(json.loads(payload)), api_key

    def delete_code(self, code: str) -> None:
        self._execute("DELETE FROM auth_codes WHERE code = ?", (code,))

    def put_access_token(self, token: AccessToken, api_key: str, refresh_token: str | None) -> None:
        self._execute(
            "INSERT OR REPLACE INTO access_tokens(token, payload, api_key, refresh_token, expires_at) VALUES (?, ?, ?, ?, ?)",
            (
                token.token,
                json.dumps(token.model_dump(mode="json")),
                api_key,
                refresh_token,
                token.expires_at,
            ),
        )

    def get_access_token(self, token: str) -> tuple[AccessToken, str] | None:
        cur = self._execute(
            "SELECT payload, api_key, expires_at FROM access_tokens WHERE token = ?",
            (token,),
        )
        row = cur.fetchone()
        if not row:
            return None
        payload, api_key, expires_at = row
        if expires_at is not None and expires_at < int(time.time()):
            self._execute("DELETE FROM access_tokens WHERE token = ?", (token,))
            return None
        access = AccessToken.model_validate(json.loads(payload))
        claims = dict(access.claims or {})
        claims["api_key"] = api_key
        access.claims = claims
        return access, api_key

    def put_refresh_token(self, token: RefreshToken, api_key: str) -> None:
        self._execute(
            "INSERT OR REPLACE INTO refresh_tokens(token, payload, api_key, expires_at) VALUES (?, ?, ?, ?)",
            (token.token, json.dumps(token.model_dump(mode="json")), api_key, token.expires_at),
        )

    def get_refresh_token(self, token: str) -> tuple[RefreshToken, str] | None:
        cur = self._execute(
            "SELECT payload, api_key, expires_at FROM refresh_tokens WHERE token = ?",
            (token,),
        )
        row = cur.fetchone()
        if not row:
            return None
        payload, api_key, expires_at = row
        if expires_at is not None and expires_at < int(time.time()):
            self._execute("DELETE FROM refresh_tokens WHERE token = ?", (token,))
            return None
        return RefreshToken.model_validate(json.loads(payload)), api_key

    def delete_access_token(self, token: str) -> str | None:
        cur = self._execute(
            "SELECT refresh_token FROM access_tokens WHERE token = ?",
            (token,),
        )
        row = cur.fetchone()
        self._execute("DELETE FROM access_tokens WHERE token = ?", (token,))
        return row[0] if row else None

    def delete_refresh_token(self, token: str) -> None:
        cur = self._execute(
            "SELECT token FROM access_tokens WHERE refresh_token = ?",
            (token,),
        )
        for (access,) in cur.fetchall():
            self._execute("DELETE FROM access_tokens WHERE token = ?", (access,))
        self._execute("DELETE FROM refresh_tokens WHERE token = ?", (token,))


ValidateApiKey = Callable[[str], bool]


class LocalRankOAuthProvider(OAuthAuthorizationServerProvider[AuthorizationCode, RefreshToken, AccessToken]):
    def __init__(
        self,
        *,
        issuer: str,
        resource: str,
        store: OAuthStore,
        validate_api_key: ValidateApiKey,
        cimd_http: Callable[[str], dict[str, Any] | None] | None = None,
    ):
        self.issuer = issuer.rstrip("/")
        self.resource = resource.rstrip("/")
        self.store = store
        self.validate_api_key = validate_api_key
        self._cimd_http = cimd_http or _fetch_cimd

    async def get_client(self, client_id: str) -> OAuthClientInformationFull | None:
        existing = self.store.get_client(client_id)
        if existing:
            return existing
        if looks_like_cimd_client_id(client_id):
            return self._register_cimd_client(client_id)
        return None

    def _register_cimd_client(self, client_id: str) -> OAuthClientInformationFull | None:
        try:
            document = self._cimd_http(client_id)
        except Exception:
            logger.info(json.dumps({"flow": "oauth_cimd", "outcome": "fetch_error"}))
            return None
        if not document:
            return None
        try:
            metadata = {
                **document,
                "client_id": client_id,
                "token_endpoint_auth_method": document.get("token_endpoint_auth_method") or "none",
                "client_secret": None,
            }
            client = OAuthClientInformationFull.model_validate(metadata)
        except ValidationError:
            logger.info(json.dumps({"flow": "oauth_cimd", "outcome": "invalid_metadata"}))
            return None
        if client.token_endpoint_auth_method not in (None, "none"):
            return None
        client.token_endpoint_auth_method = "none"
        self.store.put_client(client)
        return client

    async def register_client(self, client_info: OAuthClientInformationFull) -> None:
        self.store.put_client(client_info)

    async def authorize(self, client: OAuthClientInformationFull, params: AuthorizationParams) -> str:
        state = params.state or secrets.token_urlsafe(24)
        scopes = params.scopes or list(DEFAULT_SCOPES)
        scopes = [scope for scope in scopes if scope in VALID_SCOPES] or list(DEFAULT_SCOPES)
        self.store.put_state(
            state,
            {
                "redirect_uri": str(params.redirect_uri),
                "code_challenge": params.code_challenge,
                "redirect_uri_provided_explicitly": params.redirect_uri_provided_explicitly,
                "client_id": client.client_id,
                "resource": params.resource or self.resource,
                "scopes": scopes,
                "client_state": params.state,
            },
        )
        return f"{self.issuer}/consent?state={quote(state)}"

    def consent_page(self, state: str, error: str | None = None) -> HTMLResponse:
        data = self.store.peek_state(state)
        if not data:
            raise HTTPException(400, "Invalid or expired state")
        scopes = data.get("scopes") or DEFAULT_SCOPES
        error_html = f'<p class="error">{_escape(error)}</p>' if error else ""
        write_checked = "checked" if WRITE_SCOPE in scopes else ""
        html = f"""<!DOCTYPE html>
<html lang="en">
<head>
  <meta charset="utf-8">
  <meta name="viewport" content="width=device-width, initial-scale=1">
  <title>Connect LocalRank</title>
  <style>
    body {{ font-family: system-ui, sans-serif; max-width: 32rem; margin: 2rem auto; padding: 0 1rem; color: #111; }}
    label {{ display: block; margin: 0.75rem 0 0.25rem; font-weight: 600; }}
    input[type=text], input[type=password] {{ width: 100%; padding: 0.5rem; box-sizing: border-box; }}
    .error {{ color: #a40000; }}
    button {{ margin-top: 1rem; background: #111; color: #fff; border: 0; padding: 0.6rem 1rem; cursor: pointer; }}
    .hint {{ color: #444; font-size: 0.95rem; }}
    .scopes {{ margin-top: 1rem; }}
  </style>
</head>
<body>
  <h1>Connect LocalRank to this assistant</h1>
  <p>Paste an API key from <a href="{API_KEY_CREATE_URL}">{API_KEY_CREATE_URL}</a>.
  The key stays on this MCP server and is never placed in the connector URL.</p>
  {error_html}
  <form method="post" action="/consent">
    <input type="hidden" name="state" value="{_escape(state)}">
    <label for="api_key">LocalRank API key</label>
    <input id="api_key" name="api_key" type="password" autocomplete="off" required placeholder="lr_...">
    <div class="scopes">
      <label><input type="checkbox" name="scope" value="{READ_SCOPE}" checked disabled> Read account data</label>
      <label><input type="checkbox" name="scope" value="{WRITE_SCOPE}" {write_checked}> Write (start scans, citations, report links, audits)</label>
    </div>
    <p class="hint">Read is always included. Write lets the assistant spend credits on scans, citation buildouts, and GBP audits.</p>
    <button type="submit">Allow access</button>
  </form>
  <p class="hint"><a href="{PRIVACY_URL}">Privacy policy</a></p>
</body>
</html>"""
        return HTMLResponse(html)

    async def handle_consent(self, request: Request) -> Response:
        form = await request.form()
        state = form.get("state")
        api_key = form.get("api_key")
        if not isinstance(state, str) or not state:
            raise HTTPException(400, "Missing state")
        if not isinstance(api_key, str) or not api_key.strip():
            return self.consent_page(state, "API key is required")
        api_key = api_key.strip()
        if not self.validate_api_key(api_key):
            return self.consent_page(state, "That API key was rejected. Create one at app.localrank.so/mcp.")

        data = self.store.pop_state(state)
        if not data:
            raise HTTPException(400, "Invalid or expired state")

        requested = form.getlist("scope")
        scopes = [READ_SCOPE]
        if any(value == WRITE_SCOPE for value in requested if isinstance(value, str)):
            scopes.append(WRITE_SCOPE)

        code_value = f"lrm_ac_{secrets.token_urlsafe(32)}"
        auth_code = AuthorizationCode(
            code=code_value,
            client_id=str(data["client_id"]),
            redirect_uri=AnyUrl(data["redirect_uri"]),
            redirect_uri_provided_explicitly=bool(data["redirect_uri_provided_explicitly"]),
            expires_at=time.time() + AUTH_CODE_TTL,
            scopes=scopes,
            code_challenge=str(data["code_challenge"]),
            resource=data.get("resource") or self.resource,
            subject="localrank-user",
        )
        self.store.put_code(auth_code, api_key)
        return RedirectResponse(
            url=construct_redirect_uri(
                str(data["redirect_uri"]),
                code=code_value,
                state=data.get("client_state"),
            ),
            status_code=302,
        )

    async def load_authorization_code(
        self, client: OAuthClientInformationFull, authorization_code: str
    ) -> AuthorizationCode | None:
        loaded = self.store.get_code(authorization_code)
        if not loaded:
            return None
        code, _api_key = loaded
        if code.client_id != client.client_id:
            return None
        return code

    async def exchange_authorization_code(
        self, client: OAuthClientInformationFull, authorization_code: AuthorizationCode
    ) -> OAuthToken:
        loaded = self.store.get_code(authorization_code.code)
        if not loaded:
            raise TokenError("invalid_grant", "Unknown authorization code")
        _code, api_key = loaded
        if not client.client_id:
            raise TokenError("invalid_client", "Missing client_id")
        token = self._issue_tokens(client.client_id, authorization_code.scopes, authorization_code.resource, api_key)
        self.store.delete_code(authorization_code.code)
        return token

    async def load_refresh_token(self, client: OAuthClientInformationFull, refresh_token: str) -> RefreshToken | None:
        loaded = self.store.get_refresh_token(refresh_token)
        if not loaded:
            return None
        token, _api_key = loaded
        if token.client_id != client.client_id:
            return None
        return token

    async def exchange_refresh_token(
        self,
        client: OAuthClientInformationFull,
        refresh_token: RefreshToken,
        scopes: list[str],
    ) -> OAuthToken:
        loaded = self.store.get_refresh_token(refresh_token.token)
        if not loaded:
            raise TokenError("invalid_grant", "Unknown refresh token")
        stored, api_key = loaded
        allowed = scopes or stored.scopes
        if set(allowed) - set(stored.scopes):
            raise TokenError("invalid_scope", "Refresh cannot expand scopes")
        self.store.delete_refresh_token(refresh_token.token)
        if not client.client_id:
            raise TokenError("invalid_client", "Missing client_id")
        return self._issue_tokens(client.client_id, allowed, stored.resource, api_key)

    async def load_access_token(self, token: str) -> AccessToken | None:
        loaded = self.store.get_access_token(token)
        if not loaded:
            return None
        access, _api_key = loaded
        return access

    async def revoke_token(self, token: AccessToken | RefreshToken) -> None:
        if isinstance(token, RefreshToken):
            self.store.delete_refresh_token(token.token)
            return
        refresh = self.store.delete_access_token(token.token)
        if refresh:
            self.store.delete_refresh_token(refresh)

    def _issue_tokens(self, client_id: str, scopes: list[str], resource: str | None, api_key: str) -> OAuthToken:
        now = int(time.time())
        access_value = f"lrm_at_{secrets.token_urlsafe(32)}"
        refresh_value = f"lrm_rt_{secrets.token_urlsafe(32)}"
        access = AccessToken(
            token=access_value,
            client_id=client_id,
            scopes=scopes,
            expires_at=now + ACCESS_TOKEN_TTL,
            resource=resource or self.resource,
            subject="localrank-user",
            claims={"api_key": api_key, "iss": self.issuer},
        )
        refresh = RefreshToken(
            token=refresh_value,
            client_id=client_id,
            scopes=scopes,
            expires_at=now + REFRESH_TOKEN_TTL,
            resource=resource or self.resource,
            subject="localrank-user",
        )
        self.store.put_access_token(access, api_key, refresh_value)
        self.store.put_refresh_token(refresh, api_key)
        return OAuthToken(
            access_token=access_value,
            token_type="Bearer",
            expires_in=ACCESS_TOKEN_TTL,
            scope=" ".join(scopes),
            refresh_token=refresh_value,
        )


def _fetch_cimd(client_id: str) -> dict[str, Any] | None:
    response = httpx.get(client_id, timeout=10, follow_redirects=True, headers={"Accept": "application/json"})
    if response.status_code >= 400:
        return None
    data = response.json()
    if not isinstance(data, dict):
        return None
    return data


def _escape(value: str) -> str:
    return (
        value.replace("&", "&amp;")
        .replace("<", "&lt;")
        .replace(">", "&gt;")
        .replace('"', "&quot;")
    )


def make_api_key_validator(api_base: str, user_agent: str) -> ValidateApiKey:
    def validate(api_key: str) -> bool:
        try:
            response = httpx.get(
                f"{api_base.rstrip('/')}/api/scans/",
                headers={"Authorization": f"Api-Key {api_key}", "User-Agent": user_agent},
                params={"page_size": 1},
                timeout=20,
            )
        except httpx.HTTPError:
            return False
        return response.status_code < 400

    return validate
