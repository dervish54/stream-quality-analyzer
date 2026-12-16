import unittest
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch

from stream_quality.analysis import analyze_deepseek_delivery, validate_deepseek_route_mentions
from stream_quality.core import Utterance, write_json


class StreamQualityDeliveryEvidenceTests(unittest.TestCase):
    def test_repeated_exact_quote_is_auditable_not_a_pipeline_failure(self):
        row = Utterance(
            id="u0156",
            index=156,
            start=120.0,
            end=132.0,
            speaker="speaker",
            text="tomenle capture para que me busquen en telegram y luego me busquen en telegram",
        )
        payload = {
            "route_mentions": [
                {
                    "element": "telegram_destination",
                    "row_id": "u0156",
                    "quote_es": "me busquen en telegram",
                },
                {
                    "element": "required_action",
                    "row_id": "u0156",
                    "quote_es": "tomenle capture para que me busquen en telegram",
                },
            ],
            "visual_anchors": [
                {
                    "row_id": "u0156",
                    "quote_es": "me busquen en telegram",
                    "quote_occurrence_index": 2,
                    "related_elements": ["telegram_destination"],
                }
            ],
        }

        result = validate_deepseek_route_mentions(payload, [row])

        mention = result["route_mentions"][0]
        self.assertEqual(mention["quote_occurrence_count"], 2)
        self.assertEqual(mention["anchor_method"], "first_matching_occurrence")
        self.assertEqual(mention["quote_char_start"], row.text.find("me busquen en telegram"))
        visual_anchor = result["visual_anchors"][0]
        self.assertEqual(visual_anchor["anchor_method"], "model_occurrence_index")
        self.assertEqual(visual_anchor["quote_occurrence_index"], 2)
        self.assertEqual(
            visual_anchor["quote_char_start"],
            row.text.rfind("me busquen en telegram"),
        )

    def test_non_exact_quote_still_fails_closed(self):
        row = Utterance("u1", 1, 0, 5, "speaker", "busquenme en Telegram")
        payload = {
            "route_mentions": [{
                "element": "telegram_destination",
                "row_id": "u1",
                "quote_es": "busquenme en telegram",
            }],
            "visual_anchors": [],
        }

        with self.assertRaisesRegex(RuntimeError, "exact substring"):
            validate_deepseek_route_mentions(payload, [row])

    def test_semantic_retry_receives_rejected_row_verbatim(self):
        row = Utterance(
            "u0038", 38, 10, 20, "speaker",
            "Denle click a mi perfil, denle click al link que está en mi perfil y desde allí vas a tener acceso.",
        )
        invalid = {
            "route_mentions": [{
                "element": "profile_link", "row_id": "u0038",
                "quote_es": "el link que está en mi perfil",
            }],
            "visual_anchors": [{
                "row_id": "u0038", "quote_es": "el link que está en mi perfil",
                "quote_occurrence_index": 1,
                "related_elements": ["profile_link"],
            }],
        }
        valid = {
            "route_mentions": [{
                "element": "profile_link", "row_id": "u0038",
                "quote_es": "al link que está en mi perfil",
            }],
            "visual_anchors": [{
                "row_id": "u0038", "quote_es": "al link que está en mi perfil",
                "quote_occurrence_index": 1,
                "related_elements": ["profile_link"],
            }],
        }
        prompts = []
        sleeps = []
        call_options = []

        def fake_call(prompt, call_dir, label, force=False, **kwargs):
            prompts.append(prompt)
            call_options.append(kwargs)
            call_dir.mkdir(parents=True, exist_ok=True)
            write_json(call_dir / f"{label}.metadata.json", {
                "response_state": "transport_success",
            })
            return (invalid if len(prompts) <= 2 else valid), {}

        with TemporaryDirectory() as temporary:
            with (
                patch("stream_quality.analysis.call_hydra", side_effect=fake_call),
                patch("random.uniform", return_value=0.25),
                patch("time.sleep", side_effect=sleeps.append),
            ):
                result, metadata = analyze_deepseek_delivery([row], Path(temporary), force=False)

        self.assertEqual(result["route"], ["profile_link"])
        self.assertEqual(metadata["semantic_attempt"], 3)
        self.assertIn("u0038", prompts[1])
        self.assertIn(row.text, prompts[1])
        self.assertIn("el link que está en mi perfil", prompts[1])
        self.assertIn(row.text, prompts[2])
        self.assertEqual(sleeps, [0.75, 1.25])
        self.assertTrue(all(item["max_attempts"] == 3 for item in call_options))
        self.assertTrue(all(item["retry_jitter_seconds"] == 1.0 for item in call_options))

    def test_repeated_visual_anchor_retries_for_occurrence_index(self):
        row = Utterance(
            "u0038", 38, 10, 20, "speaker",
            "clic al link en mi perfil y luego clic al link en mi perfil para abrir Telegram",
        )
        invalid = {
            "route_mentions": [{
                "element": "profile_link", "row_id": "u0038", "quote_es": "clic al link en mi perfil",
            }],
            "visual_anchors": [{
                "row_id": "u0038", "quote_es": "clic al link en mi perfil",
                "related_elements": ["profile_link"],
            }],
        }
        valid = {
            "route_mentions": invalid["route_mentions"],
            "visual_anchors": [{
                "row_id": "u0038", "quote_es": "clic al link en mi perfil",
                "quote_occurrence_index": 2,
                "related_elements": ["profile_link"],
            }],
        }
        prompts = []

        def fake_call(prompt, call_dir, label, force=False, **kwargs):
            prompts.append(prompt)
            call_dir.mkdir(parents=True, exist_ok=True)
            write_json(call_dir / f"{label}.metadata.json", {"response_state": "transport_success"})
            return (invalid if len(prompts) == 1 else valid), {}

        with TemporaryDirectory() as temporary:
            with patch("stream_quality.analysis.call_hydra", side_effect=fake_call):
                result, metadata = analyze_deepseek_delivery([row], Path(temporary))

        self.assertEqual(metadata["semantic_attempt"], 2)
        self.assertEqual(result["visual_anchors"][0]["quote_occurrence_index"], 2)
        self.assertIn("quote_occurrence_index", prompts[1])

    def test_repeated_visual_anchor_uses_bounded_fallback_after_retries(self):
        row = Utterance(
            "u0038", 38, 10, 20, "speaker",
            "clic al link en mi perfil y luego clic al link en mi perfil para abrir Telegram",
        )
        unresolved = {
            "route_mentions": [{
                "element": "profile_link", "row_id": "u0038", "quote_es": "clic al link en mi perfil",
            }],
            "visual_anchors": [{
                "row_id": "u0038", "quote_es": "clic al link en mi perfil",
                "related_elements": ["profile_link"],
            }],
        }

        def fake_call(prompt, call_dir, label, force=False, **kwargs):
            call_dir.mkdir(parents=True, exist_ok=True)
            write_json(call_dir / f"{label}.metadata.json", {"response_state": "transport_success"})
            return unresolved, {}

        with TemporaryDirectory() as temporary:
            with patch("stream_quality.analysis.call_hydra", side_effect=fake_call):
                result, metadata = analyze_deepseek_delivery([row], Path(temporary))

        anchor = result["visual_anchors"][0]
        self.assertTrue(metadata["visual_anchor_fallback"])
        self.assertEqual(anchor["anchor_method"], "fallback_first_two_occurrences")
        self.assertEqual(anchor["quote_occurrence_index"], 1)
        self.assertEqual(anchor["fallback_quote_occurrence_index"], 2)



if __name__ == "__main__":
    unittest.main()
