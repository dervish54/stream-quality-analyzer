import json
import os
import subprocess
import tempfile
import threading
import time
import unittest
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from unittest.mock import patch

from stream_quality.agy_accounts import (
    AGYQuotaExceeded,
    configure_agy_accounts,
    parse_quota_reset_seconds,
    reset_account,
    run_agy,
)


class AgyAccountTests(unittest.TestCase):
    def setUp(self):
        environment = patch.dict(os.environ, {"AGY_TRANSPORT": "cli"})
        environment.start()
        self.addCleanup(environment.stop)
        configure_agy_accounts({
            "accounts": [{"id": "primary"}, {"id": "secondary"}],
            "weights": {"primary": 1, "secondary": 2},
        })

    def test_parses_five_hour_and_weekly_reset_windows(self):
        self.assertEqual(parse_quota_reset_seconds("Individual quota reached. Resets in 37m51s."), 37 * 60 + 51)
        self.assertEqual(parse_quota_reset_seconds("Resets in 5h."), 5 * 3600)
        self.assertEqual(parse_quota_reset_seconds("Resets in 1w2d3h."), 604800 + 2 * 86400 + 3 * 3600)

    def test_weighted_rotation_is_secondary_secondary_primary(self):
        responses = [subprocess.CompletedProcess(["agy"], 0, '{"status":"SUCCESS"}', "") for _ in range(6)]
        with tempfile.TemporaryDirectory() as directory, patch.dict(os.environ, {"STREAM_QUALITY_RUNTIME_ROOT": directory}, clear=False), patch("stream_quality.agy_accounts.agy_command", return_value=["agy"]), patch("stream_quality.agy_accounts.agy_environment", return_value={}), patch("stream_quality.agy_accounts.subprocess.run", side_effect=responses):
            accounts = [run_agy(["-p", "x"], timeout=1).account_id for _ in range(6)]
        self.assertEqual(accounts, ["secondary", "secondary", "primary", "secondary", "secondary", "primary"])

    def test_quota_fails_over_once_to_other_account(self):
        quota = subprocess.CompletedProcess(["agy"], 1, '{"error":"Individual quota reached. Resets in 5h."}', "")
        success = subprocess.CompletedProcess(["agy"], 0, '{"status":"SUCCESS"}', "")
        with tempfile.TemporaryDirectory() as directory, patch.dict(os.environ, {"STREAM_QUALITY_RUNTIME_ROOT": directory}, clear=False), patch("stream_quality.agy_accounts.agy_command", return_value=["agy"]), patch("stream_quality.agy_accounts.agy_environment", return_value={}), patch("stream_quality.agy_accounts.subprocess.run", side_effect=[quota, success]):
            result = run_agy(["-p", "x"], timeout=1)
        self.assertEqual(result.account_id, "primary")
        self.assertEqual(result.failover_from, "secondary")

    def test_two_quota_responses_raise_typed_error(self):
        quota = subprocess.CompletedProcess(["agy"], 1, '{"error":"Individual quota reached. Resets in 5h."}', "")
        with tempfile.TemporaryDirectory() as directory, patch.dict(os.environ, {"STREAM_QUALITY_RUNTIME_ROOT": directory}, clear=False), patch("stream_quality.agy_accounts.agy_command", return_value=["agy"]), patch("stream_quality.agy_accounts.agy_environment", return_value={}), patch("stream_quality.agy_accounts.subprocess.run", side_effect=[quota, quota]):
            with self.assertRaises(AGYQuotaExceeded) as caught:
                run_agy(["-p", "x"], timeout=1)
        self.assertEqual(caught.exception.parsed_reset_seconds, 5 * 3600)

    def test_one_account_allows_two_parallel_requests_without_false_quota(self):
        configure_agy_accounts({"accounts": [{"id": "primary"}], "weights": {"primary": 1}})
        active = 0
        maximum = 0
        lock = threading.Lock()

        def response(*_args, **_kwargs):
            nonlocal active, maximum
            with lock:
                active += 1
                maximum = max(maximum, active)
            time.sleep(0.03)
            with lock:
                active -= 1
            return subprocess.CompletedProcess(["agy"], 0, '{"status":"SUCCESS"}', "")

        with tempfile.TemporaryDirectory() as directory, patch.dict(os.environ, {"STREAM_QUALITY_RUNTIME_ROOT": directory}, clear=False), patch("stream_quality.agy_accounts.agy_command", return_value=["agy"]), patch("stream_quality.agy_accounts.agy_environment", return_value={}), patch("stream_quality.agy_accounts.subprocess.run", side_effect=response):
            with ThreadPoolExecutor(max_workers=5) as pool:
                results = list(pool.map(lambda _: run_agy(["-p", "x"], timeout=1).account_id, range(5)))

        self.assertEqual(results, ["primary"] * 5)
        self.assertEqual(maximum, 2)

    def test_stale_lease_does_not_block_account(self):
        configure_agy_accounts({"accounts": [{"id": "primary"}], "weights": {"primary": 1}})
        with tempfile.TemporaryDirectory() as directory, patch.dict(os.environ, {"STREAM_QUALITY_RUNTIME_ROOT": directory}, clear=False), patch("stream_quality.agy_accounts.agy_command", return_value=["agy"]), patch("stream_quality.agy_accounts.agy_environment", return_value={}), patch("stream_quality.agy_accounts.subprocess.run", return_value=subprocess.CompletedProcess(["agy"], 0, "ok", "")):
            state_path = Path(directory) / "agy_accounts_state.json"
            state_path.write_text('{"schema_version":1,"rotation_index":0,"accounts":{"primary":{"state":"ready","quota_retry_at_epoch":null,"lease_until_epoch":9999999999}}}', encoding="utf-8")
            self.assertEqual(run_agy(["-p", "x"], timeout=1).account_id, "primary")

    def test_explicit_reset_reenables_disabled_account(self):
        configure_agy_accounts({"accounts": [{"id": "primary"}], "weights": {"primary": 1}})
        with tempfile.TemporaryDirectory() as directory, patch.dict(
            os.environ, {"STREAM_QUALITY_RUNTIME_ROOT": directory}, clear=False,
        ), patch(
            "stream_quality.agy_accounts.agy_command", return_value=["agy"],
        ), patch(
            "stream_quality.agy_accounts.agy_environment", return_value={},
        ), patch(
            "stream_quality.agy_accounts.subprocess.run",
            return_value=subprocess.CompletedProcess(["agy"], 0, "ok", ""),
        ):
            state_path = Path(directory) / "agy_accounts_state.json"
            state_path.write_text(json.dumps({
                "schema_version": 1,
                "rotation_index": 0,
                "accounts": {"primary": {
                    "state": "disabled",
                    "quota_retry_at_epoch": 9_999_999_999,
                    "lease_until_epoch": 123,
                    "last_error": "stale auth failure",
                }},
            }), encoding="utf-8")

            reset_account("primary")
            result = run_agy(["-p", "x"], timeout=1)
            persisted = json.loads(state_path.read_text(encoding="utf-8"))["accounts"]["primary"]

        self.assertEqual(result.account_id, "primary")
        self.assertEqual(persisted["state"], "ready")
        self.assertIsNone(persisted["quota_retry_at_epoch"])
        self.assertEqual(persisted["lease_until_epoch"], 0)
        self.assertIsNone(persisted["last_error"])


if __name__ == "__main__":
    unittest.main()
