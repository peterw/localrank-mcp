import base64
import hashlib
import json
import os
import secrets
import sys
import tempfile
import unittest
from pathlib import Path

os.environ.setdefault("LOCALRANK_API_KEY", "lr_test")

REPO_ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO_ROOT))

from starlette.testclient import TestClient

from localrank_mcp import server
from localrank_mcp.http import create_http_app
from localrank_mcp.oauth import LocalRankOAuthProvider, OAuthStore, looks_like_cimd_client_id, public_urls


PUBLIC = "http://127.0.0.1"
ISSUER, RESOURCE = public_urls(PUBLIC)


def pkce_pair():
    verifier = secrets.token_urlsafe(64)
    challenge = base64.urlsafe_b64encode(hashlib.sha256(verifier.encode()).digest()).rstrip(b"=").decode()
    return verifier, challenge


def make_app(db_path, *, validate=None, json_response=True, stateless=True):
    return create_http_app(
        server,
        public_base=PUBLIC,
        api_base="https://api.localrank.so",
        oauth_db_path=db_path,
        user_agent="localrank-mcp-test",
        json_response=json_response,
        stateless=stateless,
        validate_api_key=validate or (lambda key: key == "lr_test_valid"),
    )


def rpc_payloads(response):
    content_type = response.headers.get("content-type", "")
    if "application/json" in content_type:
        data = response.json()
        return data if isinstance(data, list) else [data]
    messages = []
    for line in response.text.splitlines():
        if line.startswith("data: "):
            chunk = line[6:].strip()
            if chunk and chunk != "[DONE]":
                messages.append(json.loads(chunk))
    return messages


class PublicUrlTests(unittest.TestCase):
    def test_strips_mcp_suffix_for_issuer(self):
        issuer, resource = public_urls("https://mcp.localrank.so/mcp")
        self.assertEqual(issuer, "https://mcp.localrank.so")
        self.assertEqual(resource, "https://mcp.localrank.so/mcp")

    def test_cimd_client_id_shape(self):
        self.assertTrue(looks_like_cimd_client_id("https://chatgpt.com/apps/oauth/client.json"))
        self.assertFalse(looks_like_cimd_client_id("https://chatgpt.com/"))
        self.assertFalse(looks_like_cimd_client_id("not-a-url"))


class OAuthHttpTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.NamedTemporaryFile(suffix=".sqlite", delete=False)
        self.tmp.close()
        self.app = make_app(self.tmp.name)
        self._client_cm = TestClient(self.app, base_url=PUBLIC)
        self.client = self._client_cm.__enter__()

    def tearDown(self):
        self._client_cm.__exit__(None, None, None)
        os.unlink(self.tmp.name)

    def test_authorization_server_metadata(self):
        response = self.client.get("/.well-known/oauth-authorization-server")
        self.assertEqual(response.status_code, 200)
        data = response.json()
        self.assertEqual(data["issuer"].rstrip("/"), ISSUER.rstrip("/"))
        self.assertEqual(data["authorization_endpoint"].rstrip("/"), f"{ISSUER}/authorize")
        self.assertEqual(data["token_endpoint"].rstrip("/"), f"{ISSUER}/token")
        self.assertEqual(data["registration_endpoint"].rstrip("/"), f"{ISSUER}/register")
        self.assertEqual(data["code_challenge_methods_supported"], ["S256"])
        self.assertTrue(data["client_id_metadata_document_supported"])
        self.assertIn("none", data["token_endpoint_auth_methods_supported"])
        self.assertEqual(data["scopes_supported"], ["read", "write"])

    def test_protected_resource_metadata(self):
        root = self.client.get("/.well-known/oauth-protected-resource")
        self.assertEqual(root.status_code, 200)
        self.assertEqual(root.json()["resource"].rstrip("/"), RESOURCE.rstrip("/"))
        self.assertEqual([item.rstrip("/") for item in root.json()["authorization_servers"]], [ISSUER.rstrip("/")])
        nested = self.client.get("/.well-known/oauth-protected-resource/mcp")
        self.assertEqual(nested.status_code, 200)
        self.assertEqual(nested.json()["resource"].rstrip("/"), RESOURCE.rstrip("/"))

    def test_mcp_without_auth_returns_401_with_resource_metadata(self):
        response = self.client.post(
            "/mcp",
            json={"jsonrpc": "2.0", "id": 1, "method": "ping"},
            headers={"Accept": "application/json, text/event-stream"},
        )
        self.assertEqual(response.status_code, 401)
        www = response.headers.get("www-authenticate", "")
        self.assertIn("invalid_token", www)
        self.assertIn("oauth-protected-resource", www)

    def test_health_and_legacy_sse_still_exist(self):
        self.assertEqual(self.client.get("/health").json()["status"], "ok")
        self.assertIn("sse", self.client.get("/health").json()["transport"])

    def test_dynamic_client_registration_pkce_and_tools_list(self):
        verifier, challenge = pkce_pair()
        registered = self.client.post(
            "/register",
            json={
                "client_name": "test-client",
                "redirect_uris": ["http://127.0.0.1/callback"],
                "grant_types": ["authorization_code", "refresh_token"],
                "response_types": ["code"],
                "token_endpoint_auth_method": "client_secret_post",
                "scope": "read write",
            },
        )
        self.assertEqual(registered.status_code, 201)
        client_id = registered.json()["client_id"]
        client_secret = registered.json()["client_secret"]

        authorize = self.client.get(
            "/authorize",
            params={
                "client_id": client_id,
                "redirect_uri": "http://127.0.0.1/callback",
                "response_type": "code",
                "code_challenge": challenge,
                "code_challenge_method": "S256",
                "state": "client-state",
                "scope": "read write",
                "resource": RESOURCE,
            },
            follow_redirects=False,
        )
        self.assertEqual(authorize.status_code, 302)
        self.assertIn("/consent?state=", authorize.headers["location"])

        consent_page = self.client.get(authorize.headers["location"])
        self.assertEqual(consent_page.status_code, 200)
        self.assertIn("LocalRank API key", consent_page.text)
        self.assertIn("https://localrank.so/privacy", consent_page.text)

        state = authorize.headers["location"].split("state=", 1)[1]
        denied = self.client.post(
            "/consent",
            data={"state": state, "api_key": "lr_wrong", "scope": "write"},
            follow_redirects=False,
        )
        self.assertEqual(denied.status_code, 200)
        self.assertIn("rejected", denied.text)

        authorize = self.client.get(
            "/authorize",
            params={
                "client_id": client_id,
                "redirect_uri": "http://127.0.0.1/callback",
                "response_type": "code",
                "code_challenge": challenge,
                "code_challenge_method": "S256",
                "state": "client-state",
                "scope": "read write",
                "resource": RESOURCE,
            },
            follow_redirects=False,
        )
        state = authorize.headers["location"].split("state=", 1)[1]
        allowed = self.client.post(
            "/consent",
            data={"state": state, "api_key": "lr_test_valid", "scope": "write"},
            follow_redirects=False,
        )
        self.assertEqual(allowed.status_code, 302)
        location = allowed.headers["location"]
        self.assertIn("code=", location)
        self.assertIn("state=client-state", location)
        code = dict(part.split("=", 1) for part in location.split("?", 1)[1].split("&"))["code"]

        token = self.client.post(
            "/token",
            data={
                "grant_type": "authorization_code",
                "code": code,
                "redirect_uri": "http://127.0.0.1/callback",
                "client_id": client_id,
                "client_secret": client_secret,
                "code_verifier": verifier,
                "resource": RESOURCE,
            },
        )
        self.assertEqual(token.status_code, 200, token.text)
        body = token.json()
        self.assertEqual(body["token_type"], "Bearer")
        self.assertIn("read", body["scope"].split())
        self.assertIn("write", body["scope"].split())
        access = body["access_token"]
        self.assertTrue(access.startswith("lrm_at_"))

        listed = self.client.post(
            "/mcp",
            json={"jsonrpc": "2.0", "id": 1, "method": "tools/list", "params": {}},
            headers={
                "Authorization": f"Bearer {access}",
                "Accept": "application/json, text/event-stream",
                "Content-Type": "application/json",
            },
        )
        self.assertEqual(listed.status_code, 200, listed.text)
        payloads = rpc_payloads(listed)
        result = next(item["result"] for item in payloads if "result" in item)
        tools = result["tools"]
        self.assertGreaterEqual(len(tools), 32)
        sample = {tool["name"]: tool for tool in tools}
        self.assertTrue(sample["list_scans"]["title"])
        annotations = sample["list_scans"]["annotations"]
        self.assertTrue(annotations["readOnlyHint"])
        self.assertFalse(annotations["destructiveHint"])
        self.assertFalse(sample["run_audit"]["annotations"]["readOnlyHint"])
        self.assertTrue(sample["run_audit"]["annotations"]["openWorldHint"])
        self.assertIn("500 credits", sample["run_audit"]["description"])

    def test_api_key_header_fallback_does_not_need_query_param(self):
        listed = self.client.post(
            "/mcp",
            json={"jsonrpc": "2.0", "id": 1, "method": "tools/list", "params": {}},
            headers={
                "Authorization": "Api-Key lr_header_key",
                "Accept": "application/json, text/event-stream",
                "Content-Type": "application/json",
            },
        )
        self.assertEqual(listed.status_code, 200, listed.text)
        payloads = rpc_payloads(listed)
        result = next(item["result"] for item in payloads if "result" in item)
        names = {tool["name"] for tool in result["tools"]}
        self.assertIn("list_scans", names)


class CimdProviderTests(unittest.TestCase):
    def test_get_client_fetches_cimd_document(self):
        tmp = tempfile.NamedTemporaryFile(suffix=".sqlite", delete=False)
        tmp.close()
        store = OAuthStore(tmp.name)
        document = {
            "client_name": "ChatGPT",
            "redirect_uris": ["https://chatgpt.com/connector/oauth/callback"],
            "token_endpoint_auth_method": "none",
            "grant_types": ["authorization_code"],
            "response_types": ["code"],
        }

        def fetch(url):
            self.assertEqual(url, "https://chatgpt.com/apps/localrank.json")
            return document

        provider = LocalRankOAuthProvider(
            issuer=ISSUER,
            resource=RESOURCE,
            store=store,
            validate_api_key=lambda _key: True,
            cimd_http=fetch,
        )
        client = __import__("asyncio").run(provider.get_client("https://chatgpt.com/apps/localrank.json"))
        self.assertIsNotNone(client)
        self.assertEqual(client.token_endpoint_auth_method, "none")
        self.assertEqual(client.client_id, "https://chatgpt.com/apps/localrank.json")
        os.unlink(tmp.name)


if __name__ == "__main__":
    unittest.main()
