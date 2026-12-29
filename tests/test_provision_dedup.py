import json
import unittest
from unittest.mock import MagicMock, patch

import httpx
from fastapi.testclient import TestClient

from app.config import settings
from app.main import app
from app.redis_state import (
    acquire_vmid_provisioning_job,
    release_vmid_provisioning_job,
    set_job_status,
)
from app.tasks import provision_container_task


class _InMemoryRedis:
    """Minimal Redis stub supporting get/set(nx, ex)/delete/publish/eval/scard for unit tests."""

    def __init__(self):
        self.store: dict[str, str] = {}
        self.published: list[tuple[str, str]] = []

    def get(self, key: str):
        return self.store.get(key)

    def set(self, key: str, value: str, nx: bool = False, ex: int | None = None):
        if nx and key in self.store:
            return None
        self.store[key] = value
        return True

    def delete(self, *keys: str) -> int:
        deleted = 0
        for key in keys:
            if key in self.store:
                del self.store[key]
                deleted += 1
        return deleted

    def publish(self, channel: str, message: str) -> int:
        self.published.append((channel, message))
        return 1

    def eval(self, script: str, numkeys: int, key: str, expected_val: str) -> int:
        # Matches _RELEASE_LOCK_LUA compare-and-delete semantics
        if self.store.get(key) == expected_val:
            del self.store[key]
            return 1
        return 0

    def scard(self, key: str) -> int:
        return 0


class TestProvisionDeduplication(unittest.TestCase):
    def setUp(self):
        self.fake_redis = _InMemoryRedis()
        self.client = TestClient(app)
        self.headers = {"X-API-Key": settings.API_KEY}

    def _start_payload(self, vmid: int = 101) -> dict:
        return {
            "vmid": vmid,
            "iped_api_key": "secret-iped-key",
            "proxmox_node": "pve-node-1",
            "proxmox_bridge": "vmbr0",
        }

    def test_concurrent_starts_for_same_vmid_return_same_job_and_spawn_once(self):
        with (
            patch("app.redis_state.get_redis_client", return_value=self.fake_redis),
            patch("app.routers.provision.provision_container_task.delay") as mock_delay,
        ):
            r1 = self.client.post("/v1/instances/start", json=self._start_payload(101), headers=self.headers)
            r2 = self.client.post("/v1/instances/start", json=self._start_payload(101), headers=self.headers)

        self.assertEqual(r1.status_code, 202)
        self.assertEqual(r2.status_code, 202)

        body1 = r1.json()
        body2 = r2.json()
        self.assertEqual(body1["job_id"], body2["job_id"])
        self.assertEqual(body1["status"], "Pending")
        self.assertEqual(body2["status"], "Pending")
        self.assertEqual(body2["vmid"], 101)
        mock_delay.assert_called_once()

        # Verify unused job entry from second request was cleaned up
        job_keys = [k for k in self.fake_redis.store if k.startswith("job:")]
        self.assertEqual(job_keys, [f"job:{body1['job_id']}"])

    def test_concurrent_starts_for_different_vmids_spawn_independent_jobs(self):
        with (
            patch("app.redis_state.get_redis_client", return_value=self.fake_redis),
            patch("app.routers.provision.provision_container_task.delay") as mock_delay,
        ):
            r1 = self.client.post("/v1/instances/start", json=self._start_payload(101), headers=self.headers)
            r2 = self.client.post("/v1/instances/start", json=self._start_payload(102), headers=self.headers)

        self.assertEqual(r1.status_code, 202)
        self.assertEqual(r2.status_code, 202)
        self.assertNotEqual(r1.json()["job_id"], r2.json()["job_id"])
        self.assertEqual(mock_delay.call_count, 2)

    def test_stale_lock_pointing_to_terminal_or_missing_job_is_recovered(self):
        with (
            patch("app.redis_state.get_redis_client", return_value=self.fake_redis),
            patch("app.routers.provision.provision_container_task.delay") as mock_delay,
        ):
            # Simulate a stale lock whose job already finished as Failed
            set_job_status("stale-job-1", "Failed", error="old failure", vmid=105)
            acquire_vmid_provisioning_job(105, "stale-job-1")

            r1 = self.client.post("/v1/instances/start", json=self._start_payload(105), headers=self.headers)

            # Simulate a stale lock whose job key expired/missing
            self.fake_redis.store["vmid_provisioning_job:106"] = "missing-job-2"
            r2 = self.client.post("/v1/instances/start", json=self._start_payload(106), headers=self.headers)

        self.assertEqual(r1.status_code, 202)
        self.assertNotEqual(r1.json()["job_id"], "stale-job-1")
        self.assertEqual(r2.status_code, 202)
        self.assertNotEqual(r2.json()["job_id"], "missing-job-2")
        self.assertEqual(mock_delay.call_count, 2)

    def test_release_lock_compare_and_delete_does_not_remove_newer_job_lock(self):
        with patch("app.redis_state.get_redis_client", return_value=self.fake_redis):
            self.assertIsNone(acquire_vmid_provisioning_job(110, "job-new"))
            self.assertFalse(release_vmid_provisioning_job(110, "job-old"))
            self.assertEqual(self.fake_redis.get("vmid_provisioning_job:110"), "job-new")
            self.assertTrue(release_vmid_provisioning_job(110, "job-new"))
            self.assertIsNone(self.fake_redis.get("vmid_provisioning_job:110"))

    def test_enqueue_failure_releases_lock_and_marks_job_failed(self):
        with (
            patch("app.redis_state.get_redis_client", return_value=self.fake_redis),
            patch(
                "app.routers.provision.provision_container_task.delay",
                side_effect=RuntimeError("broker unavailable"),
            ),
        ):
            with self.assertRaises(RuntimeError):
                self.client.post("/v1/instances/start", json=self._start_payload(120), headers=self.headers)

        # Lock must be released so subsequent requests are not blocked
        self.assertIsNone(self.fake_redis.get("vmid_provisioning_job:120"))
        job_keys = [k for k in self.fake_redis.store if k.startswith("job:")]
        self.assertEqual(len(job_keys), 1)
        saved_job = json.loads(self.fake_redis.store[job_keys[0]])
        self.assertEqual(saved_job["status"], "Failed")
        self.assertIn("broker unavailable", saved_job["error"])

    def test_provision_task_releases_lock_on_success_and_on_error(self):
        proxmox_mock = MagicMock()
        proxmox_mock.get_container_ip.return_value = "10.10.0.80"

        # 1. Success case
        mock_http_ok = MagicMock()
        mock_http_ok.__enter__.return_value = mock_http_ok
        mock_http_ok.get.return_value = httpx.Response(
            status_code=200,
            json=[],
            request=httpx.Request("GET", "http://10.10.0.80/sources"),
        )

        with (
            patch("app.redis_state.get_redis_client", return_value=self.fake_redis),
            patch("app.tasks.get_proxmox_client", return_value=proxmox_mock),
            patch("app.tasks.set_session"),
            patch("app.tasks.httpx.Client", return_value=mock_http_ok),
        ):
            acquire_vmid_provisioning_job(201, "job-success")
            token = provision_container_task.run("job-success", 201, "pve-node-1", "vmbr0", "secret")

        self.assertTrue(token)
        self.assertIsNone(self.fake_redis.get("vmid_provisioning_job:201"))

        # 2. Error case (401 Unauthorized)
        mock_http_401 = MagicMock()
        mock_http_401.__enter__.return_value = mock_http_401
        mock_http_401.get.return_value = httpx.Response(
            status_code=401,
            json={"error": "Unauthorized", "message": "Invalid Bearer token"},
            request=httpx.Request("GET", "http://10.10.0.80/sources"),
        )

        with (
            patch("app.redis_state.get_redis_client", return_value=self.fake_redis),
            patch("app.tasks.get_proxmox_client", return_value=proxmox_mock),
            patch("app.tasks.httpx.Client", return_value=mock_http_401),
            self.assertLogs("app.tasks", level="ERROR"),
        ):
            acquire_vmid_provisioning_job(202, "job-fail")
            with self.assertRaises(PermissionError):
                provision_container_task.run("job-fail", 202, "pve-node-1", "vmbr0", "wrong-secret")

        self.assertIsNone(self.fake_redis.get("vmid_provisioning_job:202"))


if __name__ == "__main__":
    unittest.main()
