import json
import unittest
from pathlib import Path
from subprocess import CompletedProcess
from tempfile import TemporaryDirectory
from unittest.mock import patch

from stream_quality.core import HydraResponseValidationError, PipelineError, call_hydra


def _api_response(content):
    return CompletedProcess(
        args=["curl"], returncode=0,
        stdout=json.dumps({
            "choices": [{"message": {"content": json.dumps(content)}}],
            "usage": {"prompt_tokens": 10, "completion_tokens": 2},
        }),
        stderr="",
    )


class StreamQualityHydraCacheTests(unittest.TestCase):
    def _call(self, prompt, directory, response, validator=lambda value: value):
        with patch("stream_quality.core.get_secret", return_value="test-key"), patch(
            "stream_quality.core.subprocess.run", return_value=_api_response(response)
        ) as run:
            result, metadata = call_hydra(
                prompt, directory, "call",
                cache_contract_version="test-contract-1",
                cache_validator=validator,
            )
        return result, metadata, run.call_count

    def test_validated_matching_cache_is_reused(self):
        with TemporaryDirectory() as temporary:
            directory = Path(temporary)
            self._call("prompt-a", directory, {"value": "fresh"})
            result, metadata, calls = self._call(
                "prompt-a", directory, {"value": "must-not-be-used"},
            )

        self.assertEqual(result, {"value": "fresh"})
        self.assertTrue(metadata["reused"])
        self.assertEqual(calls, 0)

    def test_invalid_cached_response_is_replaced_by_fresh_response(self):
        def validator(value):
            if value.get("value") != "valid":
                raise PipelineError("cached response is semantically invalid")
            return value

        with TemporaryDirectory() as temporary:
            directory = Path(temporary)
            self._call("prompt-a", directory, {"value": "invalid"})
            result, _, calls = self._call(
                "prompt-a", directory, {"value": "valid"}, validator,
            )
            rejection = json.loads(
                (directory / "call.cache-rejection.json").read_text(encoding="utf-8")
            )

        self.assertEqual(result, {"value": "valid"})
        self.assertEqual(calls, 1)
        self.assertIn("semantically invalid", rejection["reason"])

    def test_changed_prompt_invalidates_cache(self):
        with TemporaryDirectory() as temporary:
            directory = Path(temporary)
            self._call("prompt-a", directory, {"value": "first"})
            result, metadata, calls = self._call(
                "prompt-b", directory, {"value": "second"},
            )

        self.assertEqual(result, {"value": "second"})
        self.assertNotIn("reused", metadata)
        self.assertEqual(calls, 1)

    def test_transport_failure_cannot_pair_new_metadata_with_old_response(self):
        with TemporaryDirectory() as temporary:
            directory = Path(temporary)
            self._call("prompt-a", directory, {"value": "old"})
            with patch("stream_quality.core.get_secret", return_value="test-key"), patch(
                "stream_quality.core.subprocess.run",
                return_value=CompletedProcess(
                    args=["curl"], returncode=1, stdout="", stderr="network down",
                ),
            ):
                with patch("stream_quality.core.time.sleep"):
                    with self.assertRaisesRegex(PipelineError, "network down"):
                        call_hydra(
                            "prompt-b", directory, "call",
                            cache_contract_version="test-contract-1",
                            cache_validator=lambda value: value,
                        )

            result, metadata, calls = self._call(
                "prompt-b", directory, {"value": "new"},
            )

        self.assertEqual(result, {"value": "new"})
        self.assertNotIn("reused", metadata)
        self.assertEqual(calls, 1)

    def test_invalid_fresh_response_retries_before_becoming_cache(self):
        def validator(value):
            if value.get("value") != "valid":
                raise PipelineError("row coverage is invalid")

        with TemporaryDirectory() as temporary:
            directory = Path(temporary)
            with patch("stream_quality.core.get_secret", return_value="test-key"), patch(
                "stream_quality.core.subprocess.run",
                side_effect=[_api_response({"value": "invalid"}), _api_response({"value": "valid"})],
            ) as run, patch("stream_quality.core.time.sleep"):
                result, _ = call_hydra(
                    "prompt-a", directory, "call", cache_contract_version="test-contract-1",
                    cache_validator=validator, max_attempts=2,
                )
            rejection = json.loads(
                (directory / "call.attempt-1.validation.json").read_text(encoding="utf-8")
            )
            cached = json.loads((directory / "call.response.json").read_text(encoding="utf-8"))

        self.assertEqual(result, {"value": "valid"})
        self.assertEqual(run.call_count, 2)
        self.assertFalse(rejection["valid"])
        self.assertEqual(cached, {"value": "valid"})

    def test_only_invalid_fresh_responses_raise_structured_validation_error(self):
        def validator(_value):
            raise PipelineError("expected 20 rows, got 0")

        with TemporaryDirectory() as temporary:
            directory = Path(temporary)
            with patch("stream_quality.core.get_secret", return_value="test-key"), patch(
                "stream_quality.core.subprocess.run", return_value=_api_response({"rows": []}),
            ) as run, patch("stream_quality.core.time.sleep"):
                with self.assertRaises(HydraResponseValidationError) as raised:
                    call_hydra(
                        "prompt-a", directory, "call", cache_contract_version="test-contract-1",
                        cache_validator=validator, max_attempts=2,
                    )

        self.assertEqual(run.call_count, 2)
        self.assertEqual(len(raised.exception.diagnostics), 2)
        self.assertEqual(raised.exception.diagnostics[-1]["rows_count"], 0)


if __name__ == "__main__":
    unittest.main()
