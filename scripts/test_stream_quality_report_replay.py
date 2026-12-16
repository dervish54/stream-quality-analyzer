import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from stream_quality.report_builder_python import HEADERS
from stream_quality.report_replay import build_replay_artifacts


class StreamQualityReportReplayTests(unittest.TestCase):
    def test_imports_xlsx_and_keeps_links_only_for_significant_rows(self):
        from openpyxl import Workbook

        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            xlsx = root / "report.xlsx"
            workbook = Workbook()
            summary = workbook.active
            summary.title = "Итог"
            summary.cell(5, 1, 1)
            summary.cell(5, 2, 1)
            summary.cell(5, 3, 120)
            summary.cell(5, 4, 180)
            summary.cell(5, 5, 0)
            sheet = workbook.create_sheet("Транскрипт")
            sheet.append(HEADERS)
            values = [
                "u0001", "[00:01:00-00:01:02]", "Streamer: Ссылка в VIP", "Перевод",
                "cta", "quote", "", "", "", "", False, "", "setup-1", "RESULT", "setup quote",
                "delivery-1", "Полный", "Полностью подтверждено", "tiktok_profile,profile_link,vip_access,telegram_destination,required_action", "none", "", "", "", "", "money_result_amount", "2500 USD",
            ]
            sheet.append(values)
            workbook.save(xlsx)

            with patch("stream_quality.report_replay.build_manager_report", return_value={"rich_html": "<p>ok</p>"}):
                result = build_replay_artifacts(
                    xlsx,
                    root / "output",
                    sheet_url="https://docs.google.com/spreadsheets/d/sheet/edit#gid=42",
                    source={"drive_file_id": "drive-1", "file_name": "stream.mp4"},
                    duration_minutes=30,
                )

            self.assertEqual(result["rows"], 1)
            self.assertEqual(result["significant_rows"], 1)
            manifest = (root / "output" / "google_sheet_manifest.json").read_text(encoding="utf-8")
            self.assertIn("B2", manifest)
            self.assertIn("gid=42", manifest)


if __name__ == "__main__":
    unittest.main()
