import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from stream_quality.ingest import (
    _load_cached_transcript,
    _store_cached_transcript,
    ingest,
)


def fireflies_transcript(transcript_id="tr-cache"):
    return {
        "id": transcript_id,
        "title": "stream-quality-file-cache-abcdef123456",
        "date": 1788000000000,
        "duration": 30,
        "transcript_url": "https://app.fireflies.ai/view/tr-cache",
        "sentences": [{
            "index": 0,
            "speaker_id": "speaker-1",
            "speaker_name": "Streamer",
            "text": "Hello",
            "raw_text": "Hello",
            "start_time": 0,
            "end_time": 1,
        }],
        "summary": {"gist": "A cached meeting"},
    }


class StreamQualityIngestCacheTests(unittest.TestCase):
    def test_cache_round_trip_is_keyed_by_drive_id_and_video_hash(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            raw = fireflies_transcript()
            path = _store_cached_transcript(root, "drive-1", "sha-1", raw)

            loaded = _load_cached_transcript(root, "drive-1", "sha-1")

            self.assertEqual(path, root / "cache" / "fireflies_transcripts" / "drive-1.json")
            self.assertIsNotNone(loaded)
            self.assertEqual(loaded[1].transcript_id, "tr-cache")

    def test_cache_miss_for_changed_video_hash(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            _store_cached_transcript(root, "drive-1", "old-sha", fireflies_transcript())

            self.assertIsNone(_load_cached_transcript(root, "drive-1", "new-sha"))

    def test_corrupt_cache_is_treated_as_a_miss(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            path = root / "cache" / "fireflies_transcripts" / "drive-1.json"
            path.parent.mkdir(parents=True)
            path.write_text("{broken", encoding="utf-8")

            self.assertIsNone(_load_cached_transcript(root, "drive-1", "sha-1"))

    def test_ingest_uses_cache_without_submitting_or_polling_fireflies(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            file_id = "drive-1"
            digest = "a" * 64
            raw = fireflies_transcript()
            _store_cached_transcript(root, file_id, digest, raw)

            def download(_url, destination):
                destination.parent.mkdir(parents=True, exist_ok=True)
                destination.write_bytes(b"video")
                return file_id, digest

            with patch("stream_quality.ingest.download_drive", side_effect=download), \
                 patch("stream_quality.ingest.submit_upload_audio") as submit, \
                 patch("stream_quality.ingest.wait_for_transcript") as wait:
                transcript, video, state = ingest(
                    f"https://drive.google.com/file/d/{file_id}/view",
                    root,
                )

            self.assertEqual(transcript.transcript_id, "tr-cache")
            self.assertTrue(video.exists())
            self.assertEqual(state["transcript_source"], "fireflies_cache")
            submit.assert_not_called()
            wait.assert_not_called()

    def test_ingest_restores_missing_video_while_reusing_cached_transcript(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            file_id = "drive-restore"
            digest = "c" * 64
            _store_cached_transcript(root, file_id, digest, fireflies_transcript("tr-restore"))
            download_calls = []

            def download(_url, destination):
                download_calls.append(destination)
                destination.parent.mkdir(parents=True, exist_ok=True)
                destination.write_bytes(b"video")
                return file_id, digest

            with patch("stream_quality.ingest.download_drive", side_effect=download), \
                 patch("stream_quality.ingest.submit_upload_audio") as submit, \
                 patch("stream_quality.ingest.wait_for_transcript") as wait:
                _transcript, video, _state = ingest(
                    f"https://drive.google.com/file/d/{file_id}/view", root,
                )
                video.unlink()
                transcript, restored_video, state = ingest(
                    f"https://drive.google.com/file/d/{file_id}/view", root,
                )

            self.assertEqual(transcript.transcript_id, "tr-restore")
            self.assertTrue(restored_video.exists())
            self.assertEqual(len(download_calls), 2)
            self.assertEqual(state["transcript_source"], "fireflies_cache")
            submit.assert_not_called()
            wait.assert_not_called()

    def test_ingest_cache_entry_is_written_after_fireflies_success(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            file_id = "drive-2"
            digest = "b" * 64
            raw = fireflies_transcript("tr-api")

            def download(_url, destination):
                destination.parent.mkdir(parents=True, exist_ok=True)
                destination.write_bytes(b"video")
                return file_id, digest

            with patch("stream_quality.ingest.download_drive", side_effect=download), \
                 patch("stream_quality.ingest.upload_controlled_drive_copy", return_value={
                     "file_id": "temporary-copy", "url": "https://example.test/download",
                 }), \
                 patch("stream_quality.ingest.verify_direct_media_url"), \
                 patch("stream_quality.ingest.submit_upload_audio", return_value={"success": True}), \
                 patch("stream_quality.ingest.wait_for_transcript", return_value=raw), \
                 patch("stream_quality.ingest.cleanup_controlled_copy", side_effect=lambda state: state):
                transcript, _video, state = ingest(
                    f"https://drive.google.com/file/d/{file_id}/view",
                    root,
                )

            cache = root / "cache" / "fireflies_transcripts" / f"{file_id}.json"
            self.assertTrue(cache.exists())
            self.assertEqual(json.loads(cache.read_text(encoding="utf-8"))["transcript_id"], "tr-api")
            self.assertEqual(transcript.transcript_id, "tr-api")
            self.assertEqual(state["transcript_source"], "fireflies_api")


if __name__ == "__main__":
    unittest.main()
