#!/usr/bin/env python3
import unittest

from scripts.telegram_html import (
    markdown_to_telegram_html,
    sanitize_telegram_html,
    split_telegram_html,
    strip_telegram_blockquotes,
    telegram_html_visible_text,
    utf16_length,
)


class TelegramHTMLTests(unittest.TestCase):
    def test_converts_markdown_and_preserves_supported_html(self):
        source = (
            "**bold** and *italic* and ~~strike~~; "
            "<b>existing Q&A</b>; <script>unsafe but visible</script>"
        )

        rendered = markdown_to_telegram_html(source)

        self.assertEqual(
            rendered,
            (
                "<b>bold</b> and <i>italic</i> and <s>strike</s>; "
                "<b>existing Q&amp;A</b>; unsafe but visible"
            ),
        )
        self.assertNotIn("<script>", rendered)

    def test_markdown_code_is_literal_and_escaped(self):
        source = (
            "`**inline** <b>tag</b>`\n\n"
            "```html\n<b>block</b> & data\n```\n\n"
            "<code>**existing HTML code**</code>"
        )

        rendered = markdown_to_telegram_html(source)

        self.assertEqual(
            rendered,
            (
                "<code>**inline** &lt;b&gt;tag&lt;/b&gt;</code>\n\n"
                "<pre>&lt;b&gt;block&lt;/b&gt; &amp; data</pre>\n\n"
                "<code>**existing HTML code**</code>"
            ),
        )
        self.assertEqual(
            telegram_html_visible_text(rendered),
            (
                "**inline** <b>tag</b>\n\n<b>block</b> & data\n\n"
                "**existing HTML code**"
            ),
        )

    def test_converts_blocks_and_only_safe_http_links(self):
        source = (
            "# Report\n"
            "- item **bold**\n"
            "> quoted\n"
            "---\n"
            "[safe](https://example.com/a?x=1&y=2) "
            "[unsafe](javascript:alert(1))"
        )

        rendered = markdown_to_telegram_html(source)

        self.assertIn("<b>Report</b>", rendered)
        self.assertIn("\u2022 item <b>bold</b>", rendered)
        self.assertIn("<blockquote>quoted</blockquote>", rendered)
        self.assertIn("\u2500" * 20, rendered)
        self.assertIn(
            '<a href="https://example.com/a?x=1&amp;y=2">safe</a>',
            rendered,
        )
        self.assertIn("[unsafe](javascript:alert(1))", rendered)
        self.assertNotIn('href="javascript:', rendered)

    def test_malformed_and_escaped_markdown_remains_literal(self):
        source = r"**unclosed and \*literal\* and name_with_underscores"

        rendered = markdown_to_telegram_html(source)

        self.assertEqual(
            telegram_html_visible_text(rendered),
            "**unclosed and *literal* and name_with_underscores",
        )
        self.assertNotIn("<b>", rendered)
        self.assertNotIn("<i>", rendered)

    def test_markdown_formatting_survives_chunking(self):
        rendered = markdown_to_telegram_html("**" + ("Q&A evidence " * 700) + "**")

        chunks = split_telegram_html(rendered, max_units=3900)

        self.assertGreater(len(chunks), 1)
        self.assertTrue(
            all(chunk.startswith("<b>") and chunk.rstrip().endswith("</b>") for chunk in chunks)
        )
        self.assertEqual(
            "".join(telegram_html_visible_text(chunk) for chunk in chunks),
            telegram_html_visible_text(rendered),
        )

    def test_sanitizes_supported_markup_and_escapes_plain_ampersand(self):
        source = "<strong>Q&A</strong> <script>ignored tag, kept text</script>"

        rendered = sanitize_telegram_html(source)

        self.assertEqual(
            rendered,
            "<b>Q&amp;A</b> ignored tag, kept text",
        )
        self.assertEqual(telegram_html_visible_text(rendered), "Q&A ignored tag, kept text")

    def test_preserves_only_expandable_attribute_for_blockquotes(self):
        rendered = sanitize_telegram_html(
            '<blockquote expandable class="unsafe" onclick="bad()">Summary</blockquote>'
        )

        self.assertEqual(
            rendered,
            "<blockquote expandable>Summary</blockquote>",
        )

    def test_strip_blockquotes_preserves_safe_inner_markup(self):
        rendered = strip_telegram_blockquotes(
            "<blockquote expandable><b>Summary</b> &amp; details</blockquote>"
        )

        self.assertEqual(rendered, "<b>Summary</b> &amp; details")

    def test_closes_malformed_nested_tags(self):
        rendered = sanitize_telegram_html("<b>bold <i>italic</b> plain")

        self.assertEqual(rendered, "<b>bold <i>italic</i></b> plain")
        self.assertEqual(telegram_html_visible_text(rendered), "bold italic plain")

    def test_split_reopens_formatting_and_preserves_visible_text(self):
        source = "<b>" + ("Q&A 😀 evidence " * 700) + "</b>"

        chunks = split_telegram_html(source, max_units=3900)

        self.assertGreater(len(chunks), 1)
        self.assertTrue(all(chunk.startswith("<b>") and chunk.endswith("</b>") for chunk in chunks))
        self.assertTrue(
            all(utf16_length(telegram_html_visible_text(chunk)) <= 3900 for chunk in chunks)
        )
        self.assertEqual(
            "".join(telegram_html_visible_text(chunk) for chunk in chunks),
            telegram_html_visible_text(sanitize_telegram_html(source)),
        )

    def test_split_does_not_break_emoji_at_limit(self):
        chunks = split_telegram_html("😀" * 10, max_units=3)

        self.assertEqual([telegram_html_visible_text(chunk) for chunk in chunks], ["😀"] * 10)
        self.assertTrue(
            all(utf16_length(telegram_html_visible_text(chunk)) <= 3 for chunk in chunks)
        )

    def test_empty_input_has_no_chunks(self):
        self.assertEqual(split_telegram_html(""), [])

    def test_rejects_invalid_limit(self):
        for value in (0, -1, True, 1.5):
            with self.subTest(value=value):
                with self.assertRaises(ValueError):
                    split_telegram_html("text", max_units=value)


if __name__ == "__main__":
    unittest.main()
