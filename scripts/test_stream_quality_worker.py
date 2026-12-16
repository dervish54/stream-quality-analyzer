import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from stream_quality.config import StreamQualityConfig
from stream_quality.agy_accounts import AGYQuotaExceeded
from stream_quality.job_store import FileJobStore, utc_now
from stream_quality.telegram import TelegramDeliveryError, TelegramDeliveryUncertain
from stream_quality.worker import (
    JobDeadlineExceeded,
    StreamQualityWorker,
    _diagnostic_notice,
    _global_timeout_message,
    _log_deadline_stage_failure,
)

from scripts.test_stream_quality_config import valid_config


def base_job(root: Path, job_id="drive-worker"):
    return {
        "job_id": job_id,
        "state": "queued",
        "stage": "duration_probe",
        "created_at_utc": utc_now(),
        "created_at_epoch": 1,
        "next_attempt_at_epoch": 0,
        "global_deadline_at_epoch": 910000003,
        "drive": {
            "drive_file_id": "file-worker",
            "file_name": "stream.mp4",
            "folder_id": "folder-a",
            "folder_name": "Folder A",
            "drive_file_url": "https://drive.google.com/file/d/file-worker/view",
        },
        "config_snapshot": valid_config(),
        "stage_attempts": {},
        "delivery": {"message_ids": [], "document_message_id": None, "state": "not_started"},
        "output_dir": None,
        "last_error": None,
        "partial": False,
    }


class StreamQualityWorkerTests(unittest.TestCase):
    def test_timeout_message_uses_configured_processing_budget(self):
        job = base_job(Path("."))
        job["config_snapshot"]["global_timeout_seconds"] = 75 * 60

        self.assertEqual(
            _global_timeout_message(job),
            "Global job timeout exceeded after 75 minutes",
        )

    def test_diagnostic_uses_canonical_streamer_name(self):
        job = base_job(Path("."))
        job["drive"].update({
            "folder_id": "demo_folder_02",
            "folder_name": "Live Microsoft tiktok",
        })
        rendered = _diagnostic_notice(job, "broken", "retry")

        self.assertIn("Стример: Microsoft Live", rendered)
        self.assertNotIn("Папка:", rendered)

    def test_forced_deadline_closes_active_stage_timing(self):
        job = base_job(Path("."))
        job.update({
            "stage": "cta_events_and_metrics",
            "last_stage_started_at_utc": "2026-09-17T10:00:00+00:00",
            "last_stage_started_at_epoch": 100.0,
        })

        with patch("stream_quality.worker.time.time", return_value=145.25), patch(
            "stream_quality.worker.log_event"
        ) as log:
            _log_deadline_stage_failure(Path("runtime"), job, "deadline")

        log.assert_called_once_with(
            Path("runtime"),
            "pipeline_stage_failed",
            stage="cta_events_and_metrics",
            job_id="drive-worker",
            started_at_utc="2026-09-17T10:00:00+00:00",
            elapsed_seconds=45.25,
            error="deadline",
            failure_source="worker_deadline",
        )

    def setUp(self):
        # Worker scenarios use the production Telegram helpers.  Keep the
        # suite hermetic even when an assertion does not inspect delivery.
        self._telegram_patches = [
            patch("stream_quality.worker.send_message", return_value=1),
            patch("stream_quality.worker.send_rich_message", return_value=1),
            patch("stream_quality.worker.send_document", return_value=1),
        ]
        for mocked in self._telegram_patches:
            mocked.start()

    def tearDown(self):
        for mocked in reversed(self._telegram_patches):
            mocked.stop()

    def test_empty_ingest_output_dir_is_not_current_working_directory(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            job = base_job(root)
            state_path = root / "work" / "ingest" / "file-worker" / "state.json"
            state_path.parent.mkdir(parents=True)
            state_path.write_text(json.dumps({"output_dir": ""}), encoding="utf-8")

            from stream_quality.worker import _existing_output_dir

            self.assertIsNone(_existing_output_dir(root, job))

    def test_out_of_range_video_is_skipped_without_telegram(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            store = FileJobStore(root)
            job = base_job(root)
            job["processing_started_at_epoch"] = None
            job["global_deadline_at_epoch"] = None
            store.create(job)
            job = store.claim()
            worker = StreamQualityWorker(root, root / "config.json")
            with patch.object(StreamQualityWorker, "_run_duration_with_deadline", return_value=10 * 60), patch("stream_quality.worker.send_message") as send:
                worker.process(job)
            state, persisted = store.read("drive-worker")
            self.assertEqual(state, "skipped")
            self.assertIsInstance(persisted["processing_started_at_epoch"], float)
            self.assertGreater(persisted["global_deadline_at_epoch"], persisted["processing_started_at_epoch"])
            send.assert_not_called()

    def test_full_report_delivers_messages_and_document_then_cleans_artifacts(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            store = FileJobStore(root)
            job = base_job(root)
            job["stage"] = "delivery"
            output = root / "outputs" / "transcript-1"
            output.mkdir(parents=True)
            (output / "manager_report.json").write_text(json.dumps({"rich_html": "<details><summary>Report</summary><p>All good</p></details>"}), encoding="utf-8")
            (output / "unified_report.xlsx").write_bytes(b"xlsx")
            job["output_dir"] = str(output)
            store.create(job)
            claimed = store.claim()
            worker = StreamQualityWorker(root, root / "config.json")
            with patch("stream_quality.worker.send_rich_message", return_value=10) as send, patch("stream_quality.worker.send_document", return_value=11) as document:
                worker.process(claimed)
            state, persisted = store.read("drive-worker")
            self.assertEqual(state, "queued")
            self.assertEqual(persisted["stage"], "delivery_copy")
            self.assertFalse(output.exists())
            send.assert_called_once()
            document.assert_called_once()

    def test_private_copy_reuses_bundle_without_rebuilding_or_resending_primary(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            store = FileJobStore(root)
            job = base_job(root)
            job["stage"] = "delivery"
            output = root / "outputs" / "transcript-1"
            output.mkdir(parents=True)
            (output / "manager_report.json").write_text(json.dumps({"rich_html": "<p>All good</p>"}), encoding="utf-8")
            (output / "unified_report.xlsx").write_bytes(b"xlsx")
            job["output_dir"] = str(output)
            store.create(job)
            worker = StreamQualityWorker(root, root / "config.json")
            with patch("stream_quality.worker.send_rich_message", side_effect=[10, 20]) as rich, patch("stream_quality.worker.send_document", side_effect=[11, 21]):
                worker.process(store.claim())
                state, queued = store.read("drive-worker")
                self.assertEqual((state, queued["stage"]), ("queued", "delivery_copy"))
                worker.process(store.claim())
            self.assertEqual(store.read("drive-worker")[0], "completed")
            self.assertEqual(rich.call_count, 2)
            self.assertEqual(rich.call_args_list[0].args[0], -910000004)
            self.assertEqual(rich.call_args_list[1].args[0], 910000002)

    def test_pipeline_failure_retries_the_stage_recorded_by_the_child(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            store = FileJobStore(root)
            store.create(base_job(root))
            claimed = store.claim()
            worker = StreamQualityWorker(root, root / "config.json")

            def fail_after_reports(job, _config):
                worker._set_stage(job, "reports")
                raise RuntimeError("report generation failed")

            with patch.object(StreamQualityWorker, "_run_duration_with_deadline", return_value=60 * 60), patch.object(StreamQualityWorker, "_run_pipeline_with_deadline", side_effect=fail_after_reports), patch("stream_quality.worker.send_message", return_value=99):
                worker.process(claimed)
            state, persisted = store.read("drive-worker")
            self.assertEqual(state, "queued")
            self.assertEqual(persisted["stage"], "reports")
            self.assertEqual(persisted["stage_attempts"], {"reports": 1})

    def test_exhausted_stage_retries_get_one_fresh_processing_window(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            store = FileJobStore(root)
            job = base_job(root)
            job.update({
                "stage": "reports",
                "stage_attempts": {"reports": 2},
                "processing_started_at_epoch": 100,
                "global_deadline_at_epoch": 200,
                "delivery": {"messages": [{"state": "confirmed", "message_id": 77}]},
            })
            store.create(job)
            worker = StreamQualityWorker(root, root / "config.json")
            worker._queue_retry(store.claim(), "report generation failed")

            state, queued = store.read("drive-worker")
            self.assertEqual(state, "queued")
            self.assertEqual(queued["stage"], "reports")
            self.assertEqual(queued["final_retry_count"], 1)
            self.assertIsNone(queued["processing_started_at_epoch"])
            self.assertIsNone(queued["global_deadline_at_epoch"])
            self.assertEqual(queued["delivery"]["messages"][0]["message_id"], 77)

    def test_consumed_final_retry_becomes_terminal_after_stage_exhaustion(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            store = FileJobStore(root)
            job = base_job(root)
            job.update({
                "stage": "reports",
                "stage_attempts": {"reports": 2},
                "final_retry_count": 1,
            })
            store.create(job)
            worker = StreamQualityWorker(root, root / "config.json")
            worker._queue_retry(store.claim(), "report generation failed again")

            state, failed = store.read("drive-worker")
            self.assertEqual(state, "failed")
            self.assertEqual(failed["final_retry_count"], 1)
            self.assertEqual(failed["failure_stage"], "reports")

    def test_deadline_uses_one_final_retry_before_partial_delivery(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            store = FileJobStore(root)
            job = base_job(root)
            job.update({
                "stage": "cta_events_and_metrics",
                "processing_started_at_epoch": 100,
                "global_deadline_at_epoch": 200,
            })
            store.create(job)
            worker = StreamQualityWorker(root, root / "config.json")
            with patch.object(
                StreamQualityWorker, "_run_duration_with_deadline", return_value=60 * 60,
            ), patch.object(
                StreamQualityWorker, "_run_pipeline_with_deadline", side_effect=JobDeadlineExceeded("deadline"),
            ):
                worker.process(store.claim())

            state, queued = store.read("drive-worker")
            self.assertEqual(state, "queued")
            self.assertEqual(queued["stage"], "cta_events_and_metrics")
            self.assertEqual(queued["final_retry_count"], 1)
            self.assertIsNone(queued["global_deadline_at_epoch"])
    def test_expired_deadline_gets_one_final_retry_without_running_pipeline(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            store = FileJobStore(root)
            job = base_job(root)
            job["processing_started_at_epoch"] = 1
            job["global_deadline_at_epoch"] = 0
            store.create(job)
            claimed = store.claim()
            worker = StreamQualityWorker(root, root / "config.json")
            with patch.object(StreamQualityWorker, "_run_pipeline_with_deadline") as run:
                worker.process(claimed)
            state, queued = store.read("drive-worker")
            self.assertEqual(state, "queued")
            self.assertEqual(queued["final_retry_count"], 1)
            self.assertIsNone(queued["global_deadline_at_epoch"])
            run.assert_not_called()

    def test_in_progress_delivery_after_restart_requires_attention_without_resend(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            store = FileJobStore(root)
            job = base_job(root)
            job["stage"] = "delivery"
            job["delivery"] = {
                "messages": [{"index": 0, "state": "sending", "message_id": None}],
                "document": {"state": "not_started", "message_id": None},
            }
            output = root / "outputs" / "transcript-1"
            output.mkdir(parents=True)
            (output / "manager_report.json").write_text(json.dumps({"rich_html": "<p>All good</p>"}), encoding="utf-8")
            (output / "unified_report.xlsx").write_bytes(b"xlsx")
            job["output_dir"] = str(output)
            store.create(job)
            claimed = store.claim()
            worker = StreamQualityWorker(root, root / "config.json")
            with patch("stream_quality.worker.send_message", return_value=55) as send:
                worker.process(claimed)
            state, persisted = store.read("drive-worker")
            self.assertEqual(state, "attention_required")
            self.assertEqual(persisted["terminal_reason"], "telegram_primary_delivery_uncertain")
            send.assert_not_called()

    def test_known_delivery_error_retries_without_retaining_sending_state(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            store = FileJobStore(root)
            job = base_job(root)
            job["stage"] = "delivery"
            output = root / "outputs" / "transcript-1"
            output.mkdir(parents=True)
            (output / "manager_report.json").write_text(json.dumps({"rich_html": "<p>All good</p>"}), encoding="utf-8")
            (output / "unified_report.xlsx").write_bytes(b"xlsx")
            job["output_dir"] = str(output)
            store.create(job)
            claimed = store.claim()
            worker = StreamQualityWorker(root, root / "config.json")
            with patch("stream_quality.worker.send_rich_message", side_effect=TelegramDeliveryError("known failure")), patch("stream_quality.worker.send_message", return_value=99):
                worker.process(claimed)
            state, persisted = store.read("drive-worker")
            self.assertEqual(state, "queued")
            self.assertEqual(persisted["stage"], "delivery_primary")

    def test_cleanup_retry_does_not_resend_confirmed_report(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            store = FileJobStore(root)
            job = base_job(root)
            job["stage"] = "delivery"
            output = root / "outputs" / "transcript-1"
            output.mkdir(parents=True)
            (output / "manager_report.json").write_text(json.dumps({"rich_html": "<p>All good</p>"}), encoding="utf-8")
            (output / "unified_report.xlsx").write_bytes(b"xlsx")
            job["output_dir"] = str(output)
            store.create(job)
            claimed = store.claim()
            worker = StreamQualityWorker(root, root / "config.json")
            with patch("stream_quality.worker.send_rich_message", return_value=10) as send, patch("stream_quality.worker.send_document", return_value=11), patch.object(StreamQualityWorker, "_cleanup", side_effect=RuntimeError("disk busy")):
                worker.process(claimed)
            state, persisted = store.read("drive-worker")
            self.assertEqual(state, "queued")
            self.assertEqual(persisted["stage"], "cleanup_primary")
            self.assertEqual(send.call_count, 1)

    def test_uncertain_fireflies_submission_preserves_controlled_copy_for_attention(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            store = FileJobStore(root)
            job = base_job(root)
            job.update({
                "stage": "cleanup",
                "outcome_state": "failed",
                "delivery": {"state": "confirmed", "messages": [], "document": {"state": "not_started", "message_id": None}},
            })
            state_path = root / "work" / "ingest" / "file-worker" / "state.json"
            state_path.parent.mkdir(parents=True)
            local_video = state_path.parent / "source.mp4"
            local_video.write_bytes(b"video")
            state_path.write_text(json.dumps({
                "status": "locating_transcript",
                "controlled_drive_copy": {"file_id": "temporary-copy", "url": "https://example.test"},
            }), encoding="utf-8")
            store.create(job)
            claimed = store.claim()
            worker = StreamQualityWorker(root, root / "config.json")
            with patch("stream_quality.worker.cleanup_controlled_copy") as cleanup:
                worker.process(claimed)
            state, persisted = store.read("drive-worker")
            self.assertEqual(state, "queued")
            self.assertEqual(persisted["stage"], "cleanup")
            self.assertTrue(state_path.exists())
            self.assertFalse(local_video.exists())
            cleanup.assert_not_called()

    def test_consumed_final_retry_deadline_delivers_partial_without_pipeline(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            store = FileJobStore(root)
            job = base_job(root)
            job["processing_started_at_epoch"] = 1
            job["global_deadline_at_epoch"] = 0
            job["final_retry_count"] = 1
            output = root / "outputs" / "transcript-1"
            output.mkdir(parents=True)
            (output / "manager_report.json").write_text(json.dumps({"rich_html": "<p>Partial</p>"}), encoding="utf-8")
            job["output_dir"] = str(output)
            store.create(job)
            claimed = store.claim()
            worker = StreamQualityWorker(root, root / "config.json")
            with patch("stream_quality.worker.send_message", return_value=99) as send, patch.object(StreamQualityWorker, "_run_pipeline_with_deadline") as run:
                worker.process(claimed)
            self.assertEqual(store.read("drive-worker")[0], "failed")
            send.assert_called_once()
            run.assert_not_called()

    def test_processing_deadline_starts_when_worker_claims_not_when_scanner_enqueues(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            store = FileJobStore(root)
            job = base_job(root)
            job["created_at_epoch"] = 1
            job["processing_started_at_epoch"] = None
            job["global_deadline_at_epoch"] = None
            store.create(job)
            claimed = store.claim()
            worker = StreamQualityWorker(root, root / "config.json")
            config = StreamQualityConfig(root / "config.json", valid_config())

            with patch("stream_quality.worker.time.time", return_value=1_000):
                started = worker._ensure_processing_window(claimed, config)

            self.assertEqual(started["processing_started_at_epoch"], 1_000)
            self.assertEqual(started["global_deadline_at_epoch"], 6_400)
            self.assertEqual(store.read("drive-worker")[1]["global_deadline_at_epoch"], 6_400)

    def test_quota_requeues_without_spending_retry_and_pauses_deadline(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            store = FileJobStore(root)
            job = base_job(root)
            import time
            job["processing_started_at_epoch"] = time.time()
            job["global_deadline_at_epoch"] = time.time() + 3_600
            store.create(job)
            worker = StreamQualityWorker(root, root / "config.json")
            retry_at = time.time() + 3_600
            quota = AGYQuotaExceeded("secondary", "Individual quota reached", retry_at, 3_600)
            with patch.object(StreamQualityWorker, "_run_duration_with_deadline", return_value=60 * 60), patch.object(StreamQualityWorker, "_run_pipeline_with_deadline", side_effect=quota), patch("stream_quality.worker.send_message", return_value=33):
                worker.process(store.claim())
            state, queued = store.read("drive-worker")
            self.assertEqual(state, "queued")
            self.assertEqual(queued["stage_attempts"], {})
            self.assertEqual(queued["quota_events"], 1)
            self.assertEqual(queued["next_attempt_at_epoch"], retry_at)

    def test_legacy_queued_job_gets_fresh_processing_window_on_first_claim(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            store = FileJobStore(root)
            job = base_job(root)
            job["created_at_epoch"] = 1
            job.pop("processing_started_at_epoch", None)
            job["global_deadline_at_epoch"] = 2
            store.create(job)
            claimed = store.claim()
            worker = StreamQualityWorker(root, root / "config.json")
            config = StreamQualityConfig(root / "config.json", valid_config())

            with patch("stream_quality.worker.time.time", return_value=1_000):
                started = worker._ensure_processing_window(claimed, config)

            self.assertEqual(started["processing_started_at_epoch"], 1_000)
            self.assertEqual(started["global_deadline_at_epoch"], 6_400)

    def test_final_retry_adopts_current_timeout_before_starting_window(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            config_path = root / "config.json"
            current = valid_config()
            current["global_timeout_seconds"] = 90 * 60
            config_path.write_text(json.dumps(current), encoding="utf-8")
            store = FileJobStore(root)
            job = base_job(root)
            job["config_snapshot"]["global_timeout_seconds"] = 75 * 60
            job.update({
                "final_retry_count": 1,
                "processing_started_at_epoch": None,
                "global_deadline_at_epoch": None,
            })
            store.create(job)
            claimed = store.claim()
            worker = StreamQualityWorker(root, config_path)

            with patch("stream_quality.worker.time.time", return_value=1_000):
                refreshed = worker._refresh_final_retry_timeout(claimed)
                started = worker._ensure_processing_window(
                    refreshed, worker._config_for_job(refreshed),
                )

            self.assertEqual(started["config_snapshot"]["global_timeout_seconds"], 90 * 60)
            self.assertEqual(started["global_deadline_at_epoch"], 6_400)

    def test_legacy_job_snapshot_is_migrated_before_processing(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            config_path = root / "config.json"
            config_path.write_text(json.dumps(valid_config()), encoding="utf-8")
            store = FileJobStore(root)
            job = base_job(root)
            job["config_snapshot"].pop("error_destination_chat_id")
            job["config_snapshot"].pop("report_copy_chat_ids")
            job["config_snapshot"].pop("agy_accounts")
            job["config_snapshot"]["schema_version"] = 1
            store.create(job)
            worker = StreamQualityWorker(root, config_path)
            with patch.object(StreamQualityWorker, "_run_duration_with_deadline", return_value=10 * 60):
                worker.process(store.claim())
            state, persisted = store.read("drive-worker")
            self.assertEqual(state, "skipped")
            self.assertEqual(persisted["config_snapshot"]["schema_version"], 2)
            self.assertEqual(persisted["config_snapshot"]["error_destination_chat_id"], 910000002)


if __name__ == "__main__":
    unittest.main()
