import json
import unittest
from unittest.mock import AsyncMock, patch

import httpx
from fastapi.testclient import TestClient

from app.config import settings
from app.main import app


class _AsyncBytesStream(httpx.AsyncByteStream):
    def __init__(self, data: bytes):
        self._data = data

    async def __aiter__(self):
        if self._data:
            yield self._data

    async def aclose(self):
        return None


def _make_mcp_response(
    status_code: int,
    payload: object = None,
    request: httpx.Request | None = None,
    content_type: str | None = "application/json",
    raw_bytes: bytes | None = None,
    extra_headers: dict | None = None,
) -> httpx.Response:
    headers = {}
    if content_type is not None:
        headers["content-type"] = content_type
    if extra_headers:
        headers.update(extra_headers)
    if status_code in (202, 204):
        data = b""
    elif raw_bytes is not None:
        data = raw_bytes
    elif payload is not None:
        data = json.dumps(payload).encode("utf-8")
    else:
        data = b""
    return httpx.Response(
        status_code=status_code,
        headers=headers,
        stream=_AsyncBytesStream(data),
        request=request,
    )


class TestProxyMcpEndpoint(unittest.TestCase):
    def setUp(self):
        self.wrapper_api_key = settings.API_KEY
        self.iped_secret = "secret-iped-mcp-token-777"
        self.session_token = "session-token-mcp"
        self.session_data = {
            "vmid": 110,
            "node": "pve-node-1",
            "lxc_ip": "10.10.0.70",
            "iped_api_key": self.iped_secret,
        }
        self.mcp_url = f"/proxy/{self.session_token}/mcp"
        self.expected_upstream_url = httpx.URL(f"http://10.10.0.70:{settings.IPED_API_PORT}/mcp")
        self.client = TestClient(app)

    def _run_mcp_call(
        self,
        method: str = "POST",
        *,
        body: bytes | None = None,
        json_body: object = None,
        upstream_status: int = 200,
        upstream_payload: object = None,
        upstream_raw_bytes: bytes | None = None,
        upstream_content_type: str | None = "application/json",
        upstream_headers: dict | None = None,
        request_headers: dict | None = None,
    ):
        captured_requests: list[httpx.Request] = []

        async def fake_send(request: httpx.Request, stream: bool = False):
            captured_requests.append(request)
            return _make_mcp_response(
                status_code=upstream_status,
                payload=upstream_payload,
                request=request,
                content_type=upstream_content_type,
                raw_bytes=upstream_raw_bytes,
                extra_headers=upstream_headers,
            )

        headers = {"X-API-Key": self.wrapper_api_key}
        if request_headers is not None:
            headers = request_headers

        with (
            patch("app.routers.proxy.get_session", return_value=self.session_data),
            patch("app.routers.proxy.refresh_session") as mock_refresh,
            patch("app.routers.proxy.http_client.send", new=AsyncMock(side_effect=fake_send)),
        ):
            if body is not None:
                response = self.client.request(method, self.mcp_url, headers=headers, content=body)
            else:
                response = self.client.request(method, self.mcp_url, headers=headers, json=json_body)

        self.assertEqual(len(captured_requests), 1)
        mock_refresh.assert_called_once_with(self.session_token)
        return response, captured_requests[0]

    # --- 1. Full Handshake ---

    def test_mcp_handshake_initialize_initialized_ping(self):
        # 1a. initialize -> 200 OK with MCP-Protocol-Version and serverInfo.name == "iped-mcp-server"
        init_req = {
            "jsonrpc": "2.0",
            "id": 1,
            "method": "initialize",
            "params": {
                "protocolVersion": "2025-06-18",
                "capabilities": {},
                "clientInfo": {"name": "mcp-inspector", "version": "1.0.0"},
            },
        }
        init_resp = {
            "jsonrpc": "2.0",
            "id": 1,
            "result": {
                "protocolVersion": "2025-06-18",
                "capabilities": {"tools": {}, "resources": {}, "prompts": {}},
                "serverInfo": {"name": "iped-mcp-server", "version": "4.4.0"},
            },
        }
        resp, upstream_req = self._run_mcp_call(
            "POST",
            json_body=init_req,
            upstream_payload=init_resp,
            upstream_headers={"MCP-Protocol-Version": "2025-06-18"},
            request_headers={
                "X-API-Key": self.wrapper_api_key,
                "Accept": "application/json, text/event-stream",
                "MCP-Protocol-Version": "2025-06-18",
                "Mcp-Session-Id": "client-session-42",
            },
        )
        self.assertEqual(resp.status_code, 200)
        self.assertEqual(resp.headers.get("mcp-protocol-version"), "2025-06-18")
        self.assertEqual(resp.headers.get("cache-control"), "no-store")
        self.assertEqual(resp.json()["result"]["serverInfo"]["name"], "iped-mcp-server")
        self.assertEqual(upstream_req.url, self.expected_upstream_url)
        self.assertEqual(upstream_req.headers.get("accept"), "application/json, text/event-stream")
        self.assertEqual(upstream_req.headers.get("mcp-protocol-version"), "2025-06-18")
        self.assertEqual(upstream_req.headers.get("mcp-session-id"), "client-session-42")
        self.assertEqual(upstream_req.headers.get("authorization"), f"Bearer {self.iped_secret}")

        # 1b. notifications/initialized -> 202 Accepted with empty body (no JSON parsing)
        notif_req = {"jsonrpc": "2.0", "method": "notifications/initialized"}
        resp_202, _ = self._run_mcp_call(
            "POST",
            json_body=notif_req,
            upstream_status=202,
            upstream_content_type=None,
            upstream_headers={"MCP-Protocol-Version": "2025-06-18"},
        )
        self.assertEqual(resp_202.status_code, 202)
        self.assertEqual(resp_202.content, b"")
        self.assertEqual(resp_202.headers.get("mcp-protocol-version"), "2025-06-18")
        self.assertEqual(resp_202.headers.get("cache-control"), "no-store")

        # 1c. ping -> 200 OK
        ping_req = {"jsonrpc": "2.0", "id": 2, "method": "ping"}
        ping_resp = {"jsonrpc": "2.0", "id": 2, "result": {}}
        resp_ping, _ = self._run_mcp_call("POST", json_body=ping_req, upstream_payload=ping_resp)
        self.assertEqual(resp_ping.status_code, 200)
        self.assertEqual(resp_ping.json(), ping_resp)

    # --- 2. Unsupported HTTP Methods ---

    def test_mcp_get_and_delete_preserve_405_and_allow_header(self):
        for verb in ("GET", "DELETE"):
            resp, upstream_req = self._run_mcp_call(
                verb,
                upstream_status=405,
                upstream_payload={"error": "Method Not Allowed"},
                upstream_headers={"Allow": "POST"},
            )
            self.assertEqual(resp.status_code, 405, f"Failed for {verb} /mcp")
            self.assertEqual(resp.headers.get("allow"), "POST")
            self.assertEqual(upstream_req.method, verb)
            self.assertEqual(upstream_req.url, self.expected_upstream_url)
            self.assertEqual(upstream_req.headers.get("authorization"), f"Bearer {self.iped_secret}")

    # --- 3. Faithful Pass-Through (Tools, Resources, Prompts, Batches, Large Payloads) ---

    def test_mcp_tools_resources_prompts_and_is_error_passthrough(self):
        cases = [
            (
                {"jsonrpc": "2.0", "id": 10, "method": "tools/list"},
                {
                    "jsonrpc": "2.0",
                    "id": 10,
                    "result": {
                        "tools": [
                            {"name": "iped_get_case_stats", "description": "Stats"},
                            {"name": "iped_search", "description": "Search"},
                        ]
                    },
                },
            ),
            (
                {
                    "jsonrpc": "2.0",
                    "id": 11,
                    "method": "tools/call",
                    "params": {"name": "iped_search", "arguments": {"query": "invoice"}},
                },
                {
                    "jsonrpc": "2.0",
                    "id": 11,
                    "result": {
                        "content": [{"type": "text", "text": '{"total":1,"hits":[]}'}],
                        "isError": False,
                    },
                },
            ),
            (
                {
                    "jsonrpc": "2.0",
                    "id": 12,
                    "method": "tools/call",
                    "params": {"name": "iped_create_bookmark", "arguments": {"name": "test"}},
                },
                {
                    "jsonrpc": "2.0",
                    "id": 12,
                    "result": {
                        "content": [{"type": "text", "text": "Server is running in read-only mode"}],
                        "isError": True,
                    },
                },
            ),
            (
                {"jsonrpc": "2.0", "id": 13, "method": "resources/list"},
                {
                    "jsonrpc": "2.0",
                    "id": 13,
                    "result": {"resources": [{"uri": "iped://case/stats", "mimeType": "application/json"}]},
                },
            ),
            (
                {
                    "jsonrpc": "2.0",
                    "id": 14,
                    "method": "resources/read",
                    "params": {"uri": "iped://sources/src-001/docs/1001/text"},
                },
                {
                    "jsonrpc": "2.0",
                    "id": 14,
                    "result": {
                        "contents": [
                            {
                                "uri": "iped://sources/src-001/docs/1001/text",
                                "mimeType": "text/plain",
                                "text": "Extracted text content",
                            }
                        ]
                    },
                },
            ),
            (
                {
                    "jsonrpc": "2.0",
                    "id": 15,
                    "method": "prompts/get",
                    "params": {"name": "iped_forensic_query_guide", "arguments": {"investigationGoal": "fraud"}},
                },
                {
                    "jsonrpc": "2.0",
                    "id": 15,
                    "result": {"messages": [{"role": "user", "content": {"type": "text", "text": "Guide"}}]},
                },
            ),
        ]

        for req_payload, resp_payload in cases:
            resp, upstream_req = self._run_mcp_call(
                "POST",
                json_body=req_payload,
                upstream_status=200,
                upstream_payload=resp_payload,
            )
            self.assertEqual(resp.status_code, 200)
            self.assertEqual(resp.json(), resp_payload)
            self.assertEqual(json.loads(upstream_req.content.decode("utf-8")), req_payload)

    def test_mcp_batch_mixed_and_notifications_only(self):
        # Mixed batch -> 200 OK with array
        mixed_batch = [
            {"jsonrpc": "2.0", "id": 1, "method": "ping"},
            {"jsonrpc": "2.0", "method": "notifications/initialized"},
            {"jsonrpc": "2.0", "id": 2, "method": "tools/list"},
        ]
        mixed_resp = [
            {"jsonrpc": "2.0", "id": 1, "result": {}},
            {"jsonrpc": "2.0", "id": 2, "result": {"tools": []}},
        ]
        resp, upstream_req = self._run_mcp_call(
            "POST",
            json_body=mixed_batch,
            upstream_status=200,
            upstream_payload=mixed_resp,
        )
        self.assertEqual(resp.status_code, 200)
        self.assertEqual(resp.json(), mixed_resp)
        self.assertEqual(json.loads(upstream_req.content.decode("utf-8")), mixed_batch)

        # Notification-only batch -> 202 Accepted with empty body
        notif_batch = [
            {"jsonrpc": "2.0", "method": "notifications/initialized"},
            {"jsonrpc": "2.0", "method": "notifications/cancelled", "params": {"requestId": 99}},
        ]
        resp_202, _ = self._run_mcp_call(
            "POST",
            json_body=notif_batch,
            upstream_status=202,
            upstream_content_type=None,
        )
        self.assertEqual(resp_202.status_code, 202)
        self.assertEqual(resp_202.content, b"")

    def test_mcp_large_payload_64kb_text_and_100_docs(self):
        large_text = "A" * 65536
        large_resp = {
            "jsonrpc": "2.0",
            "id": 20,
            "result": {
                "content": [{"type": "text", "text": large_text}],
                "isError": False,
            },
        }
        resp, _ = self._run_mcp_call(
            "POST",
            json_body={
                "jsonrpc": "2.0",
                "id": 20,
                "method": "tools/call",
                "params": {"name": "iped_read_document_text", "arguments": {"source": "src-001", "id": 1001}},
            },
            upstream_payload=large_resp,
        )
        self.assertEqual(resp.status_code, 200)
        self.assertEqual(len(resp.json()["result"]["content"][0]["text"]), 65536)

        docs_100 = [{"source": "src-001", "id": i, "fields": {"name": f"doc_{i}.pdf"}} for i in range(100)]
        batch_docs_resp = {
            "jsonrpc": "2.0",
            "id": 21,
            "result": {
                "content": [{"type": "text", "text": json.dumps({"docs": docs_100, "missing": []})}],
                "isError": False,
            },
        }
        resp_docs, _ = self._run_mcp_call(
            "POST",
            json_body={
                "jsonrpc": "2.0",
                "id": 21,
                "method": "tools/call",
                "params": {"name": "iped_get_documents", "arguments": {"docs": [{"source": "src-001", "id": i} for i in range(100)]}},
            },
            upstream_payload=batch_docs_resp,
        )
        self.assertEqual(resp_docs.status_code, 200)
        parsed_docs = json.loads(resp_docs.json()["result"]["content"][0]["text"])
        self.assertEqual(len(parsed_docs["docs"]), 100)

    # --- 4. JSON-RPC Protocol Errors Preserved ---

    def test_mcp_malformed_json_and_unknown_method_return_200_with_error(self):
        # Malformed JSON must NOT be rejected by FastAPI with 422; must pass verbatim to IPED -> 200 (-32700)
        malformed_bytes = b'{"jsonrpc": "2.0", "id": 1, "method": '
        parse_err_resp = {
            "jsonrpc": "2.0",
            "id": None,
            "error": {"code": -32700, "message": "Parse error"},
        }
        resp_parse, upstream_req = self._run_mcp_call(
            "POST",
            body=malformed_bytes,
            upstream_status=200,
            upstream_payload=parse_err_resp,
            request_headers={
                "X-API-Key": self.wrapper_api_key,
                "Content-Type": "application/json",
            },
        )
        self.assertEqual(resp_parse.status_code, 200)
        self.assertEqual(resp_parse.json(), parse_err_resp)
        self.assertEqual(upstream_req.content, malformed_bytes)

        # Unknown method -> 200 OK with -32601 intact
        unknown_req = {"jsonrpc": "2.0", "id": 99, "method": "iped/unknownMethod"}
        unknown_resp = {
            "jsonrpc": "2.0",
            "id": 99,
            "error": {"code": -32601, "message": "Method not found"},
        }
        resp_unknown, _ = self._run_mcp_call(
            "POST",
            json_body=unknown_req,
            upstream_status=200,
            upstream_payload=unknown_resp,
        )
        self.assertEqual(resp_unknown.status_code, 200)
        self.assertEqual(resp_unknown.json(), unknown_resp)

    # --- 5. Security, Auth & CORS ---

    def test_mcp_auth_rejection_bearer_fallback_and_header_isolation(self):
        # Missing auth -> 401
        resp_no_auth = self.client.post(self.mcp_url, json={"jsonrpc": "2.0", "id": 1, "method": "ping"})
        self.assertEqual(resp_no_auth.status_code, 401)

        # Invalid X-API-Key -> 401 (even if valid Bearer is sent)
        resp_bad_key = self.client.post(
            self.mcp_url,
            headers={
                "X-API-Key": "wrong-key",
                "Authorization": f"Bearer {self.wrapper_api_key}",
            },
            json={"jsonrpc": "2.0", "id": 1, "method": "ping"},
        )
        self.assertEqual(resp_bad_key.status_code, 401)

        # Valid Authorization: Bearer <API_KEY> fallback on /mcp succeeds and does NOT leak to IPED
        resp_bearer, upstream_req = self._run_mcp_call(
            "POST",
            json_body={"jsonrpc": "2.0", "id": 1, "method": "ping"},
            upstream_payload={"jsonrpc": "2.0", "id": 1, "result": {}},
            request_headers={"Authorization": f"Bearer {self.wrapper_api_key}"},
        )
        self.assertEqual(resp_bearer.status_code, 200)
        self.assertEqual(upstream_req.headers.get("authorization"), f"Bearer {self.iped_secret}")
        self.assertIsNone(upstream_req.headers.get("x-api-key"))
        self.assertNotIn(self.wrapper_api_key, str(upstream_req.headers))

        # Bearer fallback must NOT bypass X-API-Key on non-MCP routes
        resp_rest_bearer = self.client.get(
            f"/proxy/{self.session_token}/sources",
            headers={"Authorization": f"Bearer {self.wrapper_api_key}"},
        )
        self.assertEqual(resp_rest_bearer.status_code, 401)

        # Invalid/expired session token -> 401
        with patch("app.routers.proxy.get_session", return_value=None):
            resp_bad_session = self.client.post(
                self.mcp_url,
                headers={"X-API-Key": self.wrapper_api_key},
                json={"jsonrpc": "2.0", "id": 1, "method": "ping"},
            )
        self.assertEqual(resp_bad_session.status_code, 401)

    def test_mcp_preserves_upstream_401_and_403(self):
        err_401 = {"error": "Unauthorized", "message": "Invalid Bearer token", "status": 401}
        resp_401, _ = self._run_mcp_call(
            "POST",
            json_body={"jsonrpc": "2.0", "id": 1, "method": "ping"},
            upstream_status=401,
            upstream_payload=err_401,
        )
        self.assertEqual(resp_401.status_code, 401)
        self.assertEqual(resp_401.headers.get("www-authenticate"), "Bearer")
        self.assertEqual(resp_401.json(), err_401)

        err_403 = {"error": "Forbidden", "message": "Access denied", "status": 403}
        resp_403, _ = self._run_mcp_call(
            "POST",
            json_body={"jsonrpc": "2.0", "id": 1, "method": "ping"},
            upstream_status=403,
            upstream_payload=err_403,
        )
        self.assertEqual(resp_403.status_code, 403)
        self.assertEqual(resp_403.json(), err_403)

    def test_mcp_cors_preflight_and_expose_headers(self):
        preflight = self.client.options(
            self.mcp_url,
            headers={
                "Origin": "http://localhost:3000",
                "Access-Control-Request-Method": "POST",
                "Access-Control-Request-Headers": "Content-Type, Accept, Authorization, MCP-Protocol-Version, Mcp-Session-Id",
            },
        )
        self.assertEqual(preflight.status_code, 200)
        allow_headers = preflight.headers.get("access-control-allow-headers", "").lower()
        self.assertIn("mcp-protocol-version", allow_headers)
        self.assertIn("mcp-session-id", allow_headers)
        self.assertIn("authorization", allow_headers)

        resp, _ = self._run_mcp_call(
            "POST",
            json_body={"jsonrpc": "2.0", "id": 1, "method": "ping"},
            upstream_payload={"jsonrpc": "2.0", "id": 1, "result": {}},
            upstream_headers={"MCP-Protocol-Version": "2025-06-18"},
            request_headers={
                "X-API-Key": self.wrapper_api_key,
                "Origin": "http://localhost:3000",
            },
        )
        self.assertEqual(resp.status_code, 200)
        exposed = resp.headers.get("access-control-expose-headers", "")
        self.assertIn("MCP-Protocol-Version", exposed)
        self.assertIn("Mcp-Session-Id", exposed)

    # --- 6. Safe Audit Logging ---

    def test_mcp_audit_logs_safe_metadata_and_never_leaks_secrets_or_evidence(self):
        secret_evidence_text = "CONFIDENTIAL_INVESTIGATION_EVIDENCE_PAYLOAD_998877"
        secret_query_arg = "SECRET_SUSPECT_NAME_12345"

        with self.assertLogs("app.routers.proxy", level="INFO") as captured:
            resp, _ = self._run_mcp_call(
                "POST",
                json_body={
                    "jsonrpc": "2.0",
                    "id": 50,
                    "method": "tools/call",
                    "params": {
                        "name": "iped_read_document_text",
                        "arguments": {"query": secret_query_arg, "source": "src-001", "id": 1001},
                    },
                },
                upstream_payload={
                    "jsonrpc": "2.0",
                    "id": 50,
                    "result": {
                        "content": [{"type": "text", "text": secret_evidence_text}],
                        "isError": False,
                    },
                },
            )

        self.assertEqual(resp.status_code, 200)
        joined_logs = "\n".join(captured.output)
        self.assertIn("vmid=110", joined_logs)
        self.assertIn("http=POST", joined_logs)
        self.assertIn("status=200", joined_logs)
        self.assertIn("method=tools/call", joined_logs)
        self.assertIn("tool=iped_read_document_text", joined_logs)
        self.assertIn("error=false", joined_logs)
        # Must NEVER leak secrets, arguments, or extracted evidence text
        self.assertNotIn(self.iped_secret, joined_logs)
        self.assertNotIn(self.wrapper_api_key, joined_logs)
        self.assertNotIn(secret_evidence_text, joined_logs)
        self.assertNotIn(secret_query_arg, joined_logs)

    def test_mcp_audit_logs_tool_error_and_protocol_error_flags(self):
        with self.assertLogs("app.routers.proxy", level="INFO") as captured_tool_err:
            self._run_mcp_call(
                "POST",
                json_body={
                    "jsonrpc": "2.0",
                    "id": 51,
                    "method": "tools/call",
                    "params": {"name": "iped_create_bookmark", "arguments": {"name": "ro"}},
                },
                upstream_payload={
                    "jsonrpc": "2.0",
                    "id": 51,
                    "result": {
                        "content": [{"type": "text", "text": "Read-only mode enabled"}],
                        "isError": True,
                    },
                },
            )
        tool_err_logs = "\n".join(captured_tool_err.output)
        self.assertIn("error=true", tool_err_logs)
        self.assertIn("tool_error=true", tool_err_logs)
        self.assertNotIn("Read-only mode enabled", tool_err_logs)

        with self.assertLogs("app.routers.proxy", level="INFO") as captured_rpc_err:
            self._run_mcp_call(
                "POST",
                json_body={"jsonrpc": "2.0", "id": 52, "method": "bad/method"},
                upstream_payload={
                    "jsonrpc": "2.0",
                    "id": 52,
                    "error": {"code": -32601, "message": "Method not found"},
                },
            )
        rpc_err_logs = "\n".join(captured_rpc_err.output)
        self.assertIn("error=true", rpc_err_logs)
        self.assertIn("error_codes=-32601", rpc_err_logs)

    # --- 7. Connectivity, Timeout & OpenAPI ---

    def test_mcp_upstream_errors_and_openapi_registration(self):
        with (
            patch("app.routers.proxy.get_session", return_value=self.session_data),
            patch("app.routers.proxy.refresh_session"),
            patch("app.routers.proxy.http_client.send", new=AsyncMock(side_effect=httpx.ConnectError("refused"))),
        ):
            resp_502 = self.client.post(
                self.mcp_url,
                headers={"X-API-Key": self.wrapper_api_key},
                json={"jsonrpc": "2.0", "id": 1, "method": "ping"},
            )
        self.assertEqual(resp_502.status_code, 502)

        with (
            patch("app.routers.proxy.get_session", return_value=self.session_data),
            patch("app.routers.proxy.refresh_session"),
            patch("app.routers.proxy.http_client.send", new=AsyncMock(side_effect=httpx.ReadTimeout("timeout"))),
        ):
            resp_504 = self.client.post(
                self.mcp_url,
                headers={"X-API-Key": self.wrapper_api_key},
                json={"jsonrpc": "2.0", "id": 1, "method": "ping"},
            )
        self.assertEqual(resp_504.status_code, 504)

        schema = app.openapi()
        self.assertIn("/proxy/{token}/mcp", schema["paths"])
        mcp_ops = set(schema["paths"]["/proxy/{token}/mcp"].keys())
        self.assertTrue({"post", "get", "delete", "options"}.issubset(mcp_ops))


if __name__ == "__main__":
    unittest.main()
