import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from stream_quality.telegram import TelegramDeliveryUncertain
from stream_quality.worker import StreamQualityWorker, _pipeline_child

from scripts.test_stream_quality_config import valid_config


class CoachDeliveryTests(unittest.TestCase):
    def test_pipeline_child_passes_coach_flag_from_job_snapshot(self):
        class Connection:
            value = None

            def send(self, value):
                self.value = value

            def close(self):
                pass

        connection = Connection()
        with patch("stream_quality.worker.run_pipeline", return_value=Path("report.xlsx")) as run:
            _pipeline_child(
                "/tmp/runtime", "job-1", "https://drive.example/file", {}, 910000003,
                ["owner@example.com"], {"accounts": [{"id": "primary"}]}, True, connection,
            )
        self.assertTrue(run.call_args.kwargs["coach_report_enabled"])
        self.assertEqual(connection.value["status"], "ok")

    def test_coach_chunk_sending_is_an_ambiguous_delivery(self):
        delivery = {
            "messages": [{"state": "confirmed"}],
            "document": {"state": "confirmed"},
            "coach": {"state": "sending", "messages": [{"index": 0, "state": "sending"}]},
        }
        self.assertTrue(StreamQualityWorker._has_ambiguous_delivery(delivery))

    def test_bilingual_coach_is_sent_russian_then_original(self):
        recipient = {
            "messages": [{"index": 0, "state": "confirmed", "message_id": 10, "format": "rich"}],
            "message_ids": [10], "document": {"state": "confirmed", "message_id": 11},
            "coach": {"state": "not_started", "messages": []},
        }
        job = {"job_id": "job-coach", "config_snapshot": valid_config(), "report_deliveries": {"-910000004": recipient}}
        coach = {"schema_version": 3, "variants": {
            "ru": {"chunks": ["русский пост"]},
            "es": {"chunks": ["mensaje original"]},
        }}
        with tempfile.TemporaryDirectory() as directory:
            worker = StreamQualityWorker(Path(directory), Path("config.json"))
            with patch.object(worker, "_persist_running"), patch("stream_quality.worker.send_message", side_effect=[101, 102]) as send:
                worker._send_recipient_report(job, recipient, -910000004, "<b>report</b>", Path("report.xlsx"), None, coach)

        self.assertEqual([call.args[1] for call in send.call_args_list], ["русский пост", "mensaje original"])
        self.assertEqual(
            [(item["language"], item["index"], item["message_id"]) for item in recipient["coach"]["messages"]],
            [("ru", 0, 101), ("es", 0, 102)],
        )

    def test_confirmed_russian_chunk_is_not_resent(self):
        recipient = {
            "messages": [{"index": 0, "state": "confirmed", "message_id": 10, "format": "rich"}],
            "message_ids": [10], "document": {"state": "confirmed", "message_id": 11},
            "coach": {"state": "not_started", "messages": [
                {"language": "ru", "index": 0, "sha256": "saved", "state": "confirmed", "message_id": 101},
            ]},
        }
        job = {"job_id": "job-coach", "config_snapshot": valid_config(), "report_deliveries": {"-910000004": recipient}}
        coach = {"schema_version": 3, "variants": {
            "ru": {"chunks": ["русский пост"]},
            "es": {"chunks": ["mensaje original"]},
        }}
        with tempfile.TemporaryDirectory() as directory:
            worker = StreamQualityWorker(Path(directory), Path("config.json"))
            with patch.object(worker, "_persist_running"), patch("stream_quality.worker.send_message", return_value=102) as send:
                worker._send_recipient_report(job, recipient, -910000004, "<b>report</b>", Path("report.xlsx"), None, coach)

        send.assert_called_once()
        self.assertEqual(send.call_args.args[1], "mensaje original")


if __name__ == "__main__":
    unittest.main()
