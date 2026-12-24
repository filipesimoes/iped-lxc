import json
import unittest
from unittest.mock import AsyncMock, patch

import httpx
from fastapi.testclient import TestClient

from app.config import settings
from app.main import app
from app.mock_iped import app as mock_iped_app


class _AsyncBytesStream(httpx.AsyncByteStream):
    def __init__(self, data: bytes):
        self._data = data

    async def __aiter__(self):
        yield self._data

    async def aclose(self):
        return None


def _make_stream_response(
    status_code: int,
    payload: object,
    request: httpx.Request,
    content_type: str = "application/json",
    raw_bytes: bytes | None = None,
) -> httpx.Response:
    data = raw_bytes if raw_bytes is not None else json.dumps(payload).encode("utf-8")
    return httpx.Response(
        status_code=status_code,
        headers={"content-type": content_type},
        stream=_AsyncBytesStream(data),
        request=request,
    )


class TestProxyV2Endpoints(unittest.TestCase):
    def setUp(self):
        self.wrapper_api_key = settings.API_KEY
        self.iped_secret = "secret-iped-v2-token-001"
        self.session_token = "session-token-v2"
        self.session_data = {
            "vmid": 105,
            "node": "pve-node-1",
            "lxc_ip": "10.10.0.55",
            "iped_api_key": self.iped_secret,
        }
        self.client = TestClient(app)

    def _run_proxy_call(self, method: str, url: str, upstream_status: int = 200, upstream_payload: object = None, json_body=None, raw_bytes=None, content_type="application/json"):
        captured_requests = []

        async def fake_send(request: httpx.Request, stream: bool = False):
            captured_requests.append(request)
            return _make_stream_response(
                upstream_status,
                upstream_payload if upstream_payload is not None else {"ok": True},
                request,
                content_type=content_type,
                raw_bytes=raw_bytes,
            )

        with (
            patch("app.routers.proxy.get_session", return_value=self.session_data),
            patch("app.routers.proxy.refresh_session"),
            patch("app.routers.proxy.http_client.send", new=AsyncMock(side_effect=fake_send)),
        ):
            response = self.client.request(
                method,
                url,
                headers={
                    "X-API-Key": self.wrapper_api_key,
                    "Authorization": "Bearer external-client-token-should-not-leak",
                },
                json=json_body,
            )

        self.assertEqual(len(captured_requests), 1)
        return response, captured_requests[0]

    def test_v2_search_forwards_json_body_and_bearer_auth(self):
        body = {
            "query": "invoice",
            "sources": ["src-001"],
            "filters": [{"field": "category", "op": "eq", "value": "Documents"}],
            "fields": ["name", "size", "hash"],
            "sort": ["-size"],
            "limit": 25,
            "includeTotal": True,
            "futureOptionalFlag": True,
        }
        upstream_resp = {
            "total": 1,
            "totalRelation": "EQUAL_TO",
            "hits": [{"source": "src-001", "id": 1001, "fields": {"name": "a.pdf", "size": 10}}],
            "nextCursor": "abc123",
        }
        response, upstream_req = self._run_proxy_call(
            "POST",
            f"/proxy/{self.session_token}/v2/search",
            upstream_payload=upstream_resp,
            json_body=body,
        )

        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json(), upstream_resp)
        self.assertEqual(upstream_req.method, "POST")
        self.assertEqual(upstream_req.url, httpx.URL(f"http://10.10.0.55:{settings.IPED_API_PORT}/v2/search"))
        self.assertEqual(json.loads(upstream_req.content.decode("utf-8")), body)
        self.assertEqual(upstream_req.headers.get("authorization"), f"Bearer {self.iped_secret}")
        self.assertIsNone(upstream_req.headers.get("x-api-key"))

    def test_v2_search_allows_empty_body(self):
        response, upstream_req = self._run_proxy_call(
            "POST",
            f"/proxy/{self.session_token}/v2/search",
            upstream_payload={"total": 0, "hits": [], "nextCursor": None},
        )
        self.assertEqual(response.status_code, 200)
        self.assertEqual(upstream_req.method, "POST")
        self.assertEqual(upstream_req.content, b"")

    def test_v2_docs_forwards_batch_request(self):
        body = {
            "docs": [{"source": "src-001", "id": 1001}, {"source": "src-002", "id": 2001}],
            "fields": ["name", "size"],
            "includeBookmarks": True,
        }
        upstream_resp = {"docs": [], "missing": [{"source": "src-002", "id": 2001}]}
        response, upstream_req = self._run_proxy_call(
            "POST",
            f"/proxy/{self.session_token}/v2/docs",
            upstream_payload=upstream_resp,
            json_body=body,
        )
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json(), upstream_resp)
        self.assertEqual(upstream_req.url, httpx.URL(f"http://10.10.0.55:{settings.IPED_API_PORT}/v2/docs"))
        self.assertEqual(json.loads(upstream_req.content.decode("utf-8")), body)
        self.assertEqual(upstream_req.headers.get("authorization"), f"Bearer {self.iped_secret}")

    def test_v2_get_endpoints_forward_query_params_and_bearer(self):
        cases = [
            (f"/proxy/{self.session_token}/v2/schema/fields?sourceID=src-001", "/v2/schema/fields?sourceID=src-001"),
            (f"/proxy/{self.session_token}/v2/categories/tree?sourceID=src-001", "/v2/categories/tree?sourceID=src-001"),
            (f"/proxy/{self.session_token}/v2/stats?topCategories=5", "/v2/stats?topCategories=5"),
        ]
        for proxy_path, expected_upstream in cases:
            response, upstream_req = self._run_proxy_call("GET", proxy_path)
            self.assertEqual(response.status_code, 200)
            self.assertEqual(
                upstream_req.url,
                httpx.URL(f"http://10.10.0.55:{settings.IPED_API_PORT}{expected_upstream}"),
            )
            self.assertEqual(upstream_req.headers.get("authorization"), f"Bearer {self.iped_secret}")

    def test_v2_preserves_api_error_statuses(self):
        for status_code, error_name in (
            (400, "Bad Request"),
            (403, "Forbidden"),
            (404, "Not Found"),
            (409, "Conflict"),
        ):
            error_payload = {
                "error": error_name,
                "message": f"Simulated {status_code}",
                "status": status_code,
                "path": "/v2/search",
            }
            response, _ = self._run_proxy_call(
                "POST",
                f"/proxy/{self.session_token}/v2/search",
                upstream_status=status_code,
                upstream_payload=error_payload,
                json_body={"query": ""},
            )
            self.assertEqual(response.status_code, status_code)
            self.assertEqual(response.json(), error_payload)

    def test_v1_thumb_endpoint_overrides_accept_and_streams(self):
        dummy_jpeg = b"\xff\xd8\xff\xe0THUMB\xff\xd9"
        response, upstream_req = self._run_proxy_call(
            "GET",
            f"/proxy/{self.session_token}/sources/src-001/docs/1001/thumb",
            content_type="image/jpeg",
            raw_bytes=dummy_jpeg,
        )
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.content, dummy_jpeg)
        self.assertEqual(upstream_req.headers.get("accept"), "*/*")
        self.assertEqual(upstream_req.headers.get("authorization"), f"Bearer {self.iped_secret}")


class TestMockIpedV2(unittest.TestCase):
    def setUp(self):
        self.client = TestClient(mock_iped_app)

    def test_health_v1_and_v2_return_full_schema(self):
        for path in ("/health", "/v2/health"):
            resp = self.client.get(path)
            self.assertEqual(resp.status_code, 200)
            data = resp.json()
            self.assertEqual(data["status"], "ok")
            self.assertIn("version", data)
            self.assertEqual(data["sourcesLoaded"], 2)
            self.assertFalse(data["readOnly"])
            self.assertFalse(data["authEnabled"])
            self.assertIsInstance(data["uptimeMs"], int)

    def test_v2_search_cursor_pagination_and_errors(self):
        page1 = self.client.post("/v2/search", json={"limit": 2, "fields": ["name", "size"]})
        self.assertEqual(page1.status_code, 200)
        p1_data = page1.json()
        self.assertEqual(p1_data["total"], 3)
        self.assertEqual(len(p1_data["hits"]), 2)
        self.assertIsNotNone(p1_data["nextCursor"])
        self.assertIsInstance(p1_data["hits"][0]["fields"]["size"], int)

        page2 = self.client.post("/v2/search", json={"limit": 2, "cursor": p1_data["nextCursor"]})
        self.assertEqual(page2.status_code, 200)
        p2_data = page2.json()
        self.assertEqual(len(p2_data["hits"]), 1)
        self.assertIsNone(p2_data["nextCursor"])

        bad_cursor = self.client.post("/v2/search", json={"cursor": "not-valid!!!"})
        self.assertEqual(bad_cursor.status_code, 400)
        self.assertEqual(bad_cursor.json()["status"], 400)

        bad_source = self.client.post("/v2/search", json={"sources": ["unknown-src"]})
        self.assertEqual(bad_source.status_code, 404)
        self.assertEqual(bad_source.json()["status"], 404)

    def test_v2_docs_batch_and_missing(self):
        resp = self.client.post(
            "/v2/docs",
            json={
                "docs": [
                    {"source": "src-001", "id": 1001},
                    {"source": "src-002", "id": 99999},
                ],
                "fields": ["name", "size"],
            },
        )
        self.assertEqual(resp.status_code, 200)
        data = resp.json()
        self.assertEqual(len(data["docs"]), 1)
        self.assertEqual(data["docs"][0]["id"], 1001)
        self.assertIn("bookmarks", data["docs"][0])
        self.assertEqual(data["missing"], [{"source": "src-002", "id": 99999}])

    def test_v2_schema_categories_stats_and_v1_compat(self):
        schema_resp = self.client.get("/v2/schema/fields")
        self.assertEqual(schema_resp.status_code, 200)
        self.assertTrue(any(f["name"] == "size" and f["hasDocValues"] for f in schema_resp.json()["fields"]))

        tree_resp = self.client.get("/v2/categories/tree")
        self.assertEqual(tree_resp.status_code, 200)
        self.assertEqual(tree_resp.json()["count"], 3)

        stats_resp = self.client.get("/v2/stats?topCategories=2")
        self.assertEqual(stats_resp.status_code, 200)
        self.assertEqual(stats_resp.json()["totalSources"], 2)
        self.assertEqual(len(stats_resp.json()["topCategories"]), 2)

        # v1 compatibility checks
        self.assertEqual(self.client.get("/sources").status_code, 200)
        self.assertEqual(self.client.get("/search").status_code, 200)
        self.assertEqual(self.client.get("/sources/src-001/docs/1001/thumb").status_code, 200)


if __name__ == "__main__":
    unittest.main()
