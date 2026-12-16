import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from scripts.telegram_html import telegram_html_visible_text
from stream_quality.core import AGYTextQualityFailure, PipelineError
from stream_quality.manager_brief import (
    _linkify_timecodes,
    _validate_manager_brief,
    build_manager_brief_prompt,
    create_manager_brief,
)


class StreamQualityManagerBriefTests(unittest.TestCase):
    def setUp(self):
        self.kpi = {
            "setup_total": 17,
            "delivery_total": 10,
            "delivery_full": 0,
            "delivery_visual_confirmed": 6,
        }
        self.time_urls = {"[06:41]": "https://docs.google.com/spreadsheets/d/example#gid=1&range=B10"}
        self.valid_brief = """🟢 <b>Темп:</b> Стример создал 17 сетапов. <b>Сохраняйте темп.</b>

🟡 <b>Использование:</b> В [06:41]:
<blockquote>Ведём 1:0 на табло.</blockquote>

Следующий сильный момент нужно сразу связать с VIP. <b>Показывайте маршрут.</b>

🟢 <b>Стоп-слова:</b> Нарушений нет.

🔴 <b>Итоговое требование:</b> Сохраняйте сильные стороны и исправьте маршрут CTA."""

    def test_prompt_has_plain_language_cadence_and_stop_words_contract(self):
        prompt = build_manager_brief_prompt(
            "<b>Current report</b>",
            self.kpi,
            allowed_event_timecodes=["[06:41]"],
            compliance_evidence=[],
        )

        self.assertIn("5 мин 41 с", prompt)
        self.assertIn("Stop words paragraph", prompt)
        self.assertIn("стример создал сетап", prompt)
        self.assertNotIn("`ЧАТ ≤2М`", prompt)
        self.assertIn("[06:41]", prompt)

    def test_brief_is_safe_html_and_bracketed_timecodes_are_linked(self):
        with tempfile.TemporaryDirectory() as temporary:
            with patch(
                "stream_quality.manager_brief.call_agy_text",
                return_value=(self.valid_brief, {"provider": "agy"}),
            ):
                brief, metadata = create_manager_brief(
                    output_dir=Path(temporary),
                    current_post="source",
                    kpi=self.kpi,
                    time_urls=self.time_urls,
                    compliance_evidence=[],
                )

        self.assertEqual(metadata["provider"], "agy")
        self.assertEqual(metadata["manager_brief_quality"]["state"], "valid")
        self.assertTrue(brief.startswith("17 setup → 10 CTA → 0 полных → 6 с визуальным подтверждением\n\n"))
        self.assertIn('<a href="https://docs.google.com/spreadsheets/d/example#gid=1&amp;range=B10">06:41</a>', brief)
        self.assertNotIn("<code>", brief)
        self.assertIn("Ведём 1:0 на табло", telegram_html_visible_text(brief))

    def test_only_bracketed_timecodes_are_linked(self):
        result = _linkify_timecodes(
            "Интервал 5:41, а событие [06:41].",
            self.time_urls,
        )
        self.assertEqual(
            result,
            "Интервал 5:41, а событие [06:41](https://docs.google.com/spreadsheets/d/example#gid=1&range=B10).",
        )

    def test_unknown_bracketed_timecode_is_rejected(self):
        with self.assertRaisesRegex(PipelineError, "Unknown event timecode"):
            _validate_manager_brief(
                self.valid_brief.replace("[06:41]", "[09:36]"),
                time_urls=self.time_urls,
                has_critical_compliance=False,
            )

    def test_code_format_and_internal_chat_kpi_are_rejected(self):
        for invalid in (
            self.valid_brief.replace("<b>Темп:</b>", "<code>Темп</code>"),
            self.valid_brief.replace("Стример создал 17 сетапов.", "ЧАТ ≤2М нарушен."),
        ):
            with self.assertRaises(PipelineError):
                _validate_manager_brief(
                    invalid,
                    time_urls=self.time_urls,
                    has_critical_compliance=False,
                )

    def test_quote_requires_colon_but_allows_html_or_emoji_after_quote(self):
        invalid = self.valid_brief.replace("В [06:41]:", "В [06:41]")
        with self.assertRaises(PipelineError):
            _validate_manager_brief(
                invalid,
                time_urls=self.time_urls,
                has_critical_compliance=False,
            )

        allowed_after_quote = self.valid_brief.replace(
            "\n\nСледующий сильный",
            "\n\n🟢 <b>Следующий сильный",
        ).replace("момент нужно", "момент</b> нужно")
        _validate_manager_brief(
            allowed_after_quote,
            time_urls=self.time_urls,
            has_critical_compliance=False,
        )

    def test_critical_compliance_requires_red_stop_words_paragraph(self):
        critical = [{"row_id": "u0001", "time": "06:41", "translation_ru": "WhatsApp"}]
        red_brief = self.valid_brief.replace(
            "🟢 <b>Стоп-слова:</b> Нарушений нет.",
            "🔴 <b>Стоп-слова:</b> Уберите WhatsApp.",
        )
        self.assertIn(
            "Стоп-слова",
            _validate_manager_brief(
                red_brief,
                time_urls=self.time_urls,
                has_critical_compliance=bool(critical),
            ),
        )

    def test_inflected_stop_words_heading_is_accepted(self):
        brief = self.valid_brief.replace("Стоп-слова", "Контроль стоп-слов")
        _validate_manager_brief(
            brief,
            time_urls=self.time_urls,
            has_critical_compliance=False,
        )

    def test_accepts_only_missing_final_and_green_policy_as_degraded(self):
        degraded = self.valid_brief.replace("🟢 <b>Стоп-слова:</b>", "🟡 <b>Стоп-слова:</b>").replace(
            "\n\n🔴 <b>Итоговое требование:</b> Сохраняйте сильные стороны и исправьте маршрут CTA.", "",
        )
        failure = AGYTextQualityFailure("brief", ["quality validation"], degraded, {"attempt": 3})
        with tempfile.TemporaryDirectory() as temporary, patch("stream_quality.manager_brief.call_agy_text", side_effect=failure):
            brief, metadata = create_manager_brief(
                output_dir=Path(temporary), current_post="source", kpi=self.kpi,
                time_urls=self.time_urls, compliance_evidence=[],
            )
        self.assertIn("Стоп-слова", brief)
        self.assertEqual(metadata["manager_brief_quality"]["state"], "degraded")
        self.assertEqual(
            metadata["manager_brief_quality"]["accepted_validation_codes"],
            ["missing_final_instruction", "missing_green_no_violations_paragraph"],
        )


if __name__ == "__main__":
    unittest.main()
