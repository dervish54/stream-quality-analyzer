import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from stream_quality.core import write_json
from stream_quality.manager_report import build_manager_report


class StreamQualityManagerReportTests(unittest.TestCase):
    def test_stop_words_and_significant_time_catalog(self):
        with tempfile.TemporaryDirectory() as temporary:
            output = Path(temporary)
            transcript_id = "tr1"
            utterances = [
                {"id": "u1", "start": 0.0, "end": 10.0, "text": "hola"},
                {"id": "u2", "start": 60.0, "end": 70.0, "text": "vip"},
                {"id": "u3", "start": 120.0, "end": 130.0, "text": "whatsapp"},
                {"id": "u4", "start": 180.0, "end": 190.0, "text": "plain"},
            ]
            write_json(output / "transcript.json", {
                "transcript_id": transcript_id,
                "duration": 4.0,
                "url": "https://fireflies.example/tr1",
                "utterances": utterances,
            })
            write_json(output / "stream_metrics.json", {
                "setup": {"total": 1, "average_gap_seconds": None},
                "delivery": {"total": 1, "full": 0, "average_gap_seconds": None},
                "utilization": {"uncovered": 1},
                "setup_audit": [{"setup_id": "s1", "start_seconds": 0.0, "status": "uncovered", "categories": ["profit_success"]}],
            })
            write_json(output / "setups_deliveries.json", {
                "setups": [{"id": "s1", "rows": ["u1"], "setup_evidence": {"row_id": "u1", "quote_ru": "Результат", "quote_es": "Resultado"}}],
                "deliveries": [{"id": "d1", "rows": ["u2"], "route": ["telegram_destination"], "verdict": "Частичный"}],
            })
            write_json(output / "cta_annotation.json", {"rows": [
                {"id": "u1", "cta_setup": 1, "cta_delivery": "Нет"},
                {"id": "u2", "cta_setup": 0, "cta_delivery": "Частично"},
                {"id": "u3", "cta_setup": 0, "cta_delivery": "Нет"},
                {"id": "u4", "cta_setup": 0, "cta_delivery": "Нет"},
            ]})
            write_json(output / "negative_annotation.json", {"rows": [
                {"id": "u1", "is_negative": 0, "negative_quote_ru": ""},
                {"id": "u2", "is_negative": 0, "negative_quote_ru": ""},
                {"id": "u3", "is_negative": 0, "negative_quote_ru": ""},
                {"id": "u4", "is_negative": 0, "negative_quote_ru": ""},
            ]})
            write_json(output / "interaction_annotation.json", {"rows": [
                {"id": "u1", "interaction_types": ["greeting"]},
                {"id": "u2", "interaction_types": ["none"]},
                {"id": "u3", "interaction_types": ["none"]},
                {"id": "u4", "interaction_types": ["none"]},
            ]})
            write_json(output / "vip_benefits_annotation.json", {"rows": [
                {"id": "u1", "vip_benefits": []},
                {"id": "u2", "vip_benefits": ["free_access"]},
                {"id": "u3", "vip_benefits": []},
                {"id": "u4", "vip_benefits": []},
            ]})
            write_json(output / "compliance_annotation.json", {"rows": [
                {"id": "u1", "topics": [], "entities": []},
                {"id": "u2", "topics": [], "entities": []},
                {"id": "u3", "topics": ["other_messenger"], "entities": ["WhatsApp"]},
                {"id": "u4", "topics": [], "entities": []},
            ]})
            write_json(output / "translation.json", {"rows": [
                {"id": "u1", "translation_ru": "Привет"},
                {"id": "u2", "translation_ru": "VIP"},
                {"id": "u3", "translation_ru": "Переходите в WhatsApp"},
                {"id": "u4", "translation_ru": "Обычная реплика"},
            ]})
            write_json(output / "providers" / "agy_gemini" / "visual_cta_analysis.json", {"tasks": [{"row_id": "u2", "source_mentions": []}]})
            write_json(output / "delivery_screenshot_proof.json", {"deliveries": [{"delivery_id": "d1", "status": "Не подтверждено"}]})
            write_json(output / "google_sheet_manifest.json", {
                "spreadsheet_url": "https://docs.google.com/spreadsheets/d/sheet",
                "row_links": {
                    row["id"]: {"url": f"https://docs.google.com/spreadsheets/d/sheet#gid=1&range=B{index}"}
                    for index, row in enumerate(utterances, start=2)
                },
            })
            source = {"file_name": "stream.mp4", "folder_name": "folder", "drive_file_url": "https://drive.google.com/file/d/f", "created_time": "2026-09-03T12:00:00Z"}

            with patch("stream_quality.manager_report.create_manager_brief", return_value=("brief", {"provider": "agy"})) as create_brief:
                report = build_manager_report(output, source)

        kwargs = create_brief.call_args.kwargs
        self.assertEqual(set(kwargs["time_urls"]), {"[00:00]", "[01:00]", "[02:00]"})
        self.assertNotIn("[03:00]", kwargs["time_urls"])
        self.assertEqual(kwargs["compliance_evidence"][0]["translation_ru"], "Переходите в WhatsApp")
        self.assertEqual(report["stop_words"], [{"entity": "WhatsApp", "count": 1, "row_ids": ["u3"], "times": [{"time": "02:00", "row_id": "u3"}]}])
        self.assertIn("СТОП-СЛОВА · 1", report["rich_html"])
        self.assertLess(report["rich_html"].index("ВЗАИМОДЕЙСТВИЕ"), report["rich_html"].index("СТОП-СЛОВА · 1"))
        self.assertIn("Пропущено: профиль, ссылка на VIP и действие в Telegram", report["rich_html"])
        self.assertNotIn("ФР   /Ч", report["rich_html"])
        self.assertIn("<b>Стример:</b> folder", report["rich_html"])
        self.assertNotIn("<b>Папка:</b>", report["rich_html"])


if __name__ == "__main__":
    unittest.main()
