"""Outbound-only Telegram Bot API client for stream-quality reports."""
from __future__ import annotations

import html
import json
import mimetypes
import re
import socket
import uuid
import urllib.error
import urllib.request
from pathlib import Path
from typing import Any

from scripts.telegram_html import (
    sanitize_telegram_html,
    split_telegram_html,
    telegram_html_visible_text,
    utf16_length,
)

from .core import PipelineError, get_secret


class TelegramDeliveryError(PipelineError):
    pass


class TelegramDeliveryUncertain(TelegramDeliveryError):
    pass


def _api_url(method: str) -> str:
    return f"https://api.telegram.org/bot{get_secret('TELEGRAM_BOT_TOKEN')}/{method}"


def _request(method: str, payload: dict[str, Any], *, timeout: int = 180) -> dict[str, Any]:
    request = urllib.request.Request(
        _api_url(method),
        data=json.dumps(payload, ensure_ascii=False).encode("utf-8"),
        headers={"Content-Type": "application/json"},
        method="POST",
    )
    try:
        with urllib.request.urlopen(request, timeout=timeout) as response:
            body = json.loads(response.read().decode("utf-8"))
    except urllib.error.HTTPError as exc:
        detail = exc.read().decode("utf-8", errors="replace")[:1000]
        if exc.code in {500, 502, 503, 504}:
            raise TelegramDeliveryUncertain(f"Telegram {method} response is uncertain: HTTP {exc.code}: {detail}") from exc
        raise TelegramDeliveryError(f"Telegram {method} HTTP {exc.code}: {detail}") from exc
    except (urllib.error.URLError, TimeoutError, socket.timeout, ConnectionError) as exc:
        raise TelegramDeliveryUncertain(f"Telegram {method} response is uncertain: {exc}") from exc
    except json.JSONDecodeError as exc:
        raise TelegramDeliveryUncertain(f"Telegram {method} returned invalid JSON") from exc
    if not body.get("ok"):
        raise TelegramDeliveryError(f"Telegram {method} rejected request: {body.get('description', 'unknown error')}")
    return body["result"]


def _multipart(fields: dict[str, str], path: Path) -> tuple[bytes, str]:
    boundary = "----stream-quality-" + uuid.uuid4().hex
    chunks: list[bytes] = []
    for key, value in fields.items():
        chunks.extend((
            f"--{boundary}\r\n".encode(),
            f'Content-Disposition: form-data; name="{key}"\r\n\r\n'.encode(),
            value.encode("utf-8"),
            b"\r\n",
        ))
    mime = mimetypes.guess_type(path.name)[0] or "application/octet-stream"
    chunks.extend((
        f"--{boundary}\r\n".encode(),
        f'Content-Disposition: form-data; name="document"; filename="{path.name}"\r\n'.encode(),
        f"Content-Type: {mime}\r\n\r\n".encode(),
        path.read_bytes(),
        f"\r\n--{boundary}--\r\n".encode(),
    ))
    return b"".join(chunks), f"multipart/form-data; boundary={boundary}"


def _send_document_request(fields: dict[str, str], path: Path) -> dict[str, Any]:
    body, content_type = _multipart(fields, path)
    request = urllib.request.Request(
        _api_url("sendDocument"),
        data=body,
        headers={"Content-Type": content_type},
        method="POST",
    )
    try:
        with urllib.request.urlopen(request, timeout=300) as response:
            result = json.loads(response.read().decode("utf-8"))
    except urllib.error.HTTPError as exc:
        detail = exc.read().decode("utf-8", errors="replace")[:1000]
        if exc.code in {500, 502, 503, 504}:
            raise TelegramDeliveryUncertain(f"Telegram sendDocument response is uncertain: HTTP {exc.code}: {detail}") from exc
        raise TelegramDeliveryError(f"Telegram sendDocument HTTP {exc.code}: {detail}") from exc
    except (urllib.error.URLError, TimeoutError, socket.timeout, ConnectionError) as exc:
        raise TelegramDeliveryUncertain(f"Telegram sendDocument response is uncertain: {exc}") from exc
    if not result.get("ok"):
        raise TelegramDeliveryError(f"Telegram sendDocument rejected request: {result.get('description', 'unknown error')}")
    return result["result"]


def manager_html_to_telegram(source: str) -> str:
    """Flatten web details for ordinary Bot API messages.

    Full Stream Quality reports use ``sendRichMessage`` and retain their
    native ``<details>`` sections. This remains for plain-message fallbacks.
    """
    text = str(source or "")
    text = text.replace("</p>", "\n").replace("<p>", "")
    text = text.replace("<br>", "\n").replace("<br/>", "\n").replace("<br />", "\n")
    text = re.sub(
        r"<details>\s*<summary>(.*?)</summary>(.*?)</details>",
        lambda match: f"\n<b>{html.escape(re.sub(r'<[^>]+>', '', match.group(1)).strip())}</b>\n{match.group(2)}\n",
        text,
        flags=re.I | re.S,
    )
    return sanitize_telegram_html(text).strip()


def report_chunks(manager_html: str) -> list[str]:
    rendered = manager_html_to_telegram(manager_html)
    chunks = split_telegram_html(rendered, max_units=3900)
    if not chunks:
        raise TelegramDeliveryError("manager report is empty")
    for chunk in chunks:
        if utf16_length(telegram_html_visible_text(chunk)) > 4096:
            raise TelegramDeliveryError("Telegram report chunk exceeds 4096 UTF-16 units")
    return chunks


def verify_destination(chat_id: int, *, thread_id: int | None = None) -> dict[str, Any]:
    """Verify that the bot can see the configured destination without posting."""
    chat = _request("getChat", {"chat_id": chat_id})
    if thread_id is not None and str(chat.get("type") or "") not in {"supergroup"}:
        raise TelegramDeliveryError(
            "destination_thread_id requires a Telegram supergroup with topics"
        )
    return {
        "chat_id": int(chat.get("id") or chat_id),
        "title": str(chat.get("title") or ""),
        "type": str(chat.get("type") or ""),
        "thread_id": thread_id,
    }


def send_message(chat_id: int, text: str, *, thread_id: int | None = None, reply_to: int | None = None) -> int:
    payload: dict[str, Any] = {
        "chat_id": chat_id,
        "text": text,
        "parse_mode": "HTML",
        "disable_web_page_preview": True,
    }
    if thread_id is not None:
        payload["message_thread_id"] = thread_id
    if reply_to is not None:
        payload["reply_parameters"] = {"message_id": reply_to, "allow_sending_without_reply": True}
    return int(_request("sendMessage", payload)["message_id"])


def send_rich_message(chat_id: int, rich_html: str, *, thread_id: int | None = None) -> int:
    """Send a Telegram Rich Message, preserving native ``<details>`` sections."""
    payload: dict[str, Any] = {
        "chat_id": chat_id,
        "rich_message": {"html": str(rich_html or ""), "skip_entity_detection": True},
    }
    if thread_id is not None:
        payload["message_thread_id"] = thread_id
    return int(_request("sendRichMessage", payload)["message_id"])


def send_document(chat_id: int, path: Path, *, thread_id: int | None = None, reply_to: int | None = None) -> int:
    fields = {"chat_id": str(chat_id), "caption": "Полный XLSX-отчёт"}
    if thread_id is not None:
        fields["message_thread_id"] = str(thread_id)
    if reply_to is not None:
        fields["reply_parameters"] = json.dumps({"message_id": reply_to, "allow_sending_without_reply": True})
    return int(_send_document_request(fields, path)["message_id"])
