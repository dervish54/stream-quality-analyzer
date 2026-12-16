import json
import subprocess
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from stream_quality.agy_accounts import AgyRunResult
from stream_quality.agy_accounts import AGYQuotaExceeded
from stream_quality.core import PipelineError, call_agy_text


class StreamQualityCoreTests(unittest.TestCase):
    def test_agy_text_retries_quality_failure_without_caching_invalid_draft(self):
        responses = [
            subprocess.CompletedProcess(["agy"], 0, json.dumps({"status": "SUCCESS", "response": "bad"}), ""),
            subprocess.CompletedProcess(["agy"], 0, json.dumps({"status": "SUCCESS", "response": "good"}), ""),
        ]

        def validator(value):
            if value != "good":
                raise PipelineError("missing required final instruction")

        invocations = [AgyRunResult(item, "secondary") for item in responses]
        with tempfile.TemporaryDirectory() as temporary, patch("stream_quality.core.run_agy", side_effect=invocations) as run:
            value, metadata = call_agy_text(
                "write a brief",
                Path(temporary),
                "brief",
                validator=validator,
            )

            self.assertEqual(value, "good")
            self.assertEqual(metadata["attempt"], 2)
            self.assertEqual(run.call_count, 2)
            self.assertTrue((Path(temporary) / "brief.attempt-1.validation.json").exists())
            self.assertTrue((Path(temporary) / "brief.attempt-2.validation.json").exists())
            self.assertEqual((Path(temporary) / "brief.response.txt").read_text(encoding="utf-8"), "good\n")

    def test_quota_error_does_not_run_internal_three_attempt_loop(self):
        quota = AGYQuotaExceeded("secondary", "Individual quota reached", 9_999_999_999, 3600)
        with tempfile.TemporaryDirectory() as temporary, patch("stream_quality.core.run_agy", side_effect=quota) as run:
            with self.assertRaises(AGYQuotaExceeded):
                call_agy_text("write a brief", Path(temporary), "brief")
        run.assert_called_once()


if __name__ == "__main__":
    unittest.main()
