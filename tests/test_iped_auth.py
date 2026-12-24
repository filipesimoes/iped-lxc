import json
import unittest
from unittest.mock import AsyncMock, MagicMock, patch

import httpx
from fastapi.testclient import TestClient

from app.config import settings
from app.main import app
from app.routers.proxy import _is_public_iped_request
from app.tasks import provision_container_task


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
    extra_headers: dict | None = None,
) -> httpx.Response:
    headers = {"content-type": "application/json"}
    if extra_headers:
        headers.update(extra_headers)
    return httpx.Response(
        status_code=status_code,
        headers=headers,
        stream=_AsyncBytesStream(json.dumps(payload).encode("utf-8")),
        request=request,
    )


class TestProxyBearerAuth(unittest.TestCase):
    def setUp(self):
        self.wrapper_api_key = settings.API_KEY
        self.iped_secret = "secret-iped-bearer-token-999"
        self.session_token = "session-token-abc"
        self.session_data = {
            "vmid": 101,
            "node": "pve-node-1",
            "lxc_ip": "10.10.0.50",
            "iped_api_key": self.iped_secret,
        }
        self.client = TestClient(app)

    def test_proxy_injects_bearer_and_strips_external_auth_headers(self):
        captured_requests = []

        async def fake_send(request: httpx.Request, stream: bool = False):
            captured_requests.append(request)
            return _make_stream_response(200, [{"id": "src-001"}], request)

        with (
            patch("app.routers.proxy.get_session", return_value=self.session_data),
            patch("app.routers.proxy.refresh_session"),
            patch("app.routers.proxy.http_client.send", new=AsyncMock(side_effect=fake_send)),
        ):
            response = self.client.get(
                f"/proxy/{self.session_token}/sources",
                headers={
                    "X-API-Key": self.wrapper_api_key,
                    "Authorization": "Bearer external-client-token-should-not-leak",
                },
            )

        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json(), [{"id": "src-001"}])
        self.assertEqual(len(captured_requests), 1)

        upstream_headers = {k.lower(): v for k, v in captured_requests[0].headers.items()}
        self.assertEqual(upstream_headers.get("authorization"), f"Bearer {self.iped_secret}")
        self.assertNotIn("x-api-key", upstream_headers)
        self.assertNotIn("external-client-token-should-not-leak", str(upstream_headers))

    def test_proxy_health_and_v2_health_work_without_bearer_header(self):
        session_without_key = {
            "vmid": 102,
            "node": "pve-node-1",
            "lxc_ip": "10.10.0.51",
            "iped_api_key": None,
        }

        for endpoint in ("health", "v2/health"):
            captured_requests = []

            async def fake_send(request: httpx.Request, stream: bool = False):
                captured_requests.append(request)
                return _make_stream_response(200, {"status": "ok"}, request)

            with (
                patch("app.routers.proxy.get_session", return_value=session_without_key),
                patch("app.routers.proxy.refresh_session"),
                patch("app.routers.proxy.http_client.send", new=AsyncMock(side_effect=fake_send)),
            ):
                response = self.client.get(
                    f"/proxy/{self.session_token}/{endpoint}",
                    headers={"X-API-Key": self.wrapper_api_key},
                )

            self.assertEqual(response.status_code, 200, f"Failed for /{endpoint}")
            self.assertEqual(len(captured_requests), 1)
            upstream_headers = {k.lower(): v for k, v in captured_requests[0].headers.items()}
            self.assertNotIn("authorization", upstream_headers)
            self.assertNotIn("x-api-key", upstream_headers)

    def test_options_preflight_succeeds_and_is_marked_public(self):
        self.assertTrue(_is_public_iped_request("OPTIONS", "sources"))
        self.assertTrue(_is_public_iped_request("GET", "health"))
        self.assertTrue(_is_public_iped_request("GET", "/v2/health/"))
        self.assertFalse(_is_public_iped_request("GET", "sources"))

        response = self.client.options(
            f"/proxy/{self.session_token}/sources",
            headers={
                "Origin": "http://localhost:3000",
                "Access-Control-Request-Method": "GET",
            },
        )
        self.assertEqual(response.status_code, 200)

    def test_proxy_preserves_401_response_and_does_not_leak_key_in_logs(self):
        upstream_error_payload = {
            "error": "Unauthorized",
            "message": "Invalid or expired Bearer token",
            "status": 401,
            "path": "/sources",
        }

        async def fake_send(request: httpx.Request, stream: bool = False):
            return _make_stream_response(
                401,
                upstream_error_payload,
                request,
                extra_headers={"WWW-Authenticate": "Bearer"},
            )

        with (
            patch("app.routers.proxy.get_session", return_value=self.session_data),
            patch("app.routers.proxy.refresh_session"),
            patch("app.routers.proxy.http_client.send", new=AsyncMock(side_effect=fake_send)),
            self.assertLogs("app.routers.proxy", level="WARNING") as captured_logs,
        ):
            response = self.client.get(
                f"/proxy/{self.session_token}/sources",
                headers={"X-API-Key": self.wrapper_api_key},
            )

        self.assertEqual(response.status_code, 401)
        self.assertEqual(response.headers.get("www-authenticate"), "Bearer")
        self.assertEqual(response.json(), upstream_error_payload)
        self.assertNotIn(self.iped_secret, response.text)
        for log_entry in captured_logs.output:
            self.assertNotIn(self.iped_secret, log_entry)


class TestProvisionTaskBearerAuth(unittest.TestCase):
    def test_provision_task_polls_with_bearer_header(self):
        iped_secret = "secret-task-bearer-token-123"
        proxmox_mock = MagicMock()
        proxmox_mock.get_container_ip.return_value = "10.10.0.60"

        mock_http_client = MagicMock()
        mock_http_client.__enter__.return_value = mock_http_client
        mock_http_client.get.return_value = httpx.Response(
            status_code=200,
            json=[],
            request=httpx.Request("GET", "http://10.10.0.60/sources"),
        )

        with (
            patch("app.tasks.get_proxmox_client", return_value=proxmox_mock),
            patch("app.tasks.set_job_status"),
            patch("app.tasks.set_session"),
            patch("app.tasks.httpx.Client", return_value=mock_http_client),
        ):
            token = provision_container_task.run(
                "job-ok", 201, "pve-node-1", "vmbr0", iped_secret
            )

        self.assertTrue(token)
        mock_http_client.get.assert_called_once()
        _, kwargs = mock_http_client.get.call_args
        headers = kwargs.get("headers", {})
        self.assertEqual(headers.get("Authorization"), f"Bearer {iped_secret}")
        self.assertNotIn("X-API-Key", headers)

    def test_provision_task_fails_fast_on_401_without_leaking_key(self):
        iped_secret = "secret-task-invalid-token-456"
        proxmox_mock = MagicMock()
        proxmox_mock.get_container_ip.return_value = "10.10.0.61"

        mock_http_client = MagicMock()
        mock_http_client.__enter__.return_value = mock_http_client
        mock_http_client.get.return_value = httpx.Response(
            status_code=401,
            json={
                "error": "Unauthorized",
                "message": "Invalid Bearer token",
                "status": 401,
                "path": "/sources",
            },
            headers={"WWW-Authenticate": "Bearer"},
            request=httpx.Request("GET", "http://10.10.0.61/sources"),
        )

        mock_redis = MagicMock()
        mock_redis.scard.return_value = 0

        with (
            patch("app.tasks.get_proxmox_client", return_value=proxmox_mock),
            patch("app.tasks.set_job_status") as mock_set_job_status,
            patch("app.tasks.httpx.Client", return_value=mock_http_client),
            patch("app.tasks.time.sleep") as mock_sleep,
            patch("app.redis_state.get_redis_client", return_value=mock_redis),
            self.assertLogs("app.tasks", level="ERROR") as captured_logs,
        ):
            with self.assertRaises(PermissionError):
                provision_container_task.run(
                    "job-401", 202, "pve-node-1", "vmbr0", iped_secret
                )

        # Must fail fast without sleeping/retrying for 5 minutes
        mock_sleep.assert_not_called()

        # Final job status must report 401 clearly without leaking the secret
        failed_calls = [
            call for call in mock_set_job_status.call_args_list
            if len(call.args) >= 2 and call.args[1] == "Failed"
        ]
        self.assertEqual(len(failed_calls), 1)
        error_text = failed_calls[0].kwargs.get("error", "")
        self.assertIn("401 Unauthorized", error_text)
        self.assertIn("Invalid Bearer token", error_text)
        self.assertNotIn(iped_secret, error_text)

        for log_entry in captured_logs.output:
            self.assertNotIn(iped_secret, log_entry)


if __name__ == "__main__":
    unittest.main()
