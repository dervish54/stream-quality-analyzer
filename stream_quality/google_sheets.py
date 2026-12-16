"""Publish a finished workbook as a native Google Sheet and expose row links.

This module owns the service-account credential parsing and intentionally never
writes the credential payload or API authorization headers to project logs.
"""
from __future__ import annotations

from pathlib import Path
import re
from typing import Any

from .core import PipelineError, get_environment, google_service_account_info, read_json, sha256_path, write_json


GOOGLE_SHEETS_MIME = "application/vnd.google-apps.spreadsheet"
XLSX_MIME = "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet"
DEFAULT_EDITORS = ("editor1@example.invalid", "editor2@example.invalid")


def _settings(root: Path) -> dict[str, Any]:
    configured = get_environment("STREAM_QUALITY_GOOGLE_SHEETS_EDITORS")
    if not configured:
        return {"editors": list(DEFAULT_EDITORS)}
    return {"editors": [item.strip() for item in configured.split(",") if item.strip()]}


def _credentials(root: Path):
    """Use the same in-memory service account as the Telegram bot."""
    info = google_service_account_info()
    if info is None:
        raise PipelineError("Google Sheets requires GOOGLE_service_account")
    try:
        from google.oauth2.service_account import Credentials
    except ImportError as exc:  # pragma: no cover - environment prerequisite
        raise PipelineError("Google API dependencies are unavailable") from exc
    return Credentials.from_service_account_info(
        info,
        scopes=["https://www.googleapis.com/auth/drive", "https://www.googleapis.com/auth/spreadsheets"],
    )


def _services(root: Path):
    try:
        from googleapiclient.discovery import build
    except ImportError as exc:  # pragma: no cover - environment prerequisite
        raise PipelineError("Google API dependencies are unavailable") from exc
    credentials = _credentials(root)
    return (
        build("drive", "v3", credentials=credentials, cache_discovery=False),
        build("sheets", "v4", credentials=credentials, cache_discovery=False),
    )


def _title(source: dict[str, Any], transcript_id: str) -> str:
    folder = str(source.get("folder_name") or "Стрим")
    file_name = str(source.get("file_name") or transcript_id)
    return f"{folder} — {file_name}"[:200]


def _editors(root: Path) -> tuple[str, ...]:
    configured = _settings(root).get("editors", list(DEFAULT_EDITORS))
    if not isinstance(configured, list):
        raise PipelineError("Google Sheets editors must be a list")
    emails = tuple(dict.fromkeys(str(item).strip().lower() for item in configured if str(item).strip()))
    if not emails:
        raise PipelineError("Google Sheets requires at least one editor")
    return emails


def _file_exists(drive: Any, file_id: str) -> bool:
    try:
        drive.files().get(fileId=file_id, fields="id,trashed", supportsAllDrives=True).execute()
        return True
    except Exception as exc:
        if getattr(getattr(exc, "resp", None), "status", None) == 404:
            return False
        raise


def _ensure_permissions(drive: Any, file_id: str, editors: tuple[str, ...]) -> None:
    existing = drive.permissions().list(
        fileId=file_id, fields="permissions(id,type,emailAddress,role)", supportsAllDrives=True,
    ).execute().get("permissions", [])
    existing_writers = {
        str(item.get("emailAddress") or "").lower()
        for item in existing
        if item.get("type") == "user" and item.get("role") in {"writer", "organizer", "fileOrganizer"}
    }
    for email in editors:
        if email in existing_writers:
            continue
        drive.permissions().create(
            fileId=file_id,
            body={"type": "user", "role": "writer", "emailAddress": email},
            sendNotificationEmail=False,
            supportsAllDrives=True,
        ).execute()


def _sheet_metadata(sheets: Any, spreadsheet_id: str) -> tuple[str, int]:
    value = sheets.spreadsheets().get(spreadsheetId=spreadsheet_id, fields="spreadsheetUrl,sheets.properties").execute()
    transcript = next((item["properties"] for item in value.get("sheets", []) if item.get("properties", {}).get("title") == "Транскрипт"), None)
    if transcript is None:
        raise PipelineError("Imported Google Sheet has no Транскрипт worksheet")
    return str(value.get("spreadsheetUrl") or f"https://docs.google.com/spreadsheets/d/{spreadsheet_id}/edit"), int(transcript["sheetId"])


def _spreadsheet_id(url: str) -> str:
    match = re.search(r"/spreadsheets/d/([A-Za-z0-9_-]+)", str(url or ""))
    if not match:
        raise PipelineError("Google Sheet URL does not contain a spreadsheet ID")
    return match.group(1)


def resolve_google_sheet_url(root: Path, url: str) -> str:
    """Return the canonical URL anchored to the generated Транскрипт sheet."""
    spreadsheet_id = _spreadsheet_id(url)
    _drive, sheets = _services(root)
    spreadsheet_url, gid = _sheet_metadata(sheets, spreadsheet_id)
    return f"{spreadsheet_url}#gid={gid}"


def export_google_sheet_xlsx(root: Path, url: str, destination: Path) -> Path:
    """Export a Google Sheet to XLSX using the shared service account."""
    try:
        from googleapiclient.discovery import build
    except ImportError as exc:  # pragma: no cover
        raise PipelineError("Google API dependencies are unavailable") from exc
    spreadsheet_id = _spreadsheet_id(url)
    drive, _sheets = _services(root)
    payload = drive.files().export(fileId=spreadsheet_id, mimeType=XLSX_MIME).execute()
    if not isinstance(payload, (bytes, bytearray)):
        raise PipelineError("Google Sheet export did not return XLSX bytes")
    destination.parent.mkdir(parents=True, exist_ok=True)
    destination.write_bytes(payload)
    return destination


def publish_review_workbook(root: Path, workbook: Path, *, title: str, editors: list[str] | tuple[str, ...] | None = None) -> str:
    """Upload a review workbook as a native Sheet and share it with editors."""
    if not workbook.is_file():
        raise PipelineError(f"Review workbook does not exist: {workbook}")
    try:
        from googleapiclient.http import MediaFileUpload
    except ImportError as exc:  # pragma: no cover
        raise PipelineError("Google API dependencies are unavailable") from exc
    drive, _sheets = _services(root)
    created = drive.files().create(
        body={"name": title[:200], "mimeType": GOOGLE_SHEETS_MIME},
        media_body=MediaFileUpload(str(workbook), mimetype=XLSX_MIME, resumable=False),
        fields="id,webViewLink", supportsAllDrives=True,
    ).execute()
    file_id = str(created.get("id") or "")
    if not file_id:
        raise PipelineError("Google Sheet review upload returned no file ID")
    _ensure_permissions(drive, file_id, tuple(editors or _editors(root)))
    return str(created.get("webViewLink") or f"https://docs.google.com/spreadsheets/d/{file_id}/edit")


def publish_google_sheet(
    root: Path,
    output_dir: Path,
    source: dict[str, Any],
    *,
    editors: list[str] | tuple[str, ...] | None = None,
) -> dict[str, Any]:
    """Create or reuse the native Sheet for an XLSX hash, share it, and map rows."""
    xlsx = output_dir / "unified_report.xlsx"
    row_map_path = output_dir / "report_row_map.json"
    if not xlsx.exists() or not row_map_path.exists():
        raise PipelineError("Google Sheet publishing requires unified_report.xlsx and report_row_map.json")
    xlsx_sha = sha256_path(xlsx)
    row_map = read_json(row_map_path)
    manifest_path = output_dir / "google_sheet_manifest.json"
    manifest = read_json(manifest_path) if manifest_path.exists() else {}
    drive, sheets = _services(root)
    spreadsheet_id = str(manifest.get("spreadsheet_id") or "")
    reuse = bool(spreadsheet_id and manifest.get("xlsx_sha256") == xlsx_sha and _file_exists(drive, spreadsheet_id))

    if not reuse:
        try:
            from googleapiclient.http import MediaFileUpload
        except ImportError as exc:  # pragma: no cover - environment prerequisite
            raise PipelineError("Google API dependencies are unavailable") from exc
        created = drive.files().create(
            body={"name": _title(source, str(row_map.get("transcript_id") or "stream")), "mimeType": GOOGLE_SHEETS_MIME},
            media_body=MediaFileUpload(str(xlsx), mimetype=XLSX_MIME, resumable=True),
            fields="id,webViewLink",
            supportsAllDrives=True,
        ).execute()
        spreadsheet_id = str(created["id"])
        manifest = {"spreadsheet_id": spreadsheet_id, "xlsx_sha256": xlsx_sha, "state": "created"}
        write_json(manifest_path, manifest)

    resolved_editors = (
        tuple(dict.fromkeys(str(item).strip().lower() for item in editors if str(item).strip()))
        if editors is not None
        else _editors(root)
    )
    if not resolved_editors:
        raise PipelineError("Google Sheets requires at least one editor")
    _ensure_permissions(drive, spreadsheet_id, resolved_editors)
    spreadsheet_url, gid = _sheet_metadata(sheets, spreadsheet_id)
    links: dict[str, dict[str, Any]] = {}
    for row_id, value in (row_map.get("rows") or {}).items():
        row_number = int(value["first_report_row"])
        cell = f"{row_map.get('timecode_column', 'B')}{row_number}"
        links[str(row_id)] = {
            "row": row_number,
            "cell": cell,
            "url": f"{spreadsheet_url}#gid={gid}&range={cell}",
        }
    manifest = {
        "version": "google-sheet-manifest-2026-08-29.1",
        "spreadsheet_id": spreadsheet_id,
        "spreadsheet_url": spreadsheet_url,
        "transcript_sheet_gid": gid,
        "xlsx_sha256": xlsx_sha,
        "editors": {email: "writer" for email in resolved_editors},
        "row_links": links,
    }
    write_json(manifest_path, manifest)
    return manifest
