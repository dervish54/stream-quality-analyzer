from __future__ import annotations

import argparse
import json
import os
import shutil
import subprocess
import sys
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timezone
import time
from contextlib import contextmanager
from pathlib import Path
from typing import Any, Callable, Iterator

from .analysis import analyze_events, run_agy_analyses
from .agy_accounts import configure_agy_accounts
from .compliance import annotate_compliance
from .core import PipelineError, get_environment, get_secret, read_json, write_json
from .delivery_proof import compute_delivery_screenshot_proof
from .ingest import cleanup_controlled_copy, ingest
from .metrics import compute_stream_metrics
from .model_usage import build_model_usage
from .manager_report import build_manager_report
from .coach_report import build_coach_report
from .google_sheets import publish_google_sheet
from .operations import log_event, utc_now
from .runtime import agy_command, agy_environment, curl_command, ffmpeg_command, node_command
from .visual_cta import (
    make_vision_analyzer,
    run_visual_cta_search,
    validate_visual_sampling,
)
from .screenshots import upload_visual_cta_frames
from .vip_benefit_taxonomy import canonicalize_vip_benefits


REQUIRED_ARTIFACTS = (
    "transcript.json", "translation.json", "cta_annotation.json",
    "negative_annotation.json", "interaction_annotation.json", "vip_benefits_annotation.json", "compliance_annotation.json",
    "setups_deliveries.json", "stream_metrics.json",
    "providers/agy_gemini/visual_cta_analysis.json",
    "visual_cta_imagekit_manifest.json", "delivery_screenshot_proof.json", "model_usage.json", "source_context.json",
)


@contextmanager
def pipeline_operation(
    root: Path,
    kind: str,
    stage: str,
    **fields: Any,
) -> Iterator[dict[str, Any]]:
    """Log one pipeline operation with a stable start time and duration."""
    if kind not in {"stage", "substage"}:
        raise ValueError(f"unknown pipeline operation kind: {kind}")
    details = dict(fields)
    started_at_utc = utc_now()
    started_at_monotonic = time.monotonic()
    event_prefix = f"pipeline_{kind}"
    log_event(
        root,
        f"{event_prefix}_started",
        stage=stage,
        started_at_utc=started_at_utc,
        **details,
    )
    try:
        yield details
    except BaseException as exc:
        log_event(
            root,
            f"{event_prefix}_failed",
            stage=stage,
            started_at_utc=started_at_utc,
            elapsed_seconds=round(time.monotonic() - started_at_monotonic, 3),
            error=f"{type(exc).__name__}: {exc}"[:2000],
            **details,
        )
        raise
    else:
        log_event(
            root,
            f"{event_prefix}_completed",
            stage=stage,
            started_at_utc=started_at_utc,
            elapsed_seconds=round(time.monotonic() - started_at_monotonic, 3),
            **details,
        )

def build_optional_coach_report(output_dir: Path) -> dict[str, Any]:
    """Persist coach diagnostics without invalidating the primary report."""
    try:
        return build_coach_report(output_dir)
    except Exception as exc:
        artifact_path = output_dir / "coach_report.json"
        try:
            artifact = read_json(artifact_path)
        except Exception:
            artifact = {"schema_version": 3, "variants": {}, "html": "", "chunks": []}
        artifact["state"] = "failed"
        artifact["generation_error"] = f"{type(exc).__name__}: {exc}"
        write_json(artifact_path, artifact)
        return artifact


def preflight(agy_accounts_config: dict[str, Any] | None = None) -> dict[str, Any]:
    configure_agy_accounts(agy_accounts_config)
    transport = get_environment("AGY_TRANSPORT") or "cli"
    if transport not in {"cli", "omniroute"}:
        raise PipelineError("AGY_TRANSPORT must be cli or omniroute")
    try:
        accounts = (agy_accounts_config or {}).get("accounts") or [{"id": "primary"}]
        for item in accounts:
            account_id = str(item.get("id") or "primary")
            if transport == "cli":
                agy_environment(account_id)
            else:
                get_secret("OMNIROUTE_" + account_id.upper().replace("-", "_") + "_API_KEY")
                get_secret("OMNIROUTE_BASE_URL")
    except ValueError as exc:
        raise PipelineError(str(exc)) from exc
    for name in ("FIREFLIES_API_KEY", "IMAGEKIT_PRIVATE_KEY", "HYDRA_API_KEY"):
        get_secret(name)
    drive_credential = (
        get_environment("GOOGLE_service_account")
        or get_environment("GOOGLE_SERVICE_ACCOUNT")
        or get_environment("GOOGLE_SERVICE_ACCOUNT_JSON_PATH")
        or get_environment("GOOGLE_OAUTH_CLIENT_SECRET_PATH")
    )
    if not drive_credential:
        raise PipelineError("Google Drive credentials are not configured")
    if drive_credential.endswith(".json") and not Path(drive_credential).is_file():
        raise PipelineError("Configured Google Drive credential file does not exist")
    configured = {
        "curl": curl_command()[0],
        "ffmpeg": ffmpeg_command()[0],
    }
    if transport == "cli":
        configured["agy"] = agy_command()[0]
    builder_mode = (get_environment("XLSX_BUILDER") or ("python" if os.name != "nt" else "node")).lower()
    if builder_mode not in {"python", "node"}:
        raise PipelineError("XLSX_BUILDER must be python or node")
    if builder_mode == "node":
        if not Path(__file__).with_name("build_report.mjs").is_file():
            raise PipelineError(
                "XLSX_BUILDER=node is unavailable in this deployment; use XLSX_BUILDER=python"
            )
        configured["node"] = node_command()[0]
    commands = {
        name: (value if Path(value).is_file() else shutil.which(value))
        for name, value in configured.items()
    }
    missing = [name for name, value in commands.items() if not value]
    if missing:
        raise PipelineError(f"Required commands are unavailable: {', '.join(missing)}")
    return {"commands": commands, "xlsx_builder": builder_mode, "agy_transport": transport}


def validate_artifacts(output_dir: Path, transcript_id: str) -> None:
    missing = [name for name in REQUIRED_ARTIFACTS if not (output_dir / name).exists()]
    if missing:
        raise PipelineError(f"Mandatory artifacts are missing: {', '.join(missing)}")
    transcript = read_json(output_dir / "transcript.json")
    ids = [row["id"] for row in transcript["utterances"]]
    for name in ("translation.json", "cta_annotation.json", "negative_annotation.json", "interaction_annotation.json", "vip_benefits_annotation.json", "compliance_annotation.json"):
        artifact = read_json(output_dir / name)
        if artifact.get("transcript_id") != transcript_id or [row["id"] for row in artifact.get("rows", [])] != ids:
            raise PipelineError(f"{name} does not match transcript row coverage")
        if name == "vip_benefits_annotation.json":
            for row in artifact.get("rows") or []:
                canonicalize_vip_benefits(row.get("vip_benefits") or [])
    agy_visual = read_json(output_dir / "providers" / "agy_gemini" / "visual_cta_analysis.json")
    if agy_visual.get("transcript_id") != transcript_id:
        raise PipelineError("Visual CTA artifacts do not match transcript")
    validate_visual_sampling(agy_visual)
    imagekit = read_json(output_dir / "visual_cta_imagekit_manifest.json")
    if imagekit.get("transcript_id") != transcript_id or not all(value.get("url") for value in (imagekit.get("frames") or {}).values()):
        raise PipelineError("Visual CTA ImageKit manifest is invalid")
    proof = read_json(output_dir / "delivery_screenshot_proof.json")
    if proof.get("transcript_id") != transcript_id:
        raise PipelineError("Delivery screenshot proof does not match transcript")
    usage = read_json(output_dir / "model_usage.json")
    if usage.get("transcript_id") != transcript_id or not isinstance(usage.get("rows"), list) or not usage["rows"]:
        raise PipelineError("model_usage.json does not match transcript or contains no model usage")
    metrics = read_json(output_dir / "stream_metrics.json")
    if metrics.get("transcript_id") != transcript_id:
        raise PipelineError("stream_metrics.json does not match transcript")
    utilization = metrics.get("utilization") or {}
    if int(utilization.get("covered_direct", -1)) + int(utilization.get("forgiven_cooldown", -1)) + int(utilization.get("uncovered", -1)) != int((metrics.get("setup") or {}).get("total", -2)):
        raise PipelineError("stream_metrics.json utilization reconciliation failed")
    events = read_json(output_dir / "setups_deliveries.json")
    for setup in events.get("setups") or []:
        if "setup_evidence" not in setup:
            raise PipelineError(f"Setup {setup.get('id')} has no evidence field")
        evidence = setup["setup_evidence"]
        if evidence != {} and (not isinstance(evidence, dict) or evidence.get("row_id") not in setup.get("rows", []) or not isinstance(evidence.get("quote_es"), str) or not isinstance(evidence.get("quote_ru"), str)):
            raise PipelineError(f"Setup {setup.get('id')} has invalid evidence")


def build_report(root: Path, output_dir: Path, visual_root: Path | None = None) -> None:
    mode = (get_environment("XLSX_BUILDER") or ("python" if os.name != "nt" else "node")).lower()
    if mode == "python":
        from .report_builder_python import build_report as build_python_report
        build_python_report(output_dir)
        return
    if mode != "node":
        raise PipelineError("XLSX_BUILDER must be python or node")
    builder = Path(__file__).with_name("build_report.mjs")
    completed = subprocess.run(
        [*node_command(), str(builder), str(output_dir), *([str(visual_root)] if visual_root else [])], cwd=root,
        capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=300,
    )
    (output_dir / "build_report.stdout.txt").write_text(completed.stdout, encoding="utf-8")
    (output_dir / "build_report.stderr.txt").write_text(completed.stderr, encoding="utf-8")
    if completed.returncode or not (output_dir / "unified_report.xlsx").exists():
        raise PipelineError(f"XLSX builder failed: {completed.stderr[-1000:]}")


def run_visual_cta_comparison(
    transcript: Any,
    events: dict[str, Any],
    video: Path,
    output_dir: Path,
    force: bool,
) -> dict[str, Any]:
    """Canonical AGY-only visual CTA layer (name retained for compatibility)."""

    agy_output = output_dir / "providers" / "agy_gemini"
    agy = run_visual_cta_search(
        transcript,
        events,
        video,
        agy_output,
        make_vision_analyzer("agy", "gemini-3.7-flash-low", "low"),
        force=force,
    )
    return {"agy": agy}


def run(
    google_drive_url: str,
    root: Path,
    force_analysis: bool = False,
    source_context: dict[str, Any] | None = None,
    *,
    deadline_epoch: float | None = None,
    google_sheet_editors: list[str] | tuple[str, ...] | None = None,
    stage_callback: Callable[[str], None] | None = None,
    agy_accounts_config: dict[str, Any] | None = None,
    coach_report_enabled: bool = False,
) -> Path:
    configure_agy_accounts(agy_accounts_config)
    def check_deadline(stage: str) -> int:
        if deadline_epoch is None:
            return 120 * 60
        remaining = int(deadline_epoch - time.time())
        if remaining <= 0:
            raise PipelineError(f"Global job deadline exceeded before {stage}")
        return remaining

    def mark_stage(stage: str) -> None:
        if stage_callback is not None:
            stage_callback(stage)

    job_id = str((source_context or {}).get("job_id") or "")

    def operation_fields(transcript_id: str = "") -> dict[str, str]:
        fields = {"job_id": job_id}
        if transcript_id:
            fields["transcript_id"] = transcript_id
        return fields

    def run_substage(stage: str, callback: Callable[[], Any], transcript_id: str) -> Any:
        with pipeline_operation(
            root, "substage", stage, **operation_fields(transcript_id)
        ):
            return callback()

    diagnostics = root / "work" / "last_run.json"
    pipeline_started_at_utc = utc_now()
    pipeline_started_at_monotonic = time.monotonic()
    state: dict[str, Any] = {
        "started_at": datetime.now(timezone.utc).isoformat(),
        "google_drive_url": google_drive_url,
        "force_analysis": force_analysis,
        "status": "running",
        "source": source_context or {},
    }
    try:
        with pipeline_operation(
            root, "stage", "preflight", drive_url=google_drive_url,
            **operation_fields(),
        ):
            mark_stage("preflight")
            check_deadline("preflight")
            state["preflight"] = preflight(agy_accounts_config)
        write_json(diagnostics, state)
        with pipeline_operation(
            root, "stage", "ingest", **operation_fields()
        ) as ingest_log:
            mark_stage("ingest")
            transcript, video, ingest_state = ingest(
                google_drive_url,
                root,
                transcript_timeout_seconds=check_deadline("ingest"),
            )
            ingest_log["transcript_id"] = transcript.transcript_id
        output_dir = root / "outputs" / transcript.transcript_id
        state.update({"transcript_id": transcript.transcript_id, "output_dir": str(output_dir), "ingest": ingest_state})
        current_source = source_context or {
            "drive_file_id": ingest_state.get("drive_file_id", ""), "drive_file_url": google_drive_url,
            "file_name": ingest_state.get("drive_file_id", ""), "folder_name": "Ручной запуск",
        }
        write_json(output_dir / "source_context.json", current_source)
        write_json(output_dir / "pipeline_state.json", state)

        with pipeline_operation(
            root, "stage", "agy_text_analysis",
            **operation_fields(transcript.transcript_id),
        ):
            mark_stage("agy_text_analysis")
            check_deadline("agy_text_analysis")

            def run_agy_annotations() -> dict[str, Any]:
                return run_substage(
                    "agy_annotations",
                    lambda: run_agy_analyses(
                        transcript, output_dir, force_analysis
                    ),
                    transcript.transcript_id,
                )

            def run_compliance_annotation() -> dict[str, Any]:
                return run_substage(
                    "compliance_annotation",
                    lambda: annotate_compliance(
                        transcript,
                        output_dir,
                        force_analysis,
                        job_id=str(current_source.get("job_id") or "") or None,
                    ),
                    transcript.transcript_id,
                )

            with ThreadPoolExecutor(max_workers=2) as pool:
                agy_future = pool.submit(run_agy_annotations)
                compliance_future = pool.submit(run_compliance_annotation)
                analyses = agy_future.result()
                compliance_future.result()

        with pipeline_operation(
            root, "stage", "cta_events_and_metrics",
            **operation_fields(transcript.transcript_id),
        ):
            mark_stage("cta_events_and_metrics")
            check_deadline("cta_events_and_metrics")
            events = run_substage(
                "cta_event_analysis",
                lambda: analyze_events(
                    transcript,
                    analyses["cta"], output_dir, force_analysis
                ),
                transcript.transcript_id,
            )
            run_substage(
                "stream_metrics",
                lambda: write_json(
                    output_dir / "stream_metrics.json",
                    compute_stream_metrics(transcript, events),
                ),
                transcript.transcript_id,
            )
            visual = run_substage(
                "visual_cta_analysis",
                lambda: run_visual_cta_comparison(
                    transcript, events, video, output_dir, force_analysis
                ),
                transcript.transcript_id,
            )
            run_substage(
                "visual_cta_upload",
                lambda: upload_visual_cta_frames(
                    output_dir, transcript.transcript_id, force_analysis
                ),
                transcript.transcript_id,
            )
            run_substage(
                "delivery_screenshot_proof",
                lambda: compute_delivery_screenshot_proof(
                    output_dir, transcript.transcript_id
                ),
                transcript.transcript_id,
            )
            run_substage(
                "model_usage",
                lambda: build_model_usage(output_dir, transcript.transcript_id),
                transcript.transcript_id,
            )
            if video.exists():
                video.unlink()
            state["visual_cta"] = {
                "tasks": len((visual["agy"].get("tasks") or [])),
                "agy_artifact": str(
                    output_dir / "providers" / "agy_gemini" /
                    "visual_cta_analysis.json"
                ),
            }

        run_substage(
            "artifact_validation",
            lambda: validate_artifacts(output_dir, transcript.transcript_id),
            transcript.transcript_id,
        )
        with pipeline_operation(
            root, "stage", "reports",
            **operation_fields(transcript.transcript_id),
        ):
            mark_stage("reports")
            check_deadline("reports")
            run_substage(
                "xlsx_report",
                lambda: build_report(root, output_dir, output_dir),
                transcript.transcript_id,
            )
            run_substage(
                "google_sheet",
                lambda: publish_google_sheet(
                    root,
                    output_dir,
                    current_source,
                    editors=google_sheet_editors,
                ),
                transcript.transcript_id,
            )
            run_substage(
                "manager_report",
                lambda: build_manager_report(output_dir, current_source),
                transcript.transcript_id,
            )
            if coach_report_enabled:
                run_substage(
                    "coach_report",
                    lambda: build_optional_coach_report(output_dir),
                    transcript.transcript_id,
                )
            run_substage(
                "final_model_usage",
                lambda: build_model_usage(output_dir, transcript.transcript_id),
                transcript.transcript_id,
            )
        try:
            with pipeline_operation(
                root, "substage", "controlled_copy_cleanup",
                **operation_fields(transcript.transcript_id),
            ):
                ingest_state = cleanup_controlled_copy(ingest_state)
                state["ingest"] = ingest_state
                state["cleanup"] = "complete"
        except Exception as cleanup_error:
            state["cleanup"] = "pending"
            state["cleanup_error"] = str(cleanup_error)
        write_json(root / "work" / "ingest" / ingest_state["drive_file_id"] / "state.json", ingest_state)
        state.update({"status": "complete", "completed_at": datetime.now(timezone.utc).isoformat(), "report": str(output_dir / "unified_report.xlsx")})
        write_json(output_dir / "pipeline_state.json", state)
        write_json(diagnostics, state)
        log_event(
            root, "pipeline_completed", job_id=job_id,
            transcript_id=transcript.transcript_id,
            report=str(output_dir / "unified_report.xlsx"),
            started_at_utc=pipeline_started_at_utc,
            elapsed_seconds=round(
                time.monotonic() - pipeline_started_at_monotonic, 3
            ),
        )
        return output_dir / "unified_report.xlsx"
    except Exception as exc:
        state.update({"status": "failed", "failed_at": datetime.now(timezone.utc).isoformat(), "error": str(exc)})
        write_json(diagnostics, state)
        if state.get("output_dir"):
            write_json(Path(state["output_dir"]) / "pipeline_state.json", state)
        log_event(
            root, "pipeline_failed", job_id=job_id,
            transcript_id=state.get("transcript_id", ""),
            started_at_utc=pipeline_started_at_utc,
            elapsed_seconds=round(
                time.monotonic() - pipeline_started_at_monotonic, 3
            ),
            error=f"{type(exc).__name__}: {exc}"[:2000],
        )
        raise


def main() -> int:
    parser = argparse.ArgumentParser(description="End-to-end stream quality analysis")
    parser.add_argument("--google-drive-url", required=True)
    parser.add_argument("--root", type=Path, default=Path.cwd())
    parser.add_argument("--force-analysis", action="store_true")
    args = parser.parse_args()
    try:
        report = run(args.google_drive_url, args.root.resolve(), args.force_analysis)
        print(json.dumps({"status": "complete", "report": str(report)}, ensure_ascii=False))
        return 0
    except Exception as exc:
        print(json.dumps({"status": "failed", "error": str(exc)}, ensure_ascii=False), file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
