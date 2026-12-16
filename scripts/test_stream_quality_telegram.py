import unittest
from unittest.mock import patch

from stream_quality.telegram import TelegramDeliveryError, manager_html_to_telegram, report_chunks, send_rich_message, verify_destination


class StreamQualityTelegramTests(unittest.TestCase):
    def test_flattens_web_details_for_ordinary_message_fallback(self):
        rendered = manager_html_to_telegram("<details><summary>Section</summary><p>Body <b>text</b></p></details>")
        self.assertNotIn("<blockquote", rendered)
        self.assertIn("<b>Section</b>", rendered)
        self.assertIn("<b>text</b>", rendered)
        self.assertNotIn("details", rendered)

    def test_fallback_keeps_detail_contents_without_native_details(self):
        rendered = manager_html_to_telegram(
            "<details><summary>Section</summary><pre>Grid</pre><blockquote>Quote</blockquote></details>"
        )
        self.assertEqual(rendered.count("<blockquote"), 1)
        self.assertIn("<pre>", rendered)
        self.assertIn("Grid", rendered)
        self.assertIn("Quote", rendered)

    def test_sends_rich_message_with_native_details(self):
        with patch("stream_quality.telegram._request", return_value={"message_id": 77}) as request:
            message_id = send_rich_message(-1001, "<details><summary>Section</summary><p>Body</p></details>")
        self.assertEqual(message_id, 77)
        request.assert_called_once_with("sendRichMessage", {
            "chat_id": -1001,
            "rich_message": {"html": "<details><summary>Section</summary><p>Body</p></details>", "skip_entity_detection": True},
        })

    def test_splits_long_report(self):
        chunks = report_chunks("<p>" + ("word " * 2000) + "</p>")
        self.assertGreater(len(chunks), 1)

    def test_verifies_destination_without_sending_a_message(self):
        with patch("stream_quality.telegram._request", return_value={"id": -1001, "title": "Reports", "type": "supergroup"}) as request:
            result = verify_destination(-1001, thread_id=7)
        self.assertEqual(result["title"], "Reports")
        request.assert_called_once_with("getChat", {"chat_id": -1001})

    def test_rejects_topic_for_non_supergroup_destination(self):
        with patch("stream_quality.telegram._request", return_value={"id": -1001, "type": "group"}):
            with self.assertRaises(TelegramDeliveryError):
                verify_destination(-1001, thread_id=7)


if __name__ == "__main__":
    unittest.main()
