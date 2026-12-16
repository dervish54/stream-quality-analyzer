#!/usr/bin/env python3
import html
import re
from html.parser import HTMLParser
from urllib.parse import urlsplit


TAG_ALIASES = {
    "strong": "b",
    "em": "i",
    "ins": "u",
    "strike": "s",
    "del": "s",
}
ALLOWED_TAGS = {
    "b",
    "i",
    "u",
    "s",
    "code",
    "pre",
    "blockquote",
    "a",
}


def _safe_http_url(value):
    candidate = html.unescape(str(value or "")).strip()
    if not candidate or any(ord(char) < 32 for char in candidate):
        return None
    parsed = urlsplit(candidate)
    if parsed.scheme.lower() not in {"http", "https"} or not parsed.netloc:
        return None
    return candidate


def utf16_length(text):
    return len(str(text).encode("utf-16-le")) // 2


def _normalized_tag(tag):
    tag = str(tag or "").lower()
    return TAG_ALIASES.get(tag, tag)


class _TelegramHTMLParser(HTMLParser):
    def __init__(self):
        super().__init__(convert_charrefs=True)
        self.events = []
        self.stack = []

    def handle_starttag(self, tag, attrs):
        tag = _normalized_tag(tag)
        if tag == "br":
            self.handle_data("\n")
            return
        if tag not in ALLOWED_TAGS:
            return
        if tag == "a":
            href = next(
                (value for name, value in attrs if str(name).lower() == "href"),
                None,
            )
            href = _safe_http_url(href)
            if href is None:
                return
            open_markup = f'<a href="{html.escape(href, quote=True)}">'
        elif tag == "blockquote":
            expandable = any(
                str(name or "").lower() == "expandable" for name, _value in attrs
            )
            open_markup = "<blockquote expandable>" if expandable else "<blockquote>"
        else:
            open_markup = f"<{tag}>"
        token = {
            "kind": "open",
            "tag": tag,
            "markup": open_markup,
            "close_markup": f"</{tag}>",
        }
        self.events.append(token)
        self.stack.append(token)

    def handle_startendtag(self, tag, attrs):
        if _normalized_tag(tag) == "br":
            self.handle_data("\n")

    def handle_endtag(self, tag):
        tag = _normalized_tag(tag)
        matching_index = next(
            (
                index
                for index in range(len(self.stack) - 1, -1, -1)
                if self.stack[index]["tag"] == tag
            ),
            None,
        )
        if matching_index is None:
            return
        while len(self.stack) > matching_index:
            opened = self.stack.pop()
            self.events.append(
                {
                    "kind": "close",
                    "tag": opened["tag"],
                    "markup": opened["close_markup"],
                }
            )

    def handle_data(self, data):
        if not data:
            return
        self.events.append(
            {
                "kind": "text",
                "text": data,
                "markup": html.escape(data, quote=False),
            }
        )

    def finish(self):
        self.close()
        while self.stack:
            opened = self.stack.pop()
            self.events.append(
                {
                    "kind": "close",
                    "tag": opened["tag"],
                    "markup": opened["close_markup"],
                }
            )
        return self.events


def parse_telegram_html(source):
    parser = _TelegramHTMLParser()
    parser.feed(str(source or ""))
    return parser.finish()


def sanitize_telegram_html(source):
    return "".join(event["markup"] for event in parse_telegram_html(source))


def strip_telegram_blockquotes(source):
    """Remove blockquote containers while preserving their safe inner markup."""
    return "".join(
        event["markup"]
        for event in parse_telegram_html(source)
        if not (
            event["kind"] in {"open", "close"} and event.get("tag") == "blockquote"
        )
    )


class _MarkupTokens:
    def __init__(self, source):
        prefix = "\ue000TGMD"
        while prefix in str(source or ""):
            prefix += "X"
        self.prefix = prefix
        self.values = []

    def add(self, markup):
        token = f"{self.prefix}{len(self.values)}\ue001"
        self.values.append((token, str(markup)))
        return token

    def restore(self, text):
        rendered = str(text)
        for token, markup in self.values:
            rendered = rendered.replace(token, markup)
        return rendered


def _protect_markdown_code(source, tokens):
    lines = str(source or "").splitlines(keepends=True)
    protected = []
    index = 0
    while index < len(lines):
        line = lines[index]
        content = line.rstrip("\r\n")
        opening = re.match(r"^[ \t]{0,3}(`{3,}|~{3,})[^\r\n]*$", content)
        if not opening:
            protected.append(line)
            index += 1
            continue

        fence = opening.group(1)
        fence_char = re.escape(fence[0])
        closing_re = re.compile(
            rf"^[ \t]{{0,3}}{fence_char}{{{len(fence)},}}[ \t]*$"
        )
        closing_index = index + 1
        while closing_index < len(lines):
            closing_content = lines[closing_index].rstrip("\r\n")
            if closing_re.match(closing_content):
                break
            closing_index += 1
        if closing_index >= len(lines):
            protected.append(line)
            index += 1
            continue

        code = "".join(lines[index + 1 : closing_index]).rstrip("\r\n")
        newline = "\n" if lines[closing_index].endswith(("\n", "\r")) else ""
        protected.append(tokens.add(f"<pre>{html.escape(code, quote=False)}</pre>") + newline)
        index = closing_index + 1

    text = "".join(protected)

    def protect_inline_code(match):
        return tokens.add(
            "<code>" + html.escape(match.group(1), quote=False) + "</code>"
        )

    return re.sub(r"(?<!`)`([^`\n]*?)`(?!`)", protect_inline_code, text)


def _render_markdown_inline(source, tokens):
    text = html.escape(str(source or ""), quote=False)

    def protect_escape(match):
        return tokens.add(html.escape(match.group(1), quote=False))

    text = re.sub(r"\\([\\`*{}\[\]()#+\-.!_>~])", protect_escape, text)

    def render_link(match):
        href = _safe_http_url(match.group(2))
        if href is None:
            return match.group(0)
        label = match.group(1)
        return tokens.add(
            f'<a href="{html.escape(href, quote=True)}">{label}</a>'
        )

    text = re.sub(
        r"\[([^\]\n]+)\]\((https?://[^\s<>()]+)\)",
        render_link,
        text,
        flags=re.IGNORECASE,
    )
    text = re.sub(
        r"\*\*\*(?=\S)([^\n]*?\S)([ \t]*)\*\*\*",
        r"<b><i>\1</i></b>\2",
        text,
    )
    text = re.sub(
        r"___(?=\S)([^\n]*?\S)([ \t]*)___",
        r"<b><i>\1</i></b>\2",
        text,
    )
    text = re.sub(
        r"\*\*(?=\S)([^\n]*?\S)([ \t]*)\*\*",
        r"<b>\1</b>\2",
        text,
    )
    text = re.sub(
        r"__(?=\S)([^\n]*?\S)([ \t]*)__",
        r"<b>\1</b>\2",
        text,
    )
    text = re.sub(
        r"~~(?=\S)([^\n]*?\S)([ \t]*)~~",
        r"<s>\1</s>\2",
        text,
    )
    text = re.sub(
        r"(?<!\*)\*(?=\S)([^*\n]*?\S)([ \t]*)\*(?!\*)",
        r"<i>\1</i>\2",
        text,
    )
    text = re.sub(
        r"(?<![\w_])_(?=\S)([^_\n]*?\S)([ \t]*)_(?![\w_])",
        r"<i>\1</i>\2",
        text,
    )
    return text


def _render_markdown_blocks(source, tokens):
    rendered = []
    for line in str(source or "").splitlines(keepends=True):
        content = line.rstrip("\r\n")
        newline = line[len(content) :]
        heading = re.match(r"^[ \t]{0,3}#{1,6}[ \t]+(.+?)[ \t]*#*[ \t]*$", content)
        quote = re.match(r"^[ \t]{0,3}>[ \t]?(.*)$", content)
        bullet = re.match(r"^([ \t]{0,3})[-+*][ \t]+(.+)$", content)
        horizontal_rule = re.match(
            r"^[ \t]{0,3}(?:\*[ \t]*){3,}$|"
            r"^[ \t]{0,3}(?:-[ \t]*){3,}$|"
            r"^[ \t]{0,3}(?:_[ \t]*){3,}$",
            content,
        )
        if heading:
            body = "<b>" + _render_markdown_inline(heading.group(1), tokens) + "</b>"
        elif quote:
            body = (
                "<blockquote>"
                + _render_markdown_inline(quote.group(1), tokens)
                + "</blockquote>"
            )
        elif horizontal_rule:
            body = "\u2500" * 20
        elif bullet:
            body = (
                bullet.group(1)
                + "\u2022 "
                + _render_markdown_inline(bullet.group(2), tokens)
            )
        else:
            body = _render_markdown_inline(content, tokens)
        rendered.append(body + newline)
    return "".join(rendered)


def markdown_to_telegram_html(source):
    """Render untrusted mixed Markdown/HTML as Telegram-safe HTML."""
    source = str(source or "")
    tokens = _MarkupTokens(source)
    code_protected = _protect_markdown_code(source, tokens)
    sanitized = sanitize_telegram_html(code_protected)

    text_with_tag_tokens = []
    literal_depth = 0
    for event in parse_telegram_html(sanitized):
        if event["kind"] == "text":
            if literal_depth:
                text_with_tag_tokens.append(tokens.add(event["markup"]))
            else:
                text_with_tag_tokens.append(event["text"])
        else:
            text_with_tag_tokens.append(tokens.add(event["markup"]))
            if event["kind"] == "open" and event["tag"] in {"code", "pre"}:
                literal_depth += 1
            elif (
                event["kind"] == "close"
                and event["tag"] in {"code", "pre"}
                and literal_depth
            ):
                literal_depth -= 1

    rendered = _render_markdown_blocks("".join(text_with_tag_tokens), tokens)
    return sanitize_telegram_html(tokens.restore(rendered))


def _prefix_index_for_utf16_limit(text, limit):
    if limit < 1:
        return 0
    low = 0
    high = len(text)
    while low < high:
        middle = (low + high + 1) // 2
        if utf16_length(text[:middle]) <= limit:
            low = middle
        else:
            high = middle - 1
    return low


def _soft_break_index(text, hard_limit):
    if hard_limit >= len(text):
        return hard_limit
    minimum = max(1, hard_limit // 2)
    candidates = []
    for separator in ("\n\n", "\n", " "):
        position = text.rfind(separator, minimum, hard_limit + 1)
        if position >= minimum and position + len(separator) <= hard_limit:
            candidates.append(position + len(separator))
    return max(candidates, default=hard_limit)


def split_telegram_html(source, max_units=3900):
    if not isinstance(max_units, int) or isinstance(max_units, bool) or max_units < 1:
        raise ValueError("max_units must be a positive integer")

    events = parse_telegram_html(source)
    chunks = []
    active = []
    parts = []
    visible_units = 0

    def finish_chunk():
        nonlocal parts, visible_units
        if visible_units < 1:
            return
        chunks.append(
            "".join(parts)
            + "".join(opened["close_markup"] for opened in reversed(active))
        )
        parts = [opened["markup"] for opened in active]
        visible_units = 0

    for event in events:
        if event["kind"] == "open":
            parts.append(event["markup"])
            active.append(event)
            continue
        if event["kind"] == "close":
            parts.append(event["markup"])
            if active and active[-1]["tag"] == event["tag"]:
                active.pop()
            continue

        remaining = event["text"]
        while remaining:
            capacity = max_units - visible_units
            if capacity < 1:
                finish_chunk()
                capacity = max_units
            hard_limit = _prefix_index_for_utf16_limit(remaining, capacity)
            if hard_limit < 1:
                finish_chunk()
                continue
            cut_at = _soft_break_index(remaining, hard_limit)
            piece = remaining[:cut_at]
            parts.append(html.escape(piece, quote=False))
            visible_units += utf16_length(piece)
            remaining = remaining[cut_at:]
            if remaining:
                finish_chunk()

    finish_chunk()
    return chunks


class _VisibleTextParser(HTMLParser):
    def __init__(self):
        super().__init__(convert_charrefs=True)
        self.parts = []

    def handle_data(self, data):
        self.parts.append(data)

    def handle_starttag(self, tag, attrs):
        if _normalized_tag(tag) == "br":
            self.parts.append("\n")

    def handle_startendtag(self, tag, attrs):
        if _normalized_tag(tag) == "br":
            self.parts.append("\n")


def telegram_html_visible_text(source):
    parser = _VisibleTextParser()
    parser.feed(str(source or ""))
    parser.close()
    return "".join(parser.parts)
