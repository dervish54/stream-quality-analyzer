import unittest

from stream_quality.manager_report import _compose_rich_html


class StreamQualityManagerReportLayoutTests(unittest.TestCase):
    def test_metadata_precedes_brief_and_brief_precedes_main_metrics(self):
        rendered = _compose_rich_html(
            "<p>TECHNICAL</p>",
            "🟢 MANAGER BRIEF",
            "MAIN METRICS",
            ["<details><summary>DETAILS</summary>BODY</details>"],
        )

        self.assertLess(rendered.index("TECHNICAL"), rendered.index("MANAGER BRIEF"))
        self.assertLess(rendered.index("MANAGER BRIEF"), rendered.index("MAIN METRICS"))
        self.assertLess(rendered.index("MAIN METRICS"), rendered.index("DETAILS"))

    def test_manager_brief_newlines_become_rich_html_line_breaks(self):
        rendered = _compose_rich_html(
            "<p>TECHNICAL</p>",
            "🟢 First paragraph\n\n🔴 Second paragraph",
            "MAIN METRICS",
            [],
        )

        self.assertIn("🟢 First paragraph<br><br>🔴 Second paragraph", rendered)

    def test_format_duration(self):
        from stream_quality.manager_report import _format_duration
        self.assertEqual(_format_duration(92.5), "1 ч 32 мин")
        self.assertEqual(_format_duration(45.0), "45 мин")
        self.assertEqual(_format_duration(120.0), "2 ч")

    def test_format_missing_group_name(self):
        from stream_quality.manager_report import _format_missing_group_name
        self.assertEqual(_format_missing_group_name(("ПР",)), "профиль")
        self.assertEqual(_format_missing_group_name(("VIP", "ТГ")), "ссылка на VIP и Telegram")
        self.assertEqual(_format_missing_group_name(("ПР", "VIP", "ТГ", "Д")), "профиль, ссылка на VIP, Telegram и действие в Telegram")

    def test_two_column_table_formatting(self):
        from stream_quality.manager_report import _table
        from stream_quality.manager_report import _two_column_header
        table = _table("ВЗАИМОДЕЙСТВИЕ", _two_column_header("ТИП", "N"), [("ЛАЙК", 12), ("ПОДПИСКА", 5)])
        self.assertIn(_two_column_header("ТИП", "N"), table)
        self.assertIn(f"{'ЛАЙК':<15}{12:>5}", table)
        self.assertIn(f"{'ПОДПИСКА':<15}{5:>5}", table)
        for line in table.splitlines():
            self.assertLessEqual(len(line), 22)

    def test_audience_contact_cadence_uses_opening_and_closing_gaps(self):
        from stream_quality.manager_report import _audience_contact_cadence

        utterances = {
            "a": {"start": 20, "end": 30},
            "b": {"start": 130, "end": 140},
            "c": {"start": 250, "end": 260},
        }
        green = _audience_contact_cadence(
            [{"id": "a"}, {"id": "b"}, {"id": "c"}], utterances, 360
        )
        red = _audience_contact_cadence([{"id": "a"}], utterances, 360)

        self.assertEqual(green["count"], 3)
        self.assertEqual(green["max_gap_seconds"], 110)
        self.assertTrue(green["meets_two_minute_cadence"])
        self.assertEqual(red["max_gap_seconds"], 330)
        self.assertFalse(red["meets_two_minute_cadence"])

    def test_main_frame_has_no_emoji_and_preserves_width(self):
        from stream_quality.manager_report import _frame

        rendered = _frame("ГЛАВНОЕ", [
            ("SETUP СР.", "02:49"),
            ("CTA СР.", "05:09"),
            ("НЕГАТИВ СР.", "—"),
            ("ЧАТ МАКС.", "02:20"),
        ])

        self.assertIn("SETUP СР.", rendered)
        self.assertIn("CTA СР.", rendered)
        self.assertIn("НЕГАТИВ СР.", rendered)
        self.assertIn("ЧАТ МАКС.", rendered)
        self.assertNotIn("🟢", rendered)
        self.assertNotIn("🔴", rendered)
        self.assertTrue(all(len(line) == 22 for line in rendered.splitlines()))

    def test_significant_rows_exclude_translation_only_rows(self):
        from stream_quality.manager_report import collect_significant_row_ids

        rows = collect_significant_row_ids(
            cta_rows=[
                {"id": "cta", "cta_setup": 1, "cta_delivery": "Нет"},
                {"id": "plain", "cta_setup": 0, "cta_delivery": "Нет"},
            ],
            negative_rows=[{"id": "negative", "is_negative": 1}],
            interaction_rows=[{"id": "interaction", "interaction_types": ["greeting"]}],
            benefit_rows=[{"id": "benefit", "vip_benefits": ["free_access"]}],
            compliance_rows=[{"id": "compliance", "topics": ["other_messenger"], "entities": ["WhatsApp"]}],
            events={"setups": [{"rows": ["event"]}], "deliveries": []},
            visual={"tasks": [{"row_id": "visual", "source_mentions": [{"row_id": "visual-source"}]}]},
        )

        self.assertEqual(
            rows,
            {"cta", "negative", "interaction", "benefit", "compliance", "event", "visual", "visual-source"},
        )
        self.assertNotIn("plain", rows)


if __name__ == "__main__":
    unittest.main()
