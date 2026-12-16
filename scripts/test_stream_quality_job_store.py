import tempfile
import time
import unittest
from pathlib import Path

from stream_quality.job_store import FileJobStore, utc_now


def job(job_id="drive-a"):
    return {
        "job_id": job_id,
        "state": "queued",
        "created_at_utc": utc_now(),
        "next_attempt_at_epoch": 0,
    }


class StreamQualityJobStoreTests(unittest.TestCase):
    def test_deduplicates_and_claims_atomically(self):
        with tempfile.TemporaryDirectory() as directory:
            store = FileJobStore(Path(directory))
            self.assertTrue(store.create(job()))
            self.assertFalse(store.create(job()))
            claimed = store.claim()
            self.assertEqual(claimed["job_id"], "drive-a")
            self.assertEqual(store.read("drive-a")[0], "running")

    def test_recovery_returns_running_job_to_queue(self):
        with tempfile.TemporaryDirectory() as directory:
            store = FileJobStore(Path(directory))
            store.create(job())
            store.claim()
            self.assertEqual(store.recover_running(), ["drive-a"])
            self.assertEqual(store.read("drive-a")[0], "queued")

    def test_future_job_is_not_claimed(self):
        with tempfile.TemporaryDirectory() as directory:
            store = FileJobStore(Path(directory))
            value = job()
            value["next_attempt_at_epoch"] = 9999999999
            store.create(value)
            self.assertIsNone(store.claim())

    def test_claims_ready_jobs_by_oldest_drive_created_time(self):
        with tempfile.TemporaryDirectory() as directory:
            store = FileJobStore(Path(directory))
            newest = job("drive-newest")
            newest.update({
                "created_at_utc": "2026-09-18T10:00:00+00:00",
                "drive": {"created_time": "2026-09-18T09:00:00Z"},
            })
            oldest = job("drive-oldest")
            oldest.update({
                "created_at_utc": "2026-09-18T10:00:02+00:00",
                "drive": {"created_time": "2026-09-16T09:00:00Z"},
            })
            middle = job("drive-middle")
            middle.update({
                "created_at_utc": "2026-09-18T10:00:01+00:00",
                "drive": {"created_time": "2026-09-17T09:00:00Z"},
            })
            for value in (newest, oldest, middle):
                store.create(value)

            claimed = [store.claim()["job_id"] for _ in range(3)]

            self.assertEqual(claimed, ["drive-oldest", "drive-middle", "drive-newest"])

    def test_future_oldest_job_does_not_block_ready_newer_job(self):
        with tempfile.TemporaryDirectory() as directory:
            store = FileJobStore(Path(directory))
            blocked = job("drive-blocked-oldest")
            blocked.update({
                "next_attempt_at_epoch": time.time() + 3600,
                "drive": {"created_time": "2026-09-01T09:00:00Z"},
            })
            ready = job("drive-ready-newer")
            ready["drive"] = {"created_time": "2026-09-02T09:00:00Z"}
            store.create(blocked)
            store.create(ready)

            self.assertEqual(store.claim()["job_id"], "drive-ready-newer")

    def test_legacy_jobs_fall_back_to_queue_time_with_stable_job_id_tiebreak(self):
        with tempfile.TemporaryDirectory() as directory:
            store = FileJobStore(Path(directory))
            later = job("drive-b")
            later["created_at_utc"] = "2026-09-18T10:00:00+00:00"
            earlier_id = job("drive-a")
            earlier_id["created_at_utc"] = "2026-09-18T10:00:00+00:00"
            store.create(later)
            store.create(earlier_id)

            self.assertEqual(store.claim()["job_id"], "drive-a")

    def test_corrupt_queued_job_is_quarantined_without_blocking_claim(self):
        with tempfile.TemporaryDirectory() as directory:
            store = FileJobStore(Path(directory))
            broken = store.jobs_root / "queued" / "drive-broken"
            broken.mkdir()
            (broken / "job.json").write_text("{", encoding="utf-8")
            self.assertIsNone(store.claim())
            state, value = store.read("drive-broken")
            self.assertEqual(state, "attention_required")
            self.assertEqual(value["terminal_reason"], "corrupt_job_file")

    def test_corrupt_running_job_is_quarantined_during_recovery(self):
        with tempfile.TemporaryDirectory() as directory:
            store = FileJobStore(Path(directory))
            broken = store.jobs_root / "running" / "drive-broken"
            broken.mkdir()
            (broken / "job.json").write_text("{", encoding="utf-8")
            self.assertEqual(store.recover_running(), [])
            state, value = store.read("drive-broken")
            self.assertEqual(state, "attention_required")
            self.assertEqual(value["terminal_reason"], "corrupt_job_file")


if __name__ == "__main__":
    unittest.main()
