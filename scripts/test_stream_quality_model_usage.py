import json
import tempfile
import unittest
from pathlib import Path

from stream_quality.model_usage import build_model_usage


class ModelUsageTests(unittest.TestCase):
    def test_counts_successful_coach_provider_metadata(self):
        with tempfile.TemporaryDirectory() as directory:
            output = Path(directory)
            for name in (
                "translation.json", "cta_annotation.json", "negative_annotation.json",
                "interaction_annotation.json", "vip_benefits_annotation.json", "compliance_annotation.json",
            ):
                (output / name).write_text('{"calls":[]}', encoding="utf-8")
            (output / "setups_deliveries.json").write_text('{"setups":[],"deliveries":[]}', encoding="utf-8")
            visual = output / "providers" / "agy_gemini"
            visual.mkdir(parents=True)
            (visual / "visual_cta_analysis.json").write_text('{"tasks":[]}', encoding="utf-8")
            (output / "coach_report.json").write_text(json.dumps({
                "generation_mode": "agy",
                "agy": {"metadata": {
                    "provider": "agy", "model": "gemini-test", "effort": "low",
                    "usage": {"input_tokens": 100, "output_tokens": 20, "total_tokens": 120},
                }},
                "deepseek": {"metadata": []},
            }), encoding="utf-8")

            result = build_model_usage(output, "tr-1")

        self.assertEqual(len(result["rows"]), 1)
        self.assertEqual(result["rows"][0]["roles"], ["Telegram · Streamer coach"])
        self.assertEqual(result["rows"][0]["total_tokens"], 120)


if __name__ == "__main__":
    unittest.main()
