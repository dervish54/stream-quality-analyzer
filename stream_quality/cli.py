"""Commands for scanner setup, worker operation and diagnostics."""
from __future__ import annotations

import argparse
import json
import os
import subprocess
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from .config import StreamQualityConfigError, load_config
from .core import PipelineError, get_environment
from .example_library import default_library_path, import_approved_workbook, write_candidates_workbook, write_library
from .job_store import FileJobStore
from .agy_accounts import account_status, configure_agy_accounts, reset_account, run_agy
from .scanner import backfill_since, initialize_snapshot, scan_once
from .runtime import agy_command, agy_environment
from .worker import StreamQualityWorker


def _defaults() -> tuple[Path, Path, Path]:
    repository_root = Path(__file__).resolve().parents[1]
    return (
        repository_root,
        repository_root / "stream_quality_config.json",
        repository_root / "runtime" / "stream_quality",
    )


def main() -> int:
    repository_root, default_config, default_runtime = _defaults()
    parser = argparse.ArgumentParser(description="Stream-quality Drive scanner and worker")
    parser.add_argument(
        "command",
        choices=("check-config", "preflight", "snapshot", "scan", "backfill", "status", "worker", "rerender-report", "retention-plan", "retention-apply", "agy-account-status", "agy-account-login", "agy-account-smoke", "agy-account-reset", "coach-candidates", "coach-library-import"),
    )
    parser.add_argument("--config", type=Path, default=default_config)
    parser.add_argument("--runtime-root", type=Path, default=default_runtime)
    parser.add_argument("--since-hours", type=float, default=24.0)
    parser.add_argument("--yes", action="store_true", help="Apply a backfill instead of only previewing candidates")
    parser.add_argument("--xlsx", type=Path)
    parser.add_argument("--google-sheet-url")
    parser.add_argument("--send-to", type=int)
    parser.add_argument("--send-document", action="store_true")
    parser.add_argument("--drive-file-id")
    parser.add_argument("--drive-file-url")
    parser.add_argument("--file-name")
    parser.add_argument("--folder-name")
    parser.add_argument("--fireflies-url")
    parser.add_argument("--transcript-id")
    parser.add_argument("--duration-minutes", type=float)
    parser.add_argument("--account")
    parser.add_argument("--output-dir", type=Path)
    parser.add_argument("--review-workbook", type=Path)
    parser.add_argument("--review-sheet-url")
    parser.add_argument("--publish-review-sheet", action="store_true")
    parser.add_argument("--coach-library", type=Path, default=default_library_path())
    args = parser.parse_args()
    os.environ.setdefault("STREAM_QUALITY_ENV_FILE", str(repository_root / ".env"))
    runtime_root = args.runtime_root.resolve()
    try:
        if args.command == "rerender-report":
            if not args.xlsx and not args.google_sheet_url:
                raise PipelineError("rerender-report requires --xlsx or --google-sheet-url")
            if not args.google_sheet_url:
                raise PipelineError("rerender-report requires --google-sheet-url for linked timecodes")
            from .google_sheets import export_google_sheet_xlsx, resolve_google_sheet_url
            from .report_replay import replay_report
            sheet_url = resolve_google_sheet_url(runtime_root, args.google_sheet_url)
            replay_root = runtime_root / "report_replays" / datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
            xlsx_path = args.xlsx.resolve() if args.xlsx else replay_root / "source.xlsx"
            if not args.xlsx:
                export_google_sheet_xlsx(runtime_root, args.google_sheet_url, xlsx_path)
            source = {
                "drive_file_id": args.drive_file_id or "",
                "drive_file_url": args.drive_file_url or "",
                "file_name": args.file_name or "Report replay",
                "folder_name": args.folder_name or "",
            }
            result = replay_report(
                xlsx_path, replay_root / "output", sheet_url=sheet_url, source=source,
                duration_minutes=args.duration_minutes, transcript_id=args.transcript_id,
                fireflies_url=args.fireflies_url,
            )
            sent = {}
            if args.send_to is not None:
                from .telegram import send_document, send_rich_message
                message_id = send_rich_message(args.send_to, result["rich_html"])
                sent["message_id"] = message_id
                if args.send_document:
                    sent["document_message_id"] = send_document(args.send_to, xlsx_path, reply_to=message_id)
            print(json.dumps({"status": "ok", "replay_root": str(replay_root), "sent": sent}, ensure_ascii=False))
            return 0
        if args.command == "coach-candidates":
            if not args.output_dir:
                raise PipelineError("coach-candidates requires --output-dir")
            destination = args.review_workbook or args.output_dir / "coach_example_candidates.xlsx"
            workbook = write_candidates_workbook(args.output_dir, destination)
            result: dict[str, Any] = {"status": "ok", "workbook": str(workbook)}
            if args.publish_review_sheet:
                from .google_sheets import publish_review_workbook
                result["google_sheet_url"] = publish_review_workbook(repository_root, workbook, title=f"Coach examples — {args.output_dir.name}")
            print(json.dumps(result, ensure_ascii=False))
            return 0
        if args.command == "coach-library-import":
            if bool(args.review_workbook) == bool(args.review_sheet_url):
                raise PipelineError("coach-library-import requires exactly one of --review-workbook or --review-sheet-url")
            if not args.yes:
                raise StreamQualityConfigError("coach-library-import requires --yes")
            review_workbook = args.review_workbook
            if args.review_sheet_url:
                from .google_sheets import export_google_sheet_xlsx
                review_workbook = runtime_root / "review_imports" / f"coach-examples-{datetime.now(timezone.utc).strftime('%Y%m%dT%H%M%SZ')}.xlsx"
                export_google_sheet_xlsx(repository_root, args.review_sheet_url, review_workbook)
            examples = import_approved_workbook(review_workbook)
            write_library(args.coach_library, examples)
            print(json.dumps({"status": "ok", "approved_examples": len(examples), "library": str(args.coach_library)}, ensure_ascii=False))
            return 0
        config = load_config(args.config)
        configure_agy_accounts(config.data["agy_accounts"])
        account_ids = [item["id"] for item in config.data["agy_accounts"]["accounts"]]
        if args.command in {"agy-account-login", "agy-account-smoke", "agy-account-reset"}:
            if args.account not in account_ids:
                raise PipelineError(f"--account must be one of: {', '.join(account_ids)}")
        if args.command == "agy-account-status":
            print(json.dumps({"status": "ok", "accounts": account_status()}, ensure_ascii=False, indent=2))
        elif args.command == "agy-account-login":
            if get_environment("AGY_TRANSPORT") == "omniroute":
                raise PipelineError("Manage AGY login in OmniRoute; the worker no longer uses AGY CLI login")
            # AGY exposes authentication through its interactive slash command;
            # it has no standalone ``login`` subcommand.
            completed = subprocess.run(
                [*agy_command(args.account), "--prompt-interactive", "/login"],
                env=agy_environment(args.account),
                check=False,
            )
            return int(completed.returncode)
        elif args.command == "agy-account-smoke":
            configure_agy_accounts({"accounts": [{"id": args.account}], "strategy": "quota_failover"})
            completed = run_agy(
                ["--model", "gemini-3.7-flash-low", "--effort", "low", "--sandbox", "--disable-slash-commands", "--output-format", "json", "--print-timeout", "60s", "-p", "Reply exactly: AGY smoke ok"],
                timeout=60,
            ).completed
            print(completed.stdout)
            return int(completed.returncode)
        elif args.command == "agy-account-reset":
            print(json.dumps({"status": "ok", "account": args.account, "state": reset_account(args.account)}, ensure_ascii=False))
        elif args.command == "check-config":
            print(json.dumps({"status": "ok", "folders": len(config.folders), "destination_chat_id": config.destination_chat_id}, ensure_ascii=False))
        elif args.command == "preflight":
            if not config.enabled:
                print(json.dumps({"status": "disabled"}, ensure_ascii=False))
            else:
                print(json.dumps(StreamQualityWorker(runtime_root, args.config).preflight(), ensure_ascii=False))
        elif args.command == "snapshot":
            print(json.dumps(initialize_snapshot(runtime_root, config), ensure_ascii=False))
        elif args.command == "scan":
            if not config.enabled:
                print(json.dumps({"status": "disabled"}, ensure_ascii=False))
            else:
                print(json.dumps(scan_once(runtime_root, config), ensure_ascii=False))
        elif args.command == "backfill":
            if args.since_hours <= 0:
                raise PipelineError("--since-hours must be positive")
            result = backfill_since(
                runtime_root,
                config,
                since_epoch=time.time() - args.since_hours * 3600,
                apply=args.yes,
            )
            print(json.dumps(result, ensure_ascii=False, indent=2))
        elif args.command == "status":
            state_path = runtime_root / "scanner_state.json"
            state = json.loads(state_path.read_text(encoding="utf-8")) if state_path.exists() else None
            print(json.dumps({"config": "ok", "scanner_state": state, "jobs": FileJobStore(runtime_root).counts()}, ensure_ascii=False, indent=2))
        elif args.command in {"retention-plan", "retention-apply"}:
            from .retention import RetentionManager
            if args.command == "retention-apply" and not args.yes:
                raise StreamQualityConfigError("retention-apply requires --yes")
            manager = RetentionManager(runtime_root, repository_root, config)
            result = manager.apply() if args.command == "retention-apply" else manager.plan()
            print(json.dumps(result, ensure_ascii=False, indent=2))
        else:
            StreamQualityWorker(runtime_root, args.config).run_forever()
        return 0
    except (PipelineError, StreamQualityConfigError, OSError, ValueError) as exc:
        print(json.dumps({"status": "failed", "error": str(exc)}, ensure_ascii=False), file=__import__("sys").stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
