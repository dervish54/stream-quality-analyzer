import json
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch

from PIL import Image

from stream_quality.core import Transcript, Utterance
from stream_quality.screenshots import upload_visual_cta_frames
from stream_quality.visual_cta import plan_visual_cta_tasks, run_visual_cta_search


class StreamQualityVisualCTATests(unittest.TestCase):
    def _transcript(self) -> Transcript:
        row = Utterance(
            "u0038", 38, 100.0, 120.0, "speaker",
            "clic al link en mi perfil y luego clic al link en mi perfil para abrir Telegram",
        )
        return Transcript("tr-1", "test", "", 0, "", [row])

    def _events(self, *, occurrence_index=None, legacy=False, resolved_fallback=False):
        anchor = {
            "selection_rank": 1,
            "row_id": "u0038",
            "quote_es": "clic al link en mi perfil",
            "related_elements": ["profile_link"],
        }
        if occurrence_index is not None:
            anchor["quote_occurrence_index"] = occurrence_index
            anchor["quote_char_start"] = 34
            anchor["quote_char_end"] = 59
        elif legacy:
            anchor["quote_char_start"] = 0
            anchor["quote_char_end"] = 25
        if resolved_fallback:
            anchor.update({
                "quote_occurrence_index": 1,
                "quote_char_start": 0,
                "quote_char_end": 25,
                "quote_occurrence_count": 2,
                "anchor_method": "fallback_first_two_occurrences",
                "fallback_quote_char_start": 34,
                "fallback_quote_occurrence_index": 2,
                "fallback_anchor_seconds": 108.608,
            })
        return {
            "transcript_id": "tr-1",
            "deliveries": [{
                "id": "D_001",
                "rows": ["u0038"],
                "route": ["profile_link"],
                "visual_anchors": [anchor],
            }],
        }

    def test_model_occurrence_index_selects_one_anchor_without_fallback_frame(self):
        transcript = self._transcript()
        tasks = plan_visual_cta_tasks(transcript, self._events(occurrence_index=2))

        self.assertEqual(len(tasks), 1)
        self.assertIsNone(tasks[0].secondary_timestamp_seconds)
        self.assertEqual(tasks[0].source_mentions[0]["quote_occurrence_index"], 2)
        self.assertGreater(tasks[0].anchor_seconds, 100.0)

    def test_legacy_repeated_quote_uses_existing_follow_up_slot_for_second_occurrence(self):
        transcript = self._transcript()
        tasks = plan_visual_cta_tasks(transcript, self._events(legacy=True))

        self.assertEqual(len(tasks), 1)
        self.assertEqual(tasks[0].secondary_reason, "alternate_exact_occurrence")
        self.assertIsNotNone(tasks[0].secondary_timestamp_seconds)
        self.assertGreater(tasks[0].secondary_timestamp_seconds, tasks[0].anchor_seconds)

    def test_resolved_fallback_anchor_is_revalidated_and_keeps_two_frame_limit(self):
        transcript = self._transcript()
        tasks = plan_visual_cta_tasks(transcript, self._events(resolved_fallback=True))

        self.assertEqual(len(tasks), 1)
        self.assertEqual(tasks[0].secondary_reason, "alternate_exact_occurrence")
        self.assertAlmostEqual(tasks[0].secondary_timestamp_seconds, 108.608)

    def test_fallback_second_occurrence_replaces_shift_without_creating_extra_frames(self):
        transcript = self._transcript()
        events = self._events(legacy=True)
        extracted = []

        def extractor(timestamp, destination):
            extracted.append(timestamp)
            destination.parent.mkdir(parents=True, exist_ok=True)
            Image.new("RGB", (24, 24), "white").save(destination, "JPEG")

        def analyzer(_frame):
            return {"visible_elements": [], "trading_platforms": []}, {}

        with TemporaryDirectory() as temporary:
            root = Path(temporary)
            video = root / "source.mp4"
            video.write_bytes(b"not-read-by-test-extractor")
            result = run_visual_cta_search(
                transcript, events, video, root / "output", analyzer,
                frame_extractor=extractor,
            )

        task = result["tasks"][0]
        self.assertEqual(len(extracted), 2)
        self.assertEqual(len(task["attempts"]), 2)
        self.assertEqual(task["follow_up_kind"], "alternate_exact_occurrence")
        self.assertNotAlmostEqual(
            task["attempts"][1]["timestamp_seconds"] - task["attempts"][0]["timestamp_seconds"],
            2.0,
        )

    def test_missing_local_frame_reuses_confirmed_imagekit_url(self):
        digest = "a" * 64
        with TemporaryDirectory() as temporary:
            output = Path(temporary)
            visual_path = output / "providers" / "agy_gemini" / "visual_cta_analysis.json"
            visual_path.parent.mkdir(parents=True)
            visual_path.write_text(json.dumps({
                "transcript_id": "tr-1",
                "tasks": [{
                    "task_id": "D_001_u0034_01",
                    "attempts": [{
                        "frame_path": str(output / "deleted.jpg"),
                        "frame_sha256": digest,
                        "timestamp_seconds": 12.5,
                    }],
                }],
            }), encoding="utf-8")
            (output / "visual_cta_imagekit_manifest.json").write_text(json.dumps({
                "transcript_id": "tr-1",
                "frames": {digest: {
                    "url": "https://ik.example/frame.jpg",
                    "file_id": "ik-1",
                    "bytes": 123,
                    "path": str(output / "deleted.jpg"),
                }},
            }), encoding="utf-8")

            with patch("stream_quality.screenshots.upload_frame") as upload:
                result = upload_visual_cta_frames(output, "tr-1")

        self.assertEqual(result["frames"][digest]["url"], "https://ik.example/frame.jpg")
        upload.assert_not_called()


if __name__ == "__main__":
    unittest.main()
