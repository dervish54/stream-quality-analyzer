import json
import inspect
import subprocess
import threading
import time
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch

from stream_quality.analysis import analyze_events
from stream_quality.core import Transcript, Utterance, call_hydra


class StreamQualityDeepSeekParallelTests(unittest.TestCase):
    def test_hydra_transport_retries_use_short_jittered_delays(self):
        if "retry_jitter_seconds" not in inspect.signature(call_hydra).parameters:
            self.fail("call_hydra has no opt-in retry_jitter_seconds parameter")
        attempts = [
            subprocess.CompletedProcess([], 1, stdout="", stderr="temporary failure"),
            subprocess.CompletedProcess([], 1, stdout="", stderr="temporary failure"),
            subprocess.CompletedProcess(
                [], 0,
                stdout=json.dumps({
                    "choices": [{"message": {"content": '{"ok":true}'}}],
                    "usage": {},
                }),
                stderr="",
            ),
        ]
        sleeps = []
        with TemporaryDirectory() as temporary:
            with (
                patch("stream_quality.core.get_secret", return_value="secret"),
                patch("stream_quality.core.subprocess.run", side_effect=attempts),
                patch("stream_quality.core.random.uniform", return_value=0.4),
                patch("stream_quality.core.time.sleep", side_effect=sleeps.append),
            ):
                result, metadata = call_hydra(
                    "prompt", Path(temporary), "call",
                    max_attempts=3, retry_jitter_seconds=1.0,
                )

        self.assertEqual(result, {"ok": True})
        self.assertEqual(metadata["attempt"], 3)
        self.assertEqual(sleeps, [2.4, 4.4])

    def test_event_analysis_runs_at_most_three_calls_and_preserves_order(self):
        utterances = [
            Utterance(f"u{index:04d}", index, index * 100.0, index * 100.0 + 5.0, "speaker", f"row {index}")
            for index in range(1, 13)
        ]
        transcript = Transcript(
            transcript_id="tr-parallel", title="", date="", duration=1205.0,
            url="", utterances=utterances,
        )
        cta = {"rows": [
            {
                "id": row.id,
                "cta_setup": 1 if row.index % 2 else 0,
                "cta_delivery": "Да" if row.index % 2 else "Нет",
            }
            for row in utterances
        ]}
        lock = threading.Lock()
        active = 0
        peak = 0

        def enter_call():
            nonlocal active, peak
            with lock:
                active += 1
                peak = max(peak, active)
            time.sleep(0.04)
            with lock:
                active -= 1

        def fake_setup(rows, setup_tags, call_dir, force=False):
            enter_call()
            return {
                "tags": ["profit_success"],
                "setup_evidence": {"row_id": rows[0].id, "quote_es": rows[0].text, "quote_ru": "результат"},
            }, {}

        def fake_delivery(rows, call_dir, force=False):
            enter_call()
            return {
                "route": ["tiktok_profile"], "route_mentions": [], "visual_anchors": [],
            }, {}

        with TemporaryDirectory() as temporary:
            output = Path(temporary)
            with (
                patch("stream_quality.analysis.analyze_deepseek_setup", side_effect=fake_setup),
                patch("stream_quality.analysis.analyze_deepseek_delivery", side_effect=fake_delivery),
            ):
                result = analyze_events(transcript, cta, output)
            persisted = json.loads((output / "setups_deliveries.json").read_text(encoding="utf-8"))

        self.assertEqual(peak, 3)
        self.assertEqual([row["id"] for row in result["setups"]], [f"S_{index:03d}" for index in range(1, 7)])
        self.assertEqual([row["id"] for row in result["deliveries"]], [f"D_{index:03d}" for index in range(1, 7)])
        self.assertEqual(persisted, result)

    def test_failed_event_does_not_publish_partial_artifact(self):
        utterances = [
            Utterance("u0001", 1, 0.0, 5.0, "speaker", "setup"),
            Utterance("u0002", 2, 10.0, 15.0, "speaker", "gap"),
            Utterance("u0003", 3, 20.0, 25.0, "speaker", "setup"),
        ]
        transcript = Transcript("tr-fail", "", "", 25.0, "", utterances)
        cta = {"rows": [
            {"id": "u0001", "cta_setup": 1, "cta_delivery": "Нет"},
            {"id": "u0002", "cta_setup": 0, "cta_delivery": "Нет"},
            {"id": "u0003", "cta_setup": 1, "cta_delivery": "Нет"},
        ]}

        def fail_setup(rows, setup_tags, call_dir, force=False):
            raise RuntimeError("provider failed")

        with TemporaryDirectory() as temporary:
            output = Path(temporary)
            with patch("stream_quality.analysis.analyze_deepseek_setup", side_effect=fail_setup):
                with self.assertRaisesRegex(RuntimeError, "provider failed"):
                    analyze_events(transcript, cta, output)
            self.assertFalse((output / "setups_deliveries.json").exists())


if __name__ == "__main__":
    unittest.main()
