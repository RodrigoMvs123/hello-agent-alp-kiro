"""Tests for MCP owner authentication: private token + OAuth (/mcp/full).

Run from the repository root:
    python -m unittest discover -s tests -v

OAuth JWTs are signed with a locally generated RSA keypair and the JWKS
fetch is stubbed, so no network or real authorization server is involved.
"""

import base64
import os
import sys
import time
import types
import unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parent.parent
SERVER_DIR = ROOT / "hello-agent-alp-kiro"
sys.path.insert(0, str(SERVER_DIR))
os.chdir(SERVER_DIR)
for _var in (
    "GEMINI_API_KEY",
    "MCP_EXPOSE_WRITE_TOOLS",
    "MCP_PRIVATE_TOKEN",
    "MCP_OAUTH_ISSUER",
    "MCP_OAUTH_AUDIENCE",
    "MCP_OAUTH_JWKS_URL",
    "MCP_OAUTH_ALLOWED_SUBJECTS",
    "MCP_OAUTH_ALLOWED_EMAILS",
    "MCP_PUBLIC_BASE_URL",
):
    os.environ.pop(_var, None)


def _stub(name, **attrs):
    if name in sys.modules:
        return
    try:
        __import__(name)
        return
    except ImportError:
        module = types.ModuleType(name)
        for key, value in attrs.items():
            setattr(module, key, value)
        sys.modules[name] = module


_stub("dotenv", load_dotenv=lambda *a, **k: None)
_stub("groq", Groq=object, AsyncGroq=object)
_stub("pdfplumber", open=lambda *a, **k: None)
_stub("supabase", create_client=lambda *a, **k: None)
_docx = types.ModuleType("docx")
_docx.Document = object
sys.modules.setdefault("docx", _docx)
_pil = types.ModuleType("PIL")
_pil_image = types.ModuleType("PIL.Image")
_pil.Image = _pil_image
sys.modules.setdefault("PIL", _pil)
sys.modules.setdefault("PIL.Image", _pil_image)
_google = types.ModuleType("google")
_genai = types.ModuleType("google.generativeai")
_genai.configure = lambda *a, **k: None
_genai.GenerativeModel = object
_genai.embed_content = lambda *a, **k: {"embedding": []}
_google.generativeai = _genai
sys.modules.setdefault("google", _google)
sys.modules.setdefault("google.generativeai", _genai)

import jwt as pyjwt  # noqa: E402
from cryptography.hazmat.primitives.asymmetric import rsa  # noqa: E402
from fastapi.testclient import TestClient  # noqa: E402

import server  # noqa: E402

client = TestClient(server.app, raise_server_exceptions=False)
ACCEPT = {"Accept": "application/json, text/event-stream"}
ISSUER = "https://issuer.example"
BASE_URL = "https://example.test"
RESOURCE = f"{BASE_URL}/mcp/full"
PRIVATE_TOKEN = "test-private-token-0123456789"


def _b64url_uint(value: int) -> str:
    raw = value.to_bytes((value.bit_length() + 7) // 8, "big")
    return base64.urlsafe_b64encode(raw).rstrip(b"=").decode()


def _make_key(kid: str):
    private_key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    numbers = private_key.public_key().public_numbers()
    jwk = {
        "kty": "RSA",
        "kid": kid,
        "use": "sig",
        "alg": "RS256",
        "n": _b64url_uint(numbers.n),
        "e": _b64url_uint(numbers.e),
    }
    return private_key, jwk


PRIVATE_KEY, JWK = _make_key("test-key-1")
OTHER_KEY, OTHER_JWK = _make_key("test-key-2")


def make_token(private_key=PRIVATE_KEY, kid="test-key-1", **overrides) -> str:
    now = int(time.time())
    claims = {
        "iss": ISSUER,
        "aud": RESOURCE,
        "sub": "user_123",
        "email": "owner@example.com",
        "iat": now,
        "exp": now + 3600,
    }
    claims.update(overrides)
    return pyjwt.encode(
        claims, private_key, algorithm="RS256", headers={"kid": kid}
    )


def rpc(path, method="tools/list", params=None, headers=None):
    body = {"jsonrpc": "2.0", "id": 1, "method": method, "params": params or {}}
    return client.post(path, json=body, headers={**ACCEPT, **(headers or {})})


def tool_names(resp) -> list:
    return [t["name"] for t in resp.json()["result"]["tools"]]


class McpAuthTests(unittest.TestCase):
    def setUp(self):
        self._env = dict(os.environ)
        for var in list(os.environ):
            if var.startswith("MCP_"):
                os.environ.pop(var, None)
        os.environ["MCP_PUBLIC_BASE_URL"] = BASE_URL
        server._mcp_jwks_cache.update({"url": None, "keys": {}, "fetched_at": 0.0})
        server._mcp_discovery_cache.update(
            {"issuer": None, "jwks_url": None, "fetched_at": 0.0}
        )
        self.jwks_document = {"keys": [JWK]}
        self.fetch_calls = []

        async def fake_fetch_json(url):
            self.fetch_calls.append(url)
            if "oauth-authorization-server" in url or "openid-configuration" in url:
                return {
                    "issuer": ISSUER,
                    "jwks_uri": f"{ISSUER}/oauth2/jwks",
                    "code_challenge_methods_supported": ["S256"],
                }
            return self.jwks_document

        patcher = mock.patch.object(server, "_fetch_json", fake_fetch_json)
        patcher.start()
        self.addCleanup(patcher.stop)

    def tearDown(self):
        os.environ.clear()
        os.environ.update(self._env)

    def configure_oauth(self, **extra):
        os.environ["MCP_OAUTH_ISSUER"] = ISSUER
        os.environ["MCP_OAUTH_JWKS_URL"] = f"{ISSUER}/oauth2/jwks"
        os.environ.update(extra)

    # -- endpoint split ----------------------------------------------------

    def test_public_endpoint_still_8_tools(self):
        resp = rpc("/mcp")
        self.assertEqual(resp.status_code, 200)
        self.assertEqual(len(tool_names(resp)), 8)

    def test_full_endpoint_401_without_any_auth_configured(self):
        resp = rpc("/mcp/full", method="initialize",
                   params={"protocolVersion": "2025-06-18"})
        self.assertEqual(resp.status_code, 401)
        self.assertIn('Bearer realm="mcp-full"', resp.headers["www-authenticate"])

    def test_full_endpoint_401_challenge_points_to_metadata(self):
        self.configure_oauth()
        resp = rpc("/mcp/full", method="initialize",
                   params={"protocolVersion": "2025-06-18"})
        self.assertEqual(resp.status_code, 401)
        challenge = resp.headers["www-authenticate"]
        self.assertIn(
            f'resource_metadata="{BASE_URL}'
            '/.well-known/oauth-protected-resource/mcp/full"',
            challenge,
        )
        self.assertIn('scope="openid profile email"', challenge)

    def test_full_get_and_delete_401_then_405_when_authorized(self):
        os.environ["MCP_PRIVATE_TOKEN"] = PRIVATE_TOKEN
        self.assertEqual(client.get("/mcp/full").status_code, 401)
        self.assertEqual(client.delete("/mcp/full").status_code, 401)
        headers = {"Authorization": f"Bearer {PRIVATE_TOKEN}"}
        self.assertEqual(client.get("/mcp/full", headers=headers).status_code, 405)
        self.assertEqual(
            client.delete("/mcp/full", headers=headers).status_code, 405
        )

    # -- Protected Resource Metadata ----------------------------------------

    def test_protected_resource_metadata_shape(self):
        self.configure_oauth()
        for path in (
            "/.well-known/oauth-protected-resource",
            "/.well-known/oauth-protected-resource/mcp/full",
        ):
            resp = client.get(path)
            self.assertEqual(resp.status_code, 200, path)
            doc = resp.json()
            self.assertEqual(doc["resource"], RESOURCE)
            self.assertEqual(doc["authorization_servers"], [ISSUER])
            self.assertEqual(doc["bearer_methods_supported"], ["header"])

    def test_protected_resource_metadata_404_when_oauth_unconfigured(self):
        resp = client.get("/.well-known/oauth-protected-resource/mcp/full")
        self.assertEqual(resp.status_code, 404)

    # -- private token --------------------------------------------------------

    def test_private_token_unlocks_all_13_on_full(self):
        os.environ["MCP_PRIVATE_TOKEN"] = PRIVATE_TOKEN
        for headers in (
            {"Authorization": f"Bearer {PRIVATE_TOKEN}"},
            {"X-API-Key": PRIVATE_TOKEN},
            {"X-Auth-Token": PRIVATE_TOKEN},
            {"X-MCP-Token": PRIVATE_TOKEN},
        ):
            resp = rpc("/mcp/full", headers=headers)
            self.assertEqual(resp.status_code, 200, headers)
            self.assertEqual(len(tool_names(resp)), 13, headers)

    def test_private_token_unlocks_all_13_on_public_too(self):
        os.environ["MCP_PRIVATE_TOKEN"] = PRIVATE_TOKEN
        resp = rpc("/mcp", headers={"X-API-Key": PRIVATE_TOKEN})
        self.assertEqual(len(tool_names(resp)), 13)

    def test_wrong_token_full_401_public_stays_8(self):
        os.environ["MCP_PRIVATE_TOKEN"] = PRIVATE_TOKEN
        self.configure_oauth()
        headers = {"Authorization": "Bearer wrong-token"}
        resp = rpc("/mcp/full", headers=headers)
        self.assertEqual(resp.status_code, 401)
        self.assertIn('error="invalid_token"', resp.headers["www-authenticate"])
        resp = rpc("/mcp", headers=headers)
        self.assertEqual(resp.status_code, 200)
        self.assertEqual(len(tool_names(resp)), 8)

    def test_token_ignored_when_not_configured(self):
        resp = rpc(
            "/mcp/full", headers={"Authorization": f"Bearer {PRIVATE_TOKEN}"}
        )
        self.assertEqual(resp.status_code, 401)

    def test_write_tool_call_with_token(self):
        os.environ["MCP_PRIVATE_TOKEN"] = PRIVATE_TOKEN
        resp = rpc(
            "/mcp/full",
            method="tools/call",
            params={
                "name": "remember",
                "arguments": {"key": "auth-test", "value": "v"},
            },
            headers={"X-API-Key": PRIVATE_TOKEN},
        )
        self.assertFalse(resp.json()["result"]["isError"])

    # -- OAuth JWT ------------------------------------------------------------

    def test_oauth_valid_token_unlocks_all_13(self):
        self.configure_oauth()
        resp = rpc(
            "/mcp/full", headers={"Authorization": f"Bearer {make_token()}"}
        )
        self.assertEqual(resp.status_code, 200)
        self.assertEqual(len(tool_names(resp)), 13)

    def test_oauth_discovery_finds_jwks(self):
        os.environ["MCP_OAUTH_ISSUER"] = ISSUER  # no JWKS URL: discover it
        resp = rpc(
            "/mcp/full", headers={"Authorization": f"Bearer {make_token()}"}
        )
        self.assertEqual(resp.status_code, 200)
        self.assertTrue(
            any("oauth-authorization-server" in url for url in self.fetch_calls)
        )

    def test_oauth_rejects_bad_signature_expired_wrong_aud_wrong_iss(self):
        self.configure_oauth()
        now = int(time.time())
        bad_tokens = [
            make_token(private_key=OTHER_KEY),  # signed by another key
            make_token(exp=now - 3600),  # expired
            make_token(aud="https://example.test/mcp"),  # wrong audience
            make_token(iss="https://evil.example"),  # wrong issuer
        ]
        for token in bad_tokens:
            resp = rpc("/mcp/full", headers={"Authorization": f"Bearer {token}"})
            self.assertEqual(resp.status_code, 401)

    def test_oauth_allowed_subjects(self):
        self.configure_oauth(MCP_OAUTH_ALLOWED_SUBJECTS="someone_else")
        resp = rpc(
            "/mcp/full", headers={"Authorization": f"Bearer {make_token()}"}
        )
        self.assertEqual(resp.status_code, 401)
        os.environ["MCP_OAUTH_ALLOWED_SUBJECTS"] = "user_123, other"
        resp = rpc(
            "/mcp/full", headers={"Authorization": f"Bearer {make_token()}"}
        )
        self.assertEqual(resp.status_code, 200)

    def test_oauth_allowed_emails_case_insensitive(self):
        self.configure_oauth(MCP_OAUTH_ALLOWED_EMAILS="Owner@Example.com")
        resp = rpc(
            "/mcp/full", headers={"Authorization": f"Bearer {make_token()}"}
        )
        self.assertEqual(resp.status_code, 200)
        os.environ["MCP_OAUTH_ALLOWED_EMAILS"] = "stranger@example.com"
        resp = rpc(
            "/mcp/full", headers={"Authorization": f"Bearer {make_token()}"}
        )
        self.assertEqual(resp.status_code, 401)

    def test_oauth_jwks_kid_miss_refetches_once(self):
        self.configure_oauth()
        # Prime the cache with only the old key, then rotate the JWKS.
        server._mcp_jwks_cache.update(
            {
                "url": f"{ISSUER}/oauth2/jwks",
                "keys": {"test-key-2": OTHER_JWK},
                "fetched_at": time.monotonic(),
            }
        )
        resp = rpc(
            "/mcp/full", headers={"Authorization": f"Bearer {make_token()}"}
        )
        self.assertEqual(resp.status_code, 200)
        self.assertEqual(len(self.fetch_calls), 1)

    def test_oauth_token_also_unlocks_public_endpoint(self):
        self.configure_oauth()
        resp = rpc("/mcp", headers={"Authorization": f"Bearer {make_token()}"})
        self.assertEqual(len(tool_names(resp)), 13)


if __name__ == "__main__":
    unittest.main()
