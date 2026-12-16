"""Tests for the /mcp Streamable HTTP transport (issue #1).

Run from the repository root:
    python -m unittest discover -s tests -v

Heavy optional dependencies of server.py (Gemini, Groq, Supabase, ...) are
stubbed when not installed; the transport itself only needs FastAPI.
"""

import os
import sys
import types
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
SERVER_DIR = ROOT / "hello-agent-alp-kiro"
sys.path.insert(0, str(SERVER_DIR))
os.chdir(SERVER_DIR)
os.environ.pop("GEMINI_API_KEY", None)
os.environ.pop("MCP_EXPOSE_WRITE_TOOLS", None)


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

import server  # noqa: E402
from fastapi.testclient import TestClient  # noqa: E402

client = TestClient(server.app, raise_server_exceptions=False)
ACCEPT = {"Accept": "application/json, text/event-stream"}


def rpc(method, params=None, msg_id=1, headers=None):
    body = {"jsonrpc": "2.0", "method": method, "params": params or {}}
    if msg_id is not None:
        body["id"] = msg_id
    return client.post("/mcp", json=body, headers={**ACCEPT, **(headers or {})})


class StreamableHttpTests(unittest.TestCase):
    def setUp(self):
        os.environ.pop("MCP_EXPOSE_WRITE_TOOLS", None)

    def test_initialize_negotiates_protocol_version(self):
        resp = rpc("initialize", {"protocolVersion": "2025-06-18"})
        self.assertEqual(resp.status_code, 200)
        result = resp.json()["result"]
        self.assertEqual(result["protocolVersion"], "2025-06-18")
        self.assertEqual(result["serverInfo"]["name"], "hello-agent")

    def test_initialize_unknown_version_gets_latest_supported(self):
        resp = rpc("initialize", {"protocolVersion": "1999-01-01"})
        self.assertEqual(resp.json()["result"]["protocolVersion"], "2025-11-25")

    def test_notification_gets_202_no_body(self):
        resp = rpc("notifications/initialized", msg_id=None)
        self.assertEqual(resp.status_code, 202)
        self.assertEqual(resp.content, b"")

    def test_tools_list_read_only_by_default_with_annotations(self):
        resp = rpc("tools/list")
        tools = resp.json()["result"]["tools"]
        names = [t["name"] for t in tools]
        self.assertEqual(
            names,
            [
                "greet",
                "echo",
                "get_agent_card",
                "chat",
                "search_knowledge",
                "web_search",
                "search_knowledge_db",
                "summarize_topic_updates",
            ],
        )
        for tool in tools:
            self.assertTrue(tool["title"])
            self.assertTrue(tool["annotations"]["readOnlyHint"])
            self.assertFalse(tool["annotations"]["destructiveHint"])

    def test_write_tools_exposed_only_with_flag(self):
        os.environ["MCP_EXPOSE_WRITE_TOOLS"] = "true"
        try:
            tools = rpc("tools/list").json()["result"]["tools"]
        finally:
            os.environ.pop("MCP_EXPOSE_WRITE_TOOLS", None)
        self.assertEqual(len(tools), 13)
        by_name = {t["name"]: t for t in tools}
        self.assertFalse(by_name["forget"]["annotations"]["readOnlyHint"])
        self.assertTrue(by_name["forget"]["annotations"]["destructiveHint"])

    def test_tools_call_echo(self):
        resp = rpc("tools/call", {"name": "echo", "arguments": {"text": "hi"}})
        result = resp.json()["result"]
        self.assertFalse(result["isError"])
        self.assertEqual(result["structuredContent"], {"echo": "hi"})

    def test_write_tool_call_blocked_by_default(self):
        resp = rpc(
            "tools/call",
            {"name": "remember", "arguments": {"key": "k", "value": "v"}},
        )
        self.assertIn("error", resp.json())

    def test_sse_only_accept_gets_event_stream(self):
        resp = client.post(
            "/mcp",
            json={"jsonrpc": "2.0", "id": 1, "method": "ping"},
            headers={"Accept": "text/event-stream"},
        )
        self.assertEqual(resp.status_code, 200)
        self.assertIn("event: message", resp.text)

    def test_unacceptable_accept_gets_406(self):
        resp = client.post(
            "/mcp",
            json={"jsonrpc": "2.0", "id": 1, "method": "ping"},
            headers={"Accept": "text/html"},
        )
        self.assertEqual(resp.status_code, 406)

    def test_bad_protocol_version_header_gets_400(self):
        resp = rpc("tools/list", headers={"MCP-Protocol-Version": "1999-01-01"})
        self.assertEqual(resp.status_code, 400)

    def test_delete_gets_405_stateless(self):
        resp = client.delete("/mcp")
        self.assertEqual(resp.status_code, 405)

    def test_get_with_protocol_version_gets_405(self):
        resp = client.get(
            "/mcp",
            headers={
                "Accept": "text/event-stream",
                "MCP-Protocol-Version": "2025-06-18",
            },
        )
        self.assertEqual(resp.status_code, 405)

    def test_cors_preflight(self):
        resp = client.options(
            "/mcp",
            headers={
                "Origin": "https://example.com",
                "Access-Control-Request-Method": "POST",
                "Access-Control-Request-Headers": "content-type,mcp-protocol-version",
            },
        )
        self.assertEqual(resp.status_code, 200)
        self.assertEqual(resp.headers["access-control-allow-origin"], "*")

    def test_rest_tools_unchanged_all_13(self):
        resp = client.get("/tools")
        self.assertEqual(len(resp.json()["tools"]), 13)
        resp = client.post("/tools/echo", json={"input": {"text": "rest"}})
        self.assertEqual(resp.json()["result"], {"echo": "rest"})

    def test_health_and_agent(self):
        self.assertEqual(client.get("/health").json()["status"], "ok")
        self.assertEqual(client.get("/agent").json()["id"], "hello-agent")


if __name__ == "__main__":
    unittest.main()
