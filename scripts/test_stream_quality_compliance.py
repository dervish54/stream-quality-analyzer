import json
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch

from stream_quality.compliance import (
    ComplianceProviderResponseError,
    HydraResponseValidationError,
    PROMPT_VERSION,
    annotate_compliance,
    make_prompt,
    make_units,
)
from stream_quality.core import Transcript, Utterance


class StreamQualityCompliancePromptTests(unittest.TestCase):
    def test_allowlist_includes_existing_names_meet_and_zoom(self):
        prompt = make_prompt(make_units([self._row("Zoom y Google Meet")])[0])

        for name in (
            "Fidelity", "TikTok", "Tik Tok", "Telegram", "Zoom",
            "Google Meet", "Meet", "Demo Markets", "Vanguard", "Vangard",
            "Schwab Pro", "Demo IDX", "DemoIDX",
        ):
            self.assertIn(name, prompt)
        self.assertIn("Telegram, Zoom, or Google Meet/Meet", prompt)

    def test_disallowed_names_require_affirmative_conversion_context(self):
        prompt = make_prompt(make_units([self._row("nada de Robinhood")])[0])

        self.assertNotIn("other_broker:", prompt)
        self.assertIn("named broker, exchange, trading platform, or trading terminal", prompt)
        self.assertIn("directly calls or instructs the audience", prompt)
        self.assertIn("A bare mention, the streamer's own use, a review or opinion, a question, comparison", prompt)
        self.assertIn("The named service itself must be the object of that audience-directed action", prompt)
        self.assertIn("A social network, messenger, community, or bot is not a trading platform", prompt)
        self.assertIn("do not guess it from a name", prompt)
        self.assertIn("brand containing `Trade` as a platform", prompt)
        self.assertIn("vamonos a Forest Com", prompt)
        self.assertIn("only Forest Com qualifies", prompt)
        self.assertIn("venir al LinkedIn para crear una cuenta` is not `other_platform`", prompt)
        self.assertIn("retira en Fortrade` is not a call to use Fortrade", prompt)
        self.assertIn("Binance or any other named trading service used only for deposits or withdrawals is not `other_platform`", prompt)
        self.assertIn("nada de Robinhood", prompt)
        self.assertIn("must return no topic and no entity", prompt)

    def test_other_broker_is_not_a_supported_topic(self):
        from stream_quality.compliance import TOPICS

        self.assertNotIn("other_broker", TOPICS)
        self.assertIn("other_platform", TOPICS)

    def test_prompt_version_is_current_contract(self):
        self.assertIn(PROMPT_VERSION, make_prompt(make_units([self._row("hola")])[0]))

    def test_prompt_requires_empty_annotations_per_target_not_empty_rows(self):
        prompt = make_prompt(make_units([self._row("hola")])[0])

        self.assertIn("For every TARGET id, return an object even when no topic qualifies", prompt)
        self.assertIn("Never return an empty rows array unless no TARGET ROWS were supplied", prompt)

    def test_prompt_repeats_json_contract_immediately_before_context_blocks(self):
        rows = [self._row(f"fila {index}") for index in range(21)]
        prompt = make_prompt(make_units(rows)[1])
        reminder = 'Return one JSON object only: {"rows":[{"id":"u0001","topics":[],"entities":[]}]}'

        self.assertEqual(prompt.count(reminder), 2)
        repeated_at = prompt.rindex(reminder)
        self.assertLess(repeated_at, prompt.index("BEFORE CONTEXT"))
        self.assertGreater(repeated_at, prompt.index("Topics:"))

    def test_prompt_contains_selected_earning_and_money_discussion_rules(self):
        prompt = make_prompt(make_units([self._row("hola")])[0])

        self.assertIn("clearly positive financial outcome for the viewer as certain", prompt)
        self.assertIn("Generic onboarding or opportunity language", prompt)
        self.assertIn("repeated concrete monetary figures that represent implausibly large earnings", prompt)
        self.assertIn("Require all three conditions", prompt)
        self.assertIn("Text inside quotation marks", prompt)

    def test_invalid_batch_splits_without_repeating_successful_children(self):
        transcript = self._transcript(20)
        attempts: list[list[str]] = []

        def fake_call(prompt, *_args, **_kwargs):
            expected_ids = self._target_ids(prompt)
            attempts.append(expected_ids)
            if len(expected_ids) > 5:
                raise HydraResponseValidationError(
                    "call", [f"Expected {len(expected_ids)} rows, got 0"],
                    [{"rows_count": 0}],
                )
            return (
                {"rows": [{"id": row_id, "topics": [], "entities": []} for row_id in expected_ids]},
                {"provider": "hydraai"},
            )

        with TemporaryDirectory() as temporary, patch(
            "stream_quality.compliance.call_hydra", side_effect=fake_call,
        ):
            output_dir = Path(temporary) / "outputs" / transcript.transcript_id
            result = annotate_compliance(transcript, output_dir, job_id="job-test")
            diagnostics = list((Path(temporary) / "diagnostics" / "compliance").glob("*.json"))
            diagnostic = json.loads(diagnostics[0].read_text(encoding="utf-8"))

        self.assertEqual([row["id"] for row in result["rows"]], [row.id for row in transcript.utterances])
        self.assertEqual([len(ids) for ids in attempts], [20, 10, 5, 5, 10, 5, 5])
        self.assertEqual(len(diagnostics), 3)
        self.assertEqual(diagnostic["job_id"], "job-test")
        self.assertEqual(diagnostic["actual_row_count"], 0)

    def test_invalid_single_row_surfaces_compliance_provider_stage(self):
        transcript = self._transcript(1)

        def fake_call(*_args, **_kwargs):
            raise HydraResponseValidationError(
                "call", ["Expected 1 rows, got 0"], [{"rows_count": 0}],
            )

        with TemporaryDirectory() as temporary, patch(
            "stream_quality.compliance.call_hydra", side_effect=fake_call,
        ):
            output_dir = Path(temporary) / "outputs" / transcript.transcript_id
            with self.assertRaises(ComplianceProviderResponseError) as raised:
                annotate_compliance(transcript, output_dir, job_id="job-test")
            diagnostics = list((Path(temporary) / "diagnostics" / "compliance").glob("*.json"))

        self.assertEqual(raised.exception.failure_stage, "compliance_annotation")
        self.assertIn("GLM compliance provider returned invalid row coverage", str(raised.exception))
        self.assertEqual(len(diagnostics), 1)

    @staticmethod
    def _row(text: str) -> Utterance:
        return Utterance(
            id="u0001", index=0, start=0.0, end=1.0,
            speaker="Speaker", text=text,
        )

    @classmethod
    def _transcript(cls, count: int) -> Transcript:
        rows = []
        for index in range(count):
            row = cls._row(f"fila {index}")
            rows.append(Utterance(
                id=f"u{index + 1:04d}", index=index, start=float(index),
                end=float(index + 1), speaker=row.speaker, text=row.text,
            ))
        return Transcript("tr-test", "Test", 0, float(count), "https://example.test", rows)

    @staticmethod
    def _target_ids(prompt: str) -> list[str]:
        marker = "TARGET ROWS — return all and only these ids:\n"
        source = prompt.split(marker, 1)[1]
        payload = source.split("\n\nAFTER CONTEXT", 1)[0]
        return [str(row["id"]) for row in json.loads(payload)]


if __name__ == "__main__":
    unittest.main()
