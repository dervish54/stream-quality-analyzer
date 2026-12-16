import json
import os
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace

from stream_quality.config import StreamQualityConfig, validate_config
from stream_quality.job_store import FileJobStore, atomic_write_json
from stream_quality.retention import RetentionManager

from scripts.test_stream_quality_config import valid_config


NOW = 2_000_000_000.0


def config_with(**retention):
    raw = valid_config()
    raw["retention"] = {
        "enabled": True,
        "minimum_free_mb": 0,
        "target_free_mb": 0,
        "minimum_delete_age_minutes": 15,
        "queued_media_hours": 6,
        "rules": {},
        **retention,
    }
    return StreamQualityConfig(Path("config"), validate_config(raw))


def usage(free=10_000_000_000):
    return SimpleNamespace(total=20_000_000_000, used=10_000_000_000, free=free)


def write_file(path, size, age_seconds):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(b"x" * size)
    timestamp = NOW - age_seconds
    os.utime(path, (timestamp, timestamp))
    return path


def job(job_id, file_id, *, output_dir=None, next_attempt=0):
    return {
        "schema_version": 1,
        "job_id": job_id,
        "state": "queued",
        "stage": "pipeline",
        "created_at_utc": "2033-05-18T03:00:00+00:00",
        "updated_at_utc": "2033-05-18T03:00:00+00:00",
        "retry_scheduled_at_utc": "2033-05-18T03:00:00+00:00",
        "next_attempt_at_epoch": next_attempt,
        "drive": {"drive_file_id": file_id, "file_name": f"{file_id}.mp4"},
        "output_dir": str(output_dir) if output_dir else None,
    }


class StreamQualityRetentionTests(unittest.TestCase):
    def test_expired_output_media_is_planned_and_applied(self):
        with tempfile.TemporaryDirectory() as directory:
            repository = Path(directory)
            runtime = repository / "runtime" / "stream_quality"
            video = write_file(runtime / "outputs" / "tr-old" / "source" / "video.mp4", 100, 7200)
            manager = RetentionManager(runtime, repository, config_with(), now=NOW, disk_usage=lambda _path: usage())

            plan = manager.plan()
            action = next(item for item in plan["actions"] if item["path"] == str(video))
            self.assertEqual(action["reason"], "expired")
            result = manager.apply()
            self.assertEqual(result["deleted_files"], 1)
            self.assertFalse(video.exists())

    def test_running_job_protects_work_and_output(self):
        with tempfile.TemporaryDirectory() as directory:
            repository = Path(directory)
            runtime = repository / "runtime" / "stream_quality"
            store = FileJobStore(runtime)
            output = runtime / "outputs" / "tr-active"
            video = write_file(output / "source" / "video.mp4", 100, 86400)
            active = job("drive-active", "active", output_dir=output)
            active["state"] = "running"
            path = store._state_path("running", active["job_id"])
            atomic_write_json(path / "job.json", active)
            manager = RetentionManager(runtime, repository, config_with(), now=NOW, disk_usage=lambda _path: usage())

            self.assertNotIn(str(video), {item["path"] for item in manager.plan()["actions"]})

    def test_running_job_protects_empty_output_subdirectories(self):
        with tempfile.TemporaryDirectory() as directory:
            repository = Path(directory)
            runtime = repository / "runtime" / "stream_quality"
            store = FileJobStore(runtime)
            output = runtime / "outputs" / "tr-active"
            call_dir = output / "ai" / "interaction_annotation" / "batch_014"
            call_dir.mkdir(parents=True)
            active = job("drive-active", "active", output_dir=output)
            active["state"] = "running"
            path = store._state_path("running", active["job_id"])
            atomic_write_json(path / "job.json", active)
            manager = RetentionManager(runtime, repository, config_with(), now=NOW, disk_usage=lambda _path: usage())

            manager.apply()

            self.assertTrue(call_dir.is_dir())

    def test_category_limit_removes_oldest_nonexpired_file(self):
        with tempfile.TemporaryDirectory() as directory:
            repository = Path(directory)
            runtime = repository / "runtime" / "stream_quality"
            older = write_file(runtime / "cache" / "fireflies_transcripts" / "older.json", 800, 1800)
            newer = write_file(runtime / "cache" / "fireflies_transcripts" / "newer.json", 800, 1200)
            config = config_with(rules={"fireflies_cache": {"max_age_hours": 100, "max_mb": 0.001}})
            manager = RetentionManager(runtime, repository, config, now=NOW, disk_usage=lambda _path: usage())

            actions = manager.plan()["actions"]
            self.assertEqual([item["path"] for item in actions], [str(older)])
            self.assertEqual(actions[0]["reason"], "category_limit")
            self.assertTrue(newer.exists())

    def test_disk_pressure_removes_nonexpired_unprotected_file(self):
        with tempfile.TemporaryDirectory() as directory:
            repository = Path(directory)
            runtime = repository / "runtime" / "stream_quality"
            cached = write_file(runtime / "cache" / "fireflies_transcripts" / "recent.json", 1000, 1800)
            config = config_with(
                minimum_free_mb=1,
                target_free_mb=2,
                rules={"fireflies_cache": {"max_age_hours": 100, "max_mb": 100}},
            )
            manager = RetentionManager(runtime, repository, config, now=NOW, disk_usage=lambda _path: usage(0))

            action = next(item for item in manager.plan()["actions"] if item["path"] == str(cached))
            self.assertEqual(action["reason"], "disk_pressure")

    def test_only_nearest_queued_retry_keeps_local_media(self):
        with tempfile.TemporaryDirectory() as directory:
            repository = Path(directory)
            runtime = repository / "runtime" / "stream_quality"
            store = FileJobStore(runtime)
            first = job("drive-first", "first", next_attempt=NOW + 60)
            second = job("drive-second", "second", next_attempt=NOW + 120)
            first["updated_at_utc"] = first["retry_scheduled_at_utc"] = "2033-05-18T03:28:20+00:00"
            second["updated_at_utc"] = second["retry_scheduled_at_utc"] = "2033-05-18T03:28:20+00:00"
            self.assertTrue(store.create(first))
            self.assertTrue(store.create(second))
            first_video = write_file(runtime / "work" / "ingest" / "first" / "source.mp4", 800, 1800)
            second_video = write_file(runtime / "work" / "ingest" / "second" / "source.mp4", 800, 1800)
            config = config_with(rules={"work_media": {"max_age_hours": 100, "max_mb": 0}})
            manager = RetentionManager(runtime, repository, config, now=NOW, disk_usage=lambda _path: usage())

            paths = {item["path"] for item in manager.plan()["actions"]}
            self.assertNotIn(str(first_video), paths)
            self.assertIn(str(second_video), paths)

    def test_jobs_lock_is_never_a_retention_candidate(self):
        with tempfile.TemporaryDirectory() as directory:
            repository = Path(directory)
            runtime = repository / "runtime" / "stream_quality"
            lock = write_file(runtime / ".jobs.lock", 0, 86400)
            manager = RetentionManager(runtime, repository, config_with(), now=NOW, disk_usage=lambda _path: usage())

            self.assertNotIn(str(lock), {item["path"] for item in manager.plan()["actions"]})

    def test_empty_job_state_directories_survive_cleanup(self):
        with tempfile.TemporaryDirectory() as directory:
            repository = Path(directory)
            runtime = repository / "runtime" / "stream_quality"
            store = FileJobStore(runtime)
            temporary = write_file(runtime / ".old.tmp", 100, 86400)
            manager = RetentionManager(runtime, repository, config_with(), now=NOW, disk_usage=lambda _path: usage())

            manager.apply()
            self.assertFalse(temporary.exists())
            self.assertTrue((store.jobs_root / "queued").is_dir())
            self.assertTrue((store.jobs_root / "running").is_dir())

    def test_claim_recreates_an_externally_missing_queue_directory(self):
        with tempfile.TemporaryDirectory() as directory:
            store = FileJobStore(Path(directory) / "runtime" / "stream_quality")
            (store.jobs_root / "queued").rmdir()

            self.assertIsNone(store.claim())
            self.assertTrue((store.jobs_root / "queued").is_dir())

    def test_newest_log_in_each_directory_is_protected(self):
        with tempfile.TemporaryDirectory() as directory:
            repository = Path(directory)
            runtime = repository / "runtime" / "stream_quality"
            older = write_file(runtime / "logs" / "daemon" / "older.jsonl", 100, 86400 * 30)
            newer = write_file(runtime / "logs" / "daemon" / "current.jsonl", 100, 86400 * 20)
            manager = RetentionManager(runtime, repository, config_with(), now=NOW, disk_usage=lambda _path: usage())

            paths = {item["path"] for item in manager.plan()["actions"]}
            self.assertIn(str(older), paths)
            self.assertNotIn(str(newer), paths)

    def test_minimum_age_blocks_fresh_file_even_when_category_is_over_limit(self):
        with tempfile.TemporaryDirectory() as directory:
            repository = Path(directory)
            runtime = repository / "runtime" / "stream_quality"
            fresh = write_file(runtime / "outputs" / "fresh" / "source" / "video.mp4", 2000, 60)
            config = config_with(rules={"output_media": {"max_age_hours": 0, "max_mb": 0}})
            manager = RetentionManager(runtime, repository, config, now=NOW, disk_usage=lambda _path: usage())

            self.assertNotIn(str(fresh), {item["path"] for item in manager.plan()["actions"]})

    def test_apply_skips_file_changed_after_plan(self):
        with tempfile.TemporaryDirectory() as directory:
            repository = Path(directory)
            runtime = repository / "runtime" / "stream_quality"
            path = write_file(runtime / "outputs" / "old" / "report.json", 100, 86400 * 30)
            manager = RetentionManager(runtime, repository, config_with(), now=NOW, disk_usage=lambda _path: usage())
            stale_plan = manager.plan()
            path.write_bytes(b"changed")
            manager.plan = lambda: stale_plan

            result = manager.apply()
            self.assertTrue(path.exists())
            self.assertEqual(result["skipped"][0]["skip_reason"], "changed_since_plan")


if __name__ == "__main__":
    unittest.main()
