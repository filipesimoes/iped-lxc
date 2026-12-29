import json
import unittest
from unittest.mock import AsyncMock, patch
from urllib.parse import quote

import httpx
from fastapi.testclient import TestClient

from app.config import settings
from app.main import app
from app.mock_iped import MOCK_PREVIEW_CSP, app as mock_iped_app, reset_mock_state


class _AsyncBytesStream(httpx.AsyncByteStream):
    def __init__(self, data: bytes):
        self._data = data

    async def __aiter__(self):
        if self._data:
            yield self._data

    async def aclose(self):
        return None


def _make_stream_response(
    status_code: int,
    payload: object,
    request: httpx.Request,
    content_type: str | None = "application/json",
    raw_bytes: bytes | None = None,
    extra_headers: dict | None = None,
) -> httpx.Response:
    headers = {}
    if content_type is not None:
        headers["content-type"] = content_type
    if extra_headers:
        headers.update(extra_headers)
    if status_code == 204:
        data = b""
    elif raw_bytes is not None:
        data = raw_bytes
    else:
        data = json.dumps(payload).encode("utf-8")
    return httpx.Response(
        status_code=status_code,
        headers=headers,
        stream=_AsyncBytesStream(data),
        request=request,
    )


class TestProxyV2Phase2Endpoints(unittest.TestCase):
    def setUp(self):
        self.wrapper_api_key = settings.API_KEY
        self.iped_secret = "secret-iped-v2-phase2-token"
        self.session_token = "session-token-v2-p2"
        self.session_data = {
            "vmid": 106,
            "node": "pve-node-1",
            "lxc_ip": "10.10.0.56",
            "iped_api_key": self.iped_secret,
        }
        self.client = TestClient(app)

    def _run_proxy_call(
        self,
        method: str,
        url: str,
        upstream_status: int = 200,
        upstream_payload: object = None,
        json_body=None,
        raw_bytes: bytes | None = None,
        content_type: str | None = "application/json",
        extra_request_headers: dict | None = None,
        extra_response_headers: dict | None = None,
    ):
        captured_requests = []

        async def fake_send(request: httpx.Request, stream: bool = False):
            captured_requests.append(request)
            return _make_stream_response(
                upstream_status,
                upstream_payload if upstream_payload is not None else {"ok": True},
                request,
                content_type=content_type,
                raw_bytes=raw_bytes,
                extra_headers=extra_response_headers,
            )

        headers = {
            "X-API-Key": self.wrapper_api_key,
            "Authorization": "Bearer external-token-must-not-leak",
        }
        if extra_request_headers:
            headers.update(extra_request_headers)

        with (
            patch("app.routers.proxy.get_session", return_value=self.session_data),
            patch("app.routers.proxy.refresh_session"),
            patch("app.routers.proxy.http_client.send", new=AsyncMock(side_effect=fake_send)),
        ):
            response = self.client.request(method, url, headers=headers, json=json_body)

        self.assertEqual(len(captured_requests), 1)
        return response, captured_requests[0]

    def test_v2_facets_forwards_body_bearer_and_preserves_errors(self):
        body = {
            "query": "",
            "filters": [{"field": "category", "op": "in", "values": ["Emails"]}],
            "sources": ["src-001"],
            "facets": [
                {"field": "category", "limit": 50, "sort": "count"},
                {
                    "field": "length",
                    "ranges": [{"label": "small", "min": 0, "max": 1024, "includeMin": True, "includeMax": False}],
                },
            ],
        }
        upstream_resp = {
            "total": 42,
            "facets": {
                "category": [{"value": "Emails", "label": "Emails", "count": 42}],
                "length": [{"value": "[0, 1024)", "label": "small", "count": 10, "min": 0, "max": 1024}],
            },
        }
        response, upstream_req = self._run_proxy_call(
            "POST",
            f"/proxy/{self.session_token}/v2/facets",
            upstream_payload=upstream_resp,
            json_body=body,
        )
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json(), upstream_resp)
        self.assertEqual(upstream_req.url, httpx.URL(f"http://10.10.0.56:{settings.IPED_API_PORT}/v2/facets"))
        self.assertEqual(json.loads(upstream_req.content.decode("utf-8")), body)
        self.assertEqual(upstream_req.headers.get("authorization"), f"Bearer {self.iped_secret}")
        self.assertIsNone(upstream_req.headers.get("x-api-key"))

        for err_code in (400, 404):
            err_body = {"error": "Error", "message": f"err {err_code}", "status": err_code, "path": "/v2/facets"}
            err_resp, _ = self._run_proxy_call(
                "POST",
                f"/proxy/{self.session_token}/v2/facets",
                upstream_status=err_code,
                upstream_payload=err_body,
                json_body={"facets": [{"field": "bad_field", "scale": "invalid"}]},
            )
            self.assertEqual(err_resp.status_code, err_code)
            self.assertEqual(err_resp.json(), err_body)

    def test_v2_relation_endpoints_forward_query_params_and_bearer(self):
        cases = [
            (
                f"/proxy/{self.session_token}/v2/sources/src-001/docs/1001/children?limit=10&cursor=abc&sort=-size&fields=name,size&includeBookmarks=true",
                "/v2/sources/src-001/docs/1001/children?limit=10&cursor=abc&sort=-size&fields=name,size&includeBookmarks=true",
            ),
            (
                f"/proxy/{self.session_token}/v2/sources/src-001/docs/1002/parent?fields=name&includeBookmarks=false",
                "/v2/sources/src-001/docs/1002/parent?fields=name&includeBookmarks=false",
            ),
            (
                f"/proxy/{self.session_token}/v2/sources/src-001/docs/1002/ancestors?fields=name,path",
                "/v2/sources/src-001/docs/1002/ancestors?fields=name,path",
            ),
            (
                f"/proxy/{self.session_token}/v2/sources/src-001/docs/1001/duplicates?sources=src-001,src-002&limit=5",
                "/v2/sources/src-001/docs/1001/duplicates?sources=src-001,src-002&limit=5",
            ),
            (
                f"/proxy/{self.session_token}/v2/sources/src-001/docs/1001/references?sources=src-002&includeBookmarks=true",
                "/v2/sources/src-001/docs/1001/references?sources=src-002&includeBookmarks=true",
            ),
            (
                f"/proxy/{self.session_token}/v2/sources/src-002/docs/2001/referenced-by?limit=20&fields=name",
                "/v2/sources/src-002/docs/2001/referenced-by?limit=20&fields=name",
            ),
        ]
        for proxy_url, expected_upstream in cases:
            response, upstream_req = self._run_proxy_call("GET", proxy_url)
            self.assertEqual(response.status_code, 200)
            self.assertEqual(
                upstream_req.url,
                httpx.URL(f"http://10.10.0.56:{settings.IPED_API_PORT}{expected_upstream}"),
            )
            self.assertEqual(upstream_req.headers.get("authorization"), f"Bearer {self.iped_secret}")

    def test_v2_text_negotiates_json_and_plain_text_and_preserves_504(self):
        json_payload = {
            "source": "src-001",
            "id": 1001,
            "offset": 0,
            "length": 10,
            "totalChars": 50,
            "hasMore": True,
            "text": "0123456789",
        }
        resp_json, req_json = self._run_proxy_call(
            "GET",
            f"/proxy/{self.session_token}/v2/sources/src-001/docs/1001/text?offset=0&length=10",
            upstream_payload=json_payload,
            extra_request_headers={"Accept": "application/json"},
        )
        self.assertEqual(resp_json.status_code, 200)
        self.assertEqual(resp_json.json(), json_payload)
        self.assertEqual(req_json.headers.get("accept"), "application/json")

        plain_headers = {
            "X-Total-Chars": "50",
            "X-Text-Offset": "0",
            "X-Text-Length": "10",
            "X-Has-More": "true",
        }
        resp_plain, req_plain = self._run_proxy_call(
            "GET",
            f"/proxy/{self.session_token}/v2/sources/src-001/docs/1001/text?offset=0&length=10",
            content_type="text/plain; charset=UTF-8",
            raw_bytes=b"0123456789",
            extra_request_headers={
                "Accept": "text/plain",
                "Origin": "http://localhost:3000",
            },
            extra_response_headers=plain_headers,
        )
        self.assertEqual(resp_plain.status_code, 200)
        self.assertEqual(resp_plain.text, "0123456789")
        self.assertEqual(req_plain.headers.get("accept"), "text/plain")
        self.assertEqual(resp_plain.headers.get("x-total-chars"), "50")
        self.assertEqual(resp_plain.headers.get("x-text-offset"), "0")
        self.assertEqual(resp_plain.headers.get("x-text-length"), "10")
        self.assertEqual(resp_plain.headers.get("x-has-more"), "true")
        exposed = resp_plain.headers.get("access-control-expose-headers", "")
        for hdr in ("X-Total-Chars", "X-Text-Offset", "X-Text-Length", "X-Has-More"):
            self.assertIn(hdr, exposed)

        # Upstream 504 from IPED text parse timeout
        timeout_err = {
            "error": "Gateway Timeout",
            "message": "Document text extraction timed out",
            "status": 504,
            "path": "/v2/sources/src-001/docs/1001/text",
        }
        resp_504, _ = self._run_proxy_call(
            "GET",
            f"/proxy/{self.session_token}/v2/sources/src-001/docs/1001/text",
            upstream_status=504,
            upstream_payload=timeout_err,
        )
        self.assertEqual(resp_504.status_code, 504)
        self.assertEqual(resp_504.json(), timeout_err)

        # Proxy-level httpx.TimeoutException maps to 504
        with (
            patch("app.routers.proxy.get_session", return_value=self.session_data),
            patch("app.routers.proxy.refresh_session"),
            patch("app.routers.proxy.http_client.send", new=AsyncMock(side_effect=httpx.ReadTimeout("timed out"))),
        ):
            resp_proxy_504 = self.client.get(
                f"/proxy/{self.session_token}/v2/sources/src-001/docs/1001/text",
                headers={"X-API-Key": self.wrapper_api_key},
            )
        self.assertEqual(resp_proxy_504.status_code, 504)

    def test_v2_preview_preserves_security_headers_and_overrides_accept(self):
        html_bytes = b"<html><body>Preview</body></html>"
        sec_headers = {
            "Content-Security-Policy": MOCK_PREVIEW_CSP,
            "X-Content-Type-Options": "nosniff",
            "X-Frame-Options": "SAMEORIGIN",
            "Referrer-Policy": "no-referrer",
        }
        resp, upstream_req = self._run_proxy_call(
            "GET",
            f"/proxy/{self.session_token}/v2/sources/src-001/docs/1001/preview",
            content_type="text/html; charset=UTF-8",
            raw_bytes=html_bytes,
            extra_request_headers={"Accept": "application/json"},
            extra_response_headers=sec_headers,
        )
        self.assertEqual(resp.status_code, 200)
        self.assertEqual(resp.content, html_bytes)
        self.assertEqual(upstream_req.headers.get("accept"), "*/*")
        self.assertEqual(resp.headers.get("content-security-policy"), MOCK_PREVIEW_CSP)
        self.assertEqual(resp.headers.get("x-content-type-options"), "nosniff")
        self.assertEqual(resp.headers.get("x-frame-options"), "SAMEORIGIN")
        self.assertEqual(resp.headers.get("referrer-policy"), "no-referrer")

    def test_v2_bookmarks_routes_encoding_204_and_readonly_403(self):
        # GET /v2/bookmarks
        resp_list, req_list = self._run_proxy_call(
            "GET",
            f"/proxy/{self.session_token}/v2/bookmarks",
            upstream_payload={"totalBookmarks": 1, "totalSelected": 1, "bookmarks": []},
        )
        self.assertEqual(resp_list.status_code, 200)
        self.assertEqual(req_list.url, httpx.URL(f"http://10.10.0.56:{settings.IPED_API_PORT}/v2/bookmarks"))

        # Bookmark name with spaces, '#' and accents -> percent-encoded upstream
        special_name = "Itens #1 Prioritários"
        encoded_name = quote(special_name, safe="")

        # POST /v2/bookmarks/{name} -> 201 Created
        resp_create, req_create = self._run_proxy_call(
            "POST",
            f"/proxy/{self.session_token}/v2/bookmarks/{encoded_name}",
            upstream_status=201,
            upstream_payload={"name": special_name, "count": 0, "countsBySource": {}, "inReport": True},
            json_body={"comment": "Alta prioridade", "inReport": True},
        )
        self.assertEqual(resp_create.status_code, 201)
        self.assertEqual(
            req_create.url,
            httpx.URL(f"http://10.10.0.56:{settings.IPED_API_PORT}/v2/bookmarks/{encoded_name}"),
        )

        # DELETE /v2/bookmarks/{name} -> 204 No Content with empty body
        resp_del, req_del = self._run_proxy_call(
            "DELETE",
            f"/proxy/{self.session_token}/v2/bookmarks/{encoded_name}",
            upstream_status=204,
            content_type=None,
        )
        self.assertEqual(resp_del.status_code, 204)
        self.assertEqual(resp_del.content, b"")
        self.assertEqual(req_del.method, "DELETE")
        self.assertEqual(
            req_del.url,
            httpx.URL(f"http://10.10.0.56:{settings.IPED_API_PORT}/v2/bookmarks/{encoded_name}"),
        )

        # PUT comment, PUT items, POST apply-query
        resp_comment, req_comment = self._run_proxy_call(
            "PUT",
            f"/proxy/{self.session_token}/v2/bookmarks/{encoded_name}/comment",
            json_body={"comment": "Atualizado"},
        )
        self.assertEqual(resp_comment.status_code, 200)
        self.assertEqual(
            req_comment.url,
            httpx.URL(f"http://10.10.0.56:{settings.IPED_API_PORT}/v2/bookmarks/{encoded_name}/comment"),
        )

        resp_items, req_items = self._run_proxy_call(
            "PUT",
            f"/proxy/{self.session_token}/v2/bookmarks/{encoded_name}/items",
            json_body={"action": "add", "docs": [{"source": "src-001", "id": 1001}]},
        )
        self.assertEqual(resp_items.status_code, 200)
        self.assertEqual(
            req_items.url,
            httpx.URL(f"http://10.10.0.56:{settings.IPED_API_PORT}/v2/bookmarks/{encoded_name}/items"),
        )

        # 403 Forbidden from --read-only on apply-query
        ro_err = {
            "error": "Forbidden",
            "message": "Server is running in read-only mode; mutating operations are disabled",
            "status": 403,
            "path": f"/v2/bookmarks/{special_name}/apply-query",
        }
        resp_ro, req_apply = self._run_proxy_call(
            "POST",
            f"/proxy/{self.session_token}/v2/bookmarks/{encoded_name}/apply-query",
            upstream_status=403,
            upstream_payload=ro_err,
            json_body={"query": "category:Documents", "action": "add"},
        )
        self.assertEqual(resp_ro.status_code, 403)
        self.assertEqual(resp_ro.json(), ro_err)
        self.assertEqual(
            req_apply.url,
            httpx.URL(f"http://10.10.0.56:{settings.IPED_API_PORT}/v2/bookmarks/{encoded_name}/apply-query"),
        )

    def test_openapi_schema_includes_all_phase2_routes(self):
        schema = app.openapi()
        paths = schema["paths"]
        expected_paths = [
            "/proxy/{token}/v2/facets",
            "/proxy/{token}/v2/sources/{sourceID}/docs/{doc_id}/children",
            "/proxy/{token}/v2/sources/{sourceID}/docs/{doc_id}/parent",
            "/proxy/{token}/v2/sources/{sourceID}/docs/{doc_id}/ancestors",
            "/proxy/{token}/v2/sources/{sourceID}/docs/{doc_id}/duplicates",
            "/proxy/{token}/v2/sources/{sourceID}/docs/{doc_id}/references",
            "/proxy/{token}/v2/sources/{sourceID}/docs/{doc_id}/referenced-by",
            "/proxy/{token}/v2/sources/{sourceID}/docs/{doc_id}/text",
            "/proxy/{token}/v2/sources/{sourceID}/docs/{doc_id}/preview",
            "/proxy/{token}/v2/bookmarks",
            "/proxy/{token}/v2/bookmarks/{name}",
            "/proxy/{token}/v2/bookmarks/{name}/comment",
            "/proxy/{token}/v2/bookmarks/{name}/items",
            "/proxy/{token}/v2/bookmarks/{name}/apply-query",
        ]
        for p in expected_paths:
            self.assertIn(p, paths, f"Missing OpenAPI path: {p}")


class TestMockIpedV2Phase2(unittest.TestCase):
    def setUp(self):
        reset_mock_state(read_only=False)
        self.client = TestClient(mock_iped_app)

    def tearDown(self):
        reset_mock_state(read_only=False)

    def test_v2_facets_terms_virtual_ranges_scale_and_errors(self):
        resp = self.client.post(
            "/v2/facets",
            json={
                "facets": [
                    {"field": "category", "limit": 10, "sort": "count"},
                    {"field": "bookmarks", "sort": "value"},
                    {"field": "selected"},
                    {
                        "field": "length",
                        "ranges": [
                            {"label": "small", "min": 0, "max": 100000, "includeMin": True, "includeMax": False},
                            {"label": "large", "min": 100000, "max": None},
                        ],
                    },
                    {"field": "size", "scale": "log"},
                ]
            },
        )
        self.assertEqual(resp.status_code, 200)
        data = resp.json()
        self.assertEqual(data["total"], 3)
        self.assertEqual(data["facets"]["category"][0]["value"], "Documents")
        self.assertEqual(data["facets"]["category"][0]["count"], 2)
        self.assertEqual([b["value"] for b in data["facets"]["bookmarks"]], ["financial", "important"])
        self.assertEqual(len(data["facets"]["selected"]), 2)
        self.assertEqual(data["facets"]["length"][0]["label"], "small")
        self.assertEqual(data["facets"]["length"][0]["count"], 1)
        self.assertEqual(data["facets"]["length"][1]["label"], "large")
        self.assertEqual(data["facets"]["length"][1]["count"], 2)
        self.assertTrue(len(data["facets"]["size"]) >= 1)

        # Invalid scale -> 400
        bad_scale = self.client.post("/v2/facets", json={"facets": [{"field": "size", "scale": "quadratic"}]})
        self.assertEqual(bad_scale.status_code, 400)

        # Unknown source -> 404
        bad_source = self.client.post("/v2/facets", json={"sources": ["nope"], "facets": [{"field": "category"}]})
        self.assertEqual(bad_source.status_code, 404)

    def test_v2_relations_endpoints(self):
        # Children of 1001 -> [1002]
        children = self.client.get("/v2/sources/src-001/docs/1001/children?fields=name&includeBookmarks=true")
        self.assertEqual(children.status_code, 200)
        c_data = children.json()
        self.assertEqual(c_data["total"], 1)
        self.assertEqual(c_data["hits"][0]["id"], 1002)
        self.assertIn("bookmarks", c_data["hits"][0])

        # Parent of 1002 -> 1001; parent of root 1001 -> null
        parent = self.client.get("/v2/sources/src-001/docs/1002/parent")
        self.assertEqual(parent.status_code, 200)
        self.assertEqual(parent.json()["parentId"], 1001)
        self.assertEqual(parent.json()["parent"]["id"], 1001)

        root_parent = self.client.get("/v2/sources/src-001/docs/1001/parent")
        self.assertEqual(root_parent.status_code, 200)
        self.assertIsNone(root_parent.json()["parentId"])
        self.assertIsNone(root_parent.json()["parent"])

        # Ancestors of 1002 -> [1001]
        ancestors = self.client.get("/v2/sources/src-001/docs/1002/ancestors")
        self.assertEqual(ancestors.status_code, 200)
        self.assertEqual([a["id"] for a in ancestors.json()["ancestors"]], [1001])

        # Duplicates excludes self
        dups = self.client.get("/v2/sources/src-001/docs/1001/duplicates")
        self.assertEqual(dups.status_code, 200)
        self.assertEqual(dups.json()["total"], 0)

        # References & referenced-by
        refs = self.client.get("/v2/sources/src-001/docs/1001/references")
        self.assertEqual(refs.status_code, 200)
        self.assertEqual(refs.json()["hits"][0]["id"], 2001)

        ref_by = self.client.get("/v2/sources/src-002/docs/2001/referenced-by")
        self.assertEqual(ref_by.status_code, 200)
        self.assertEqual(ref_by.json()["hits"][0]["id"], 1001)

        # Missing doc -> 404
        missing = self.client.get("/v2/sources/src-001/docs/9999/children")
        self.assertEqual(missing.status_code, 404)

    def test_v2_text_pagination_negotiation_and_preview(self):
        # Paginated JSON
        p1 = self.client.get("/v2/sources/src-001/docs/1001/text?offset=0&length=40")
        self.assertEqual(p1.status_code, 200)
        p1_data = p1.json()
        self.assertEqual(p1_data["offset"], 0)
        self.assertEqual(p1_data["length"], 40)
        self.assertTrue(p1_data["hasMore"])

        # Plain text negotiation with headers
        p2 = self.client.get(
            f"/v2/sources/src-001/docs/1001/text?offset=40&length={p1_data['totalChars']}",
            headers={"Accept": "text/plain"},
        )
        self.assertEqual(p2.status_code, 200)
        self.assertTrue(p2.headers["content-type"].startswith("text/plain"))
        self.assertEqual(int(p2.headers["x-total-chars"]), p1_data["totalChars"])
        self.assertEqual(int(p2.headers["x-text-offset"]), 40)
        self.assertEqual(p2.headers["x-has-more"], "false")

        # Invalid params -> 400
        self.assertEqual(self.client.get("/v2/sources/src-001/docs/1001/text?offset=-1").status_code, 400)
        self.assertEqual(self.client.get("/v2/sources/src-001/docs/1001/text?length=0").status_code, 400)
        self.assertEqual(self.client.get("/v2/sources/src-001/docs/1001/text?length=2000000").status_code, 400)

        # Preview with anti-XSS headers & 404 when missing
        prev = self.client.get("/v2/sources/src-001/docs/1001/preview")
        self.assertEqual(prev.status_code, 200)
        self.assertIn("sandbox allow-scripts", prev.headers["content-security-policy"])
        self.assertEqual(prev.headers["x-content-type-options"], "nosniff")
        self.assertEqual(prev.headers["x-frame-options"], "SAMEORIGIN")
        self.assertEqual(prev.headers["referrer-policy"], "no-referrer")

        no_prev = self.client.get("/v2/sources/src-002/docs/2001/preview")
        self.assertEqual(no_prev.status_code, 404)

    def test_v2_bookmarks_lifecycle_and_readonly_mode(self):
        # List initial bookmarks
        lst = self.client.get("/v2/bookmarks")
        self.assertEqual(lst.status_code, 200)
        self.assertEqual(lst.json()["totalBookmarks"], 2)

        # Create -> 201
        created = self.client.post("/v2/bookmarks/Relevante", json={"comment": "Prioritário", "inReport": True})
        self.assertEqual(created.status_code, 201)
        self.assertEqual(created.json()["name"], "Relevante")
        self.assertTrue(created.json()["inReport"])

        # Update comment -> 200
        updated = self.client.put("/v2/bookmarks/Relevante/comment", json={"comment": "Comentário revisado"})
        self.assertEqual(updated.status_code, 200)
        self.assertEqual(updated.json()["comment"], "Comentário revisado")

        # Mutate explicit items -> 200
        added = self.client.put(
            "/v2/bookmarks/Relevante/items",
            json={"action": "add", "docs": [{"source": "src-001", "id": 1001}, {"source": "src-001", "id": 1002}]},
        )
        self.assertEqual(added.status_code, 200)
        self.assertEqual(added.json()["matched"], 2)
        self.assertEqual(added.json()["modified"], 2)
        self.assertEqual(added.json()["count"], 2)

        # Apply query -> 200
        applied = self.client.post(
            "/v2/bookmarks/Relevante/apply-query",
            json={"query": "category:Documents", "action": "add"},
        )
        self.assertEqual(applied.status_code, 200)
        self.assertEqual(applied.json()["matched"], 2)
        self.assertEqual(applied.json()["modified"], 1)  # 1001 already bookmarked, 2001 added
        self.assertEqual(applied.json()["count"], 3)

        # Delete -> 204
        deleted = self.client.delete("/v2/bookmarks/Relevante")
        self.assertEqual(deleted.status_code, 204)
        self.assertEqual(self.client.delete("/v2/bookmarks/Relevante").status_code, 404)

        # Read-only mode: POST /v2/facets allowed (200), bookmark mutations blocked (403)
        reset_mock_state(read_only=True)
        self.assertTrue(self.client.get("/v2/health").json()["readOnly"])
        self.assertEqual(
            self.client.post("/v2/facets", json={"facets": [{"field": "category"}]}).status_code,
            200,
        )
        self.assertEqual(self.client.post("/v2/bookmarks/Blocked", json={}).status_code, 403)
        self.assertEqual(self.client.delete("/v2/bookmarks/important").status_code, 403)
        self.assertEqual(self.client.put("/v2/bookmarks/important/comment", json={"comment": "x"}).status_code, 403)
        self.assertEqual(
            self.client.put("/v2/bookmarks/important/items", json={"action": "add", "docs": []}).status_code,
            403,
        )
        self.assertEqual(
            self.client.post("/v2/bookmarks/important/apply-query", json={"action": "add"}).status_code,
            403,
        )


if __name__ == "__main__":
    unittest.main()
