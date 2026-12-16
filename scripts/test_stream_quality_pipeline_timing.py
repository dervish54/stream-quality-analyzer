import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from stream_quality.pipeline import pipeline_operation


class StreamQualityPipelineTimingTests(unittest.TestCase):
    def test_success_logs_start_and_completion_with_elapsed_time(self):
        with tempfile.TemporaryDirectory() as directory, patch(
            "stream_quality.pipeline.time.monotonic", side_effect=[10.0, 12.345]
        ), patch(
            "stream_quality.pipeline.utc_now", return_value="2026-09-17T10:00:00+00:00"
        ), patch("stream_quality.pipeline.log_event") as log:
            with pipeline_operation(
                Path(directory), "substage", "visual_cta_analysis",
                job_id="drive-1", transcript_id="transcript-1",
            ):
                pass

        self.assertEqual(log.call_count, 2)
        self.assertEqual(log.call_args_list[0].args[1], "pipeline_substage_started")
        self.assertEqual(log.call_args_list[1].args[1], "pipeline_substage_completed")
        fields = log.call_args_list[1].kwargs
        self.assertEqual(fields["job_id"], "drive-1")
        self.assertEqual(fields["transcript_id"], "transcript-1")
        self.assertEqual(fields["started_at_utc"], "2026-09-17T10:00:00+00:00")
        self.assertEqual(fields["elapsed_seconds"], 2.345)

    def test_failure_logs_duration_and_reraises_original_error(self):
        with tempfile.TemporaryDirectory() as directory, patch(
            "stream_quality.pipeline.time.monotonic", side_effect=[20.0, 21.25]
        ), patch(
            "stream_quality.pipeline.utc_now", return_value="2026-09-17T11:00:00+00:00"
        ), patch("stream_quality.pipeline.log_event") as log:
            with self.assertRaisesRegex(RuntimeError, "broken"):
                with pipeline_operation(
                    Path(directory), "stage", "reports", job_id="drive-2"
                ):
                    raise RuntimeError("broken")

        self.assertEqual(log.call_count, 2)
        self.assertEqual(log.call_args_list[1].args[1], "pipeline_stage_failed")
        fields = log.call_args_list[1].kwargs
        self.assertEqual(fields["elapsed_seconds"], 1.25)
        self.assertEqual(fields["error"], "RuntimeError: broken")


if __name__ == "__main__":
    unittest.main()
