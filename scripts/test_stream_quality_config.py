import json
import tempfile
import unittest
from pathlib import Path

from stream_quality.config import (
    StreamQualityConfigError,
    load_config,
    resolve_streamer_language,
    streamer_name,
    validate_config,
)


def valid_config():
    return {
        "enabled": True,
        "destination_chat_id": -910000004,
        "destination_thread_id": None,
        "error_destination_chat_id": 910000002,
        "report_copy_chat_ids": [910000002],
        "scan_interval_seconds": 300,
        "duration_minutes": {"min": 20, "max": 120},
        "stability_observations": 2,
        "global_timeout_seconds": 5400,
        "worker_concurrency": 1,
        "agy_accounts": {
            "accounts": [{"id": "primary"}, {"id": "secondary"}],
            "weights": {"primary": 1, "secondary": 2},
        },
        "retry": {"max_attempts": 3, "delays_seconds": [60, 300], "jitter_ratio": 0.2},
        "watched_folders": [{"id": "folder-a", "name": "Folder A"}],
        "google_sheets": {"editors": ["owner@example.com"]},
    }


class StreamQualityConfigTests(unittest.TestCase):
    def test_preserves_quota_only_failover_strategy(self):
        value = valid_config()
        value['agy_accounts']['strategy'] = 'quota_failover'
        self.assertEqual(validate_config(value)['agy_accounts']['strategy'], 'quota_failover')

    def test_rejects_unknown_account_strategy(self):
        value = valid_config()
        value['agy_accounts']['strategy'] = 'unknown'
        with self.assertRaises(StreamQualityConfigError):
            validate_config(value)

    def test_default_global_timeout_is_ninety_minutes(self):
        value = valid_config()
        value.pop("global_timeout_seconds")

        self.assertEqual(validate_config(value)["global_timeout_seconds"], 90 * 60)

    def test_validates_and_normalizes(self):
        value = validate_config(valid_config())
        self.assertEqual(value["destination_chat_id"], -910000004)
        self.assertEqual(value["report_copy_chat_ids"], [910000002])
        self.assertEqual(value["agy_accounts"]["weights"]["secondary"], 2)
        self.assertEqual(value["google_sheets"]["editors"], ["owner@example.com"])
        self.assertFalse(value["retention"]["enabled"])
        self.assertFalse(value["coach_report_enabled"])
        self.assertEqual(value["retention"]["rules"]["fireflies_cache"]["max_mb"], 100)

    def test_streamer_name_uses_folder_id_mapping_and_safe_fallback(self):
        self.assertEqual(
            streamer_name({
                "folder_id": "demo_folder_03",
                "folder_name": "Lives",
            }),
            "Amazon Live",
        )
        self.assertEqual(
            streamer_name({"folder_id": "unknown", "folder_name": "Canon Live"}),
            "Canon Live",
        )

    def test_example_config_contains_complete_canonical_streamer_mapping(self):
        config = load_config(Path(__file__).parents[1] / "stream_quality_config.example.json")
        folders = {item["id"]: item["name"] for item in config.folders}
        self.assertEqual(folders["demo_folder_01"], "Apple Live")
        self.assertEqual(folders["demo_folder_10"], "Nokia Live")
        self.assertEqual(folders["demo_folder_09"], "Lenovo Live")
        self.assertEqual(folders["demo_folder_11"], "Cisco Live")

    def test_operator_pinned_language_wins_over_detection(self):
        with tempfile.TemporaryDirectory() as directory:
            language, source = resolve_streamer_language(
                "demo_folder_07",
                {"utterances": [{"text": "Hello everyone, hari ini kita trading"}]},
                Path(directory),
            )
        self.assertEqual((language, source), ("id", "pinned"))

    def test_first_detection_persists_and_second_call_reuses_it(self):
        with tempfile.TemporaryDirectory() as directory:
            transcript = {"utterances": [
                {"text": "Hola a todos, hoy vamos a operar en vivo con la comunidad VIP. " * 10}
            ]}
            first = resolve_streamer_language("folder-new", transcript, Path(directory))
            second = resolve_streamer_language("folder-new", {"utterances": []}, Path(directory))
        self.assertEqual(first[0], "es")
        self.assertEqual(second, ("es", "persisted"))

    def test_uncertain_detection_is_not_persisted(self):
        with tempfile.TemporaryDirectory() as directory:
            language, source = resolve_streamer_language(
                "folder-mixed",
                {"utterances": [{"text": "ok"}]},
                Path(directory),
            )
            state = Path(directory) / "streamer_languages.json"
        self.assertEqual((language, source), (None, "undetected"))
        self.assertFalse(state.exists())

    def test_unwritable_state_directory_still_returns_detected_language(self):
        with tempfile.TemporaryDirectory() as directory:
            blocker = Path(directory) / "not-a-directory"
            blocker.write_text("file", encoding="utf-8")
            language, source = resolve_streamer_language(
                "folder-blocked",
                {"utterances": [{"text": "Hola a todos, hoy operamos en vivo con la comunidad VIP. " * 10}]},
                blocker,
            )
        self.assertEqual((language, source), ("es", "detected"))

    def test_rejects_non_three_attempt_retry_policy(self):
        value = valid_config()
        value["retry"]["max_attempts"] = 2
        with self.assertRaises(StreamQualityConfigError):
            validate_config(value)

    def test_rejects_more_than_one_worker(self):
        value = valid_config()
        value["worker_concurrency"] = 2
        with self.assertRaises(StreamQualityConfigError):
            validate_config(value)

    def test_load_rejects_invalid_json_without_partial_result(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "config.json"
            path.write_text("{", encoding="utf-8")
            with self.assertRaises(StreamQualityConfigError):
                load_config(path)

    def test_rejects_retention_target_below_minimum_free_space(self):
        value = valid_config()
        value["retention"] = {"minimum_free_mb": 2000, "target_free_mb": 1000}
        with self.assertRaises(StreamQualityConfigError):
            validate_config(value)

    def test_coach_report_flag_is_explicit_boolean_and_defaults_off(self):
        value = valid_config()
        value["coach_report_enabled"] = True
        self.assertTrue(validate_config(value)["coach_report_enabled"])
        value["coach_report_enabled"] = "true"
        with self.assertRaises(StreamQualityConfigError):
            validate_config(value)


if __name__ == "__main__":
    unittest.main()
