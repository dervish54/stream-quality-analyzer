import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from stream_quality.config import StreamQualityConfig
from stream_quality.job_store import FileJobStore
from stream_quality.scanner import backfill_since, initialize_snapshot, scan_once

from scripts.test_stream_quality_config import valid_config


def item(file_id, created, size=100):
    return {
        "drive_file_id": file_id,
        "file_name": f"{file_id}.mp4",
        "folder_id": "folder-a",
        "folder_name": "Folder A",
        "drive_file_url": f"https://drive.google.com/file/d/{file_id}/view",
        "created_time": created,
        "modified_time": created,
        "size": size,
        "duration_millis": 3_600_000,
    }


class StreamQualityScannerTests(unittest.TestCase):
    def test_snapshot_ignores_existing_and_waits_for_stable_new_file(self):
        config = StreamQualityConfig(Path("config"), valid_config())
        with tempfile.TemporaryDirectory() as directory, patch("stream_quality.scanner._list_files") as listed:
            root = Path(directory)
            listed.return_value = [item("old", "2026-01-01T00:00:00+00:00")]
            initialize_snapshot(root, config)
            listed.return_value = [
                item("old", "2026-01-01T00:00:00+00:00"),
                item("new", "2099-01-01T00:00:00+00:00", 120),
            ]
            self.assertEqual(scan_once(root, config)["created_jobs"], 0)
            self.assertEqual(scan_once(root, config)["created_jobs"], 1)
            self.assertIsNotNone(FileJobStore(root).read("drive-new"))

    def test_moved_old_file_does_not_become_new(self):
        config = StreamQualityConfig(Path("config"), valid_config())
        with tempfile.TemporaryDirectory() as directory, patch("stream_quality.scanner._list_files") as listed:
            root = Path(directory)
            listed.return_value = []
            initialize_snapshot(root, config)
            listed.return_value = [item("moved-old", "2020-01-01T00:00:00+00:00")]
            self.assertEqual(scan_once(root, config)["created_jobs"], 0)

    def test_processed_file_does_not_leave_a_permanent_observation(self):
        config = StreamQualityConfig(Path("config"), valid_config())
        with tempfile.TemporaryDirectory() as directory, patch("stream_quality.scanner._list_files") as listed:
            root = Path(directory)
            listed.return_value = []
            initialize_snapshot(root, config)
            discovered = item("new", "2099-01-01T00:00:00+00:00", 120)
            listed.return_value = [discovered]
            scan_once(root, config)
            scan_once(root, config)
            self.assertIsNotNone(FileJobStore(root).read("drive-new"))
            scan_once(root, config)
            state = __import__("json").loads((root / "scanner_state.json").read_text(encoding="utf-8"))
            self.assertNotIn("new", state["observations"])

    def test_backfill_previews_and_then_enqueues_recent_files_without_touching_baseline(self):
        config = StreamQualityConfig(Path("config"), valid_config())
        with tempfile.TemporaryDirectory() as directory, patch("stream_quality.scanner._list_files") as listed:
            root = Path(directory)
            recent = item("recent", "2026-09-01T12:00:00+00:00")
            old = item("old", "2026-08-30T12:00:00+00:00")
            listed.return_value = [old, recent]

            preview = backfill_since(root, config, since_epoch=1_788_260_400, apply=False)
            self.assertFalse(preview["applied"])
            self.assertEqual(preview["candidate_count"], 1)
            self.assertEqual(preview["candidates"][0]["job_id"], "drive-recent")
            self.assertIsNone(FileJobStore(root).read("drive-recent"))

            applied = backfill_since(root, config, since_epoch=1_788_260_400, apply=True)
            self.assertEqual(applied["enqueued_job_ids"], ["drive-recent"])
            state, job = FileJobStore(root).read("drive-recent")
            self.assertEqual(state, "queued")
            self.assertIn("backfill", job)

            again = backfill_since(root, config, since_epoch=1_788_260_400, apply=True)
            self.assertEqual(again["candidate_count"], 0)
            self.assertEqual(again["skipped_existing_jobs"], 1)


if __name__ == "__main__":
    unittest.main()
