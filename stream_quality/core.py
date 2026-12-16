from __future__ import annotations

import hashlib
import json
import os
import random
import re
import subprocess
import tempfile
import time
import urllib.error
import urllib.request
import uuid
from dataclasses import asdict, dataclass
from pathlib import Path
from typing import Any, Callable, Iterable

from .agy_accounts import AGYQuotaExceeded, run_agy
from .runtime import curl_command


AGY_MODEL = "gemini-3.7-flash-low"
AGY_EFFORT = "low"
HYDRA_MODEL = "deepseek-v4-pro"
HYDRA_URL = "https://api.hydraai.ru/v1/chat/completions"
DOTENV_CACHE: dict[str, str] | None = None


class PipelineError(RuntimeError):
    pass


class AGYTextQualityError(PipelineError):
    """A deterministic presentation failure that can be retried immediately."""


class AGYTextQualityFailure(PipelineError):
    """All transport-success drafts failed deterministic presentation checks."""

    def __init__(self, label: str, errors: list[str], last_text: str, metadata: dict[str, Any]):
        super().__init__(f"AGY {label} failed: {'; '.join(errors)}")
        self.last_text = last_text
        self.metadata = metadata
        self.errors = list(errors)


class HydraResponseValidationError(PipelineError):
    """A transport-successful Hydra response that violates a caller contract."""

    def __init__(self, label: str, errors: list[str], diagnostics: list[dict[str, Any]]):
        super().__init__(f"Hydra {label} returned invalid content: {'; '.join(errors)}")
        self.label = label
        self.errors = list(errors)
        self.diagnostics = list(diagnostics)


@dataclass(frozen=True)
class Utterance:
    id: str
    index: int
    start: float
    end: float
    speaker: str
    text: str
    raw_text: str = ""

    @property
    def timestamp(self) -> str:
        return f"[{format_time(self.start)}-{format_time(self.end)}]"


@dataclass(frozen=True)
class Transcript:
    transcript_id: str
    title: str
    date: int | str
    duration: float
    url: str
    utterances: list[Utterance]

    def as_json(self) -> dict[str, Any]:
        return {
            "transcript_id": self.transcript_id,
            "title": self.title,
            "date": self.date,
            "duration": self.duration,
            "url": self.url,
            "utterances": [asdict(row) | {"timestamp": row.timestamp} for row in self.utterances],
        }


def format_time(seconds: float) -> str:
    value = max(0, int(seconds))
    return f"{value // 3600:02d}:{(value % 3600) // 60:02d}:{value % 60:02d}"


def stable_json(value: Any) -> str:
    return json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":"))


def write_json(path: Path, value: Any) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.with_name(f".{path.name}.{uuid.uuid4().hex}.tmp")
    temporary.write_text(
        json.dumps(value, ensure_ascii=False, indent=2) + "\n",
        encoding="utf-8",
    )
    os.replace(temporary, path)


def read_json(path: Path) -> Any:
    return json.loads(path.read_text(encoding="utf-8"))


def sha256_path(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as stream:
        for chunk in iter(lambda: stream.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def load_dotenv() -> dict[str, str]:
    """Load the workspace .env without overwriting Windows environment values."""
    global DOTENV_CACHE
    if DOTENV_CACHE is not None:
        return DOTENV_CACHE
    # Build locally, then publish atomically.  ImageKit uploads run in a
    # thread pool; publishing an empty shared dict first made sibling workers
    # intermittently observe a missing secret.
    loaded: dict[str, str] = {}
    configured_path = os.environ.get("STREAM_QUALITY_ENV_FILE", "").strip()
    dotenv_path = Path(configured_path).expanduser() if configured_path else Path(__file__).resolve().parents[1] / ".env"
    if not dotenv_path.exists():
        DOTENV_CACHE = loaded
        return loaded
    for raw_line in dotenv_path.read_text(encoding="utf-8-sig").splitlines():
        line = raw_line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, value = line.split("=", 1)
        key, value = key.strip(), value.strip()
        if key and re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]*", key):
            if len(value) >= 2 and value[0] == value[-1] and value[0] in {"'", '"'}:
                value = value[1:-1]
            loaded[key] = value
    DOTENV_CACHE = loaded
    return loaded


def get_environment(name: str) -> str:
    value = os.environ.get(name, "").strip()
    if not value and os.name == "nt":
        try:
            import winreg

            with winreg.OpenKey(winreg.HKEY_CURRENT_USER, r"Environment") as key:
                value = str(winreg.QueryValueEx(key, name)[0]).strip()
        except OSError:
            pass
    return value or load_dotenv().get(name, "").strip()


def get_secret(name: str) -> str:
    value = get_environment(name)
    if not value:
        raise PipelineError(f"Required secret {name} is not configured")
    return value


def google_service_account_info() -> dict[str, Any] | None:
    """Return the shared bot service-account payload without writing it to disk."""
    raw = get_environment("GOOGLE_service_account") or get_environment(
        "GOOGLE_SERVICE_ACCOUNT"
    )
    if not raw:
        return None
    try:
        value = json.loads(raw)
    except json.JSONDecodeError as exc:
        raise PipelineError("GOOGLE_service_account contains invalid JSON") from exc
    if not isinstance(value, dict) or value.get("type") != "service_account":
        raise PipelineError("GOOGLE_service_account is not a service-account object")
    return value


def strip_fences(value: str) -> str:
    text = value.strip()
    if text.startswith("```"):
        text = re.sub(r"^```(?:json)?\s*", "", text, flags=re.I)
        text = re.sub(r"\s*```$", "", text)
    if "<think>" in text and "</think>" in text:
        text = text.split("</think>", 1)[1].strip()
    return text


def parse_agy_output(stdout: str) -> tuple[dict[str, Any], dict[str, Any]]:
    outer = json.loads(stdout)
    if outer.get("status") != "SUCCESS" or not isinstance(outer.get("response"), str):
        raise PipelineError("AGY response is not SUCCESS JSON")
    # With --json-schema AGY exposes the validated payload separately. The
    # human-readable response may append a tool-completion JSON object, which
    # is not safe to feed straight into json.loads().
    if isinstance(outer.get("structured_output"), dict):
        return outer["structured_output"], outer.get("usage", {}) or {}
    payload = json.loads(strip_fences(outer["response"]))
    if not isinstance(payload, dict):
        raise PipelineError("AGY inner response is not an object")
    return payload, outer.get("usage", {}) or {}


def call_agy(
    prompt: str,
    schema: dict[str, Any],
    validator: Callable[[dict[str, Any]], Any],
    call_dir: Path,
    label: str,
    force: bool = False,
) -> tuple[Any, dict[str, Any]]:
    call_dir.mkdir(parents=True, exist_ok=True)
    response_path = call_dir / f"{label}.response.json"
    metadata_path = call_dir / f"{label}.metadata.json"
    if not force and response_path.exists() and metadata_path.exists():
        try:
            return validator(read_json(response_path)), read_json(metadata_path) | {"reused": True}
        except Exception:
            pass

    errors: list[str] = []
    for attempt in range(1, 4):
        command = [
            "--model", AGY_MODEL, "--effort", AGY_EFFORT,
            "--sandbox", "--disable-slash-commands", "--output-format", "json",
            # The former working AGY runner used JSON output plus local schema
            # validation. Passing nested JSON Schema to AGY itself is unstable
            # in CLI 1.1.17 and is intentionally avoided here.
            "--print-timeout", "240s", "-p", prompt,
        ]
        started = time.monotonic()
        try:
            invocation = run_agy(command, timeout=255)
            completed = invocation.completed
        except subprocess.TimeoutExpired as exc:
            error = f"AGY timed out after {exc.timeout} seconds"
            errors.append(error)
            write_json(metadata_path, {
                "provider": "agy", "model": AGY_MODEL, "effort": AGY_EFFORT,
                "attempt": attempt, "timed_out": True, "error": error,
            })
            if attempt < 3:
                time.sleep(attempt * 2)
                continue
            break
        (call_dir / f"{label}.stdout.txt").write_text(completed.stdout, encoding="utf-8")
        (call_dir / f"{label}.stderr.txt").write_text(completed.stderr, encoding="utf-8")
        metadata: dict[str, Any] = {
            "provider": "agy", "model": AGY_MODEL, "effort": AGY_EFFORT,
            "attempt": attempt, "exit_code": completed.returncode,
            "account_id": invocation.account_id,
            "failover_from": invocation.failover_from,
            "transport": invocation.transport,
            "effective_model": invocation.effective_model or AGY_MODEL,
            "elapsed_seconds": round(time.monotonic() - started, 3),
        }
        try:
            if completed.returncode:
                # AGY writes useful provider-side failures (for example a quota
                # rejection) to its JSON stdout while leaving stderr empty.
                detail = ""
                try:
                    outer = json.loads(completed.stdout)
                    detail = str(outer.get("error") or "").strip()
                except (json.JSONDecodeError, TypeError, AttributeError):
                    pass
                raise PipelineError(
                    f"AGY exit code {completed.returncode}" + (f": {detail}" if detail else "")
                )
            payload, usage = parse_agy_output(completed.stdout)
            result = validator(payload)
            metadata["usage"] = usage
            write_json(response_path, payload)
            write_json(metadata_path, metadata)
            return result, metadata
        except AGYQuotaExceeded:
            raise
        except Exception as exc:
            errors.append(str(exc))
            metadata["error"] = str(exc)
            write_json(metadata_path, metadata)
            if attempt < 3:
                time.sleep(attempt * 2)
    raise PipelineError(f"AGY {label} failed: {'; '.join(errors)}")


def call_agy_text(
    prompt: str,
    call_dir: Path,
    label: str,
    force: bool = False,
    *,
    validator: Callable[[str], None] | None = None,
    return_last_quality_failure: bool = False,
    max_attempts: int = 3,
) -> tuple[str, dict[str, Any]]:
    """Run the normal AGY model for a free-form, human-facing response.

    Unlike the analytical annotations, manager briefs intentionally have no
    JSON schema.  Persisting the prompt, response and metadata still makes the
    Telegram wording auditable and lets a restarted pipeline reuse a completed
    call instead of paying for a duplicate one.
    """
    call_dir.mkdir(parents=True, exist_ok=True)
    prompt_path = call_dir / f"{label}.prompt.txt"
    response_path = call_dir / f"{label}.response.txt"
    metadata_path = call_dir / f"{label}.metadata.json"
    if not force and response_path.exists() and metadata_path.exists():
        text = response_path.read_text(encoding="utf-8").strip()
        if text:
            try:
                if validator is not None:
                    validator(text)
                return text, read_json(metadata_path) | {"reused": True}
            except Exception:
                # A prior version could cache a transport-successful but
                # presentation-invalid free-form response. Do not reuse it.
                pass

    prompt_path.write_text(prompt, encoding="utf-8")
    errors: list[str] = []
    feedback = ""
    last_text = ""
    last_metadata: dict[str, Any] = {}
    if max_attempts < 1:
        raise ValueError("max_attempts must be positive")
    for attempt in range(1, max_attempts + 1):
        attempt_prompt = prompt if not feedback else (
            prompt
            + "\n\nYour previous draft was rejected by deterministic validation. "
            + "Return the complete corrected brief and fix only these issues:\n"
            + feedback
        )
        (call_dir / f"{label}.attempt-{attempt}.prompt.txt").write_text(
            attempt_prompt, encoding="utf-8"
        )
        command = [
            "--model", AGY_MODEL, "--effort", AGY_EFFORT,
            "--sandbox", "--disable-slash-commands", "--output-format", "json",
            "--print-timeout", "240s", "-p", attempt_prompt,
        ]
        started = time.monotonic()
        try:
            invocation = run_agy(command, timeout=255)
            completed = invocation.completed
        except subprocess.TimeoutExpired as exc:
            error = f"AGY timed out after {exc.timeout} seconds"
            errors.append(error)
            write_json(metadata_path, {
                "provider": "agy", "model": AGY_MODEL, "effort": AGY_EFFORT,
                "attempt": attempt, "timed_out": True, "error": error,
            })
            if attempt < max_attempts:
                time.sleep(attempt * 2)
            continue

        (call_dir / f"{label}.attempt-{attempt}.stdout.txt").write_text(
            completed.stdout, encoding="utf-8"
        )
        (call_dir / f"{label}.attempt-{attempt}.stderr.txt").write_text(
            completed.stderr, encoding="utf-8"
        )
        metadata: dict[str, Any] = {
            "provider": "agy", "model": AGY_MODEL, "effort": AGY_EFFORT,
            "attempt": attempt, "exit_code": completed.returncode,
            "account_id": invocation.account_id,
            "failover_from": invocation.failover_from,
            "transport": invocation.transport,
            "effective_model": invocation.effective_model or AGY_MODEL,
            "elapsed_seconds": round(time.monotonic() - started, 3),
        }
        try:
            if completed.returncode:
                detail = ""
                try:
                    detail = str(json.loads(completed.stdout).get("error") or "").strip()
                except (json.JSONDecodeError, TypeError, AttributeError):
                    pass
                raise PipelineError(
                    f"AGY exit code {completed.returncode}" + (f": {detail}" if detail else "")
                )
            outer = json.loads(completed.stdout)
            if outer.get("status") != "SUCCESS" or not isinstance(outer.get("response"), str):
                raise PipelineError("AGY response is not SUCCESS text")
            text = strip_fences(outer["response"]).strip()
            if not text:
                raise PipelineError("AGY response text is empty")
            last_text = text
            (call_dir / f"{label}.attempt-{attempt}.response.txt").write_text(
                text + "\n", encoding="utf-8"
            )
            # Preserve enough provenance to diagnose a rejected final draft.
            # Validation happens before usage is available below.
            last_metadata = dict(metadata)
            if validator is not None:
                try:
                    validator(text)
                except Exception as validation_error:
                    feedback = str(validation_error).strip()[:2_000]
                    write_json(
                        call_dir / f"{label}.attempt-{attempt}.validation.json",
                        {"valid": False, "error": feedback},
                    )
                    raise AGYTextQualityError(f"quality validation: {feedback}") from validation_error
                write_json(
                    call_dir / f"{label}.attempt-{attempt}.validation.json",
                    {"valid": True},
                )
            metadata["usage"] = outer.get("usage", {}) or {}
            last_metadata = dict(metadata)
            response_path.write_text(text + "\n", encoding="utf-8")
            write_json(metadata_path, metadata)
            return text, metadata
        except AGYQuotaExceeded:
            raise
        except Exception as exc:
            errors.append(str(exc))
            metadata["error"] = str(exc)
            write_json(metadata_path, metadata)
            if attempt < max_attempts:
                if not isinstance(exc, AGYTextQualityError):
                    time.sleep(attempt * 2)
    if return_last_quality_failure and last_text:
        raise AGYTextQualityFailure(label, errors, last_text, last_metadata)
    raise PipelineError(f"AGY {label} failed: {'; '.join(errors)}")


def http_json(
    url: str,
    payload: dict[str, Any],
    headers: dict[str, str],
    timeout: int = 120,
    attempts: int = 5,
) -> tuple[dict[str, Any], dict[str, Any]]:
    body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
    errors: list[str] = []
    for attempt in range(1, attempts + 1):
        started = time.monotonic()
        request = urllib.request.Request(url, data=body, headers=headers, method="POST")
        try:
            with urllib.request.urlopen(request, timeout=timeout) as response:
                raw = response.read().decode("utf-8", errors="replace")
                return json.loads(raw), {
                    "http_status": response.status,
                    "attempt": attempt,
                    "elapsed_seconds": round(time.monotonic() - started, 3),
                    "rate_limits": {k.lower(): v for k, v in response.headers.items() if k.lower() == "retry-after" or k.lower().startswith("x-ratelimit")},
                }
        except urllib.error.HTTPError as exc:
            raw = exc.read().decode("utf-8", errors="replace")
            errors.append(f"HTTP {exc.code}: {raw[:500]}")
            if attempt < attempts and (exc.code == 429 or exc.code >= 500):
                delay = float(exc.headers.get("retry-after") or min(2 ** attempt, 30))
                time.sleep(min(delay, 60))
                continue
            raise PipelineError(errors[-1]) from exc
        except (OSError, urllib.error.URLError, json.JSONDecodeError) as exc:
            errors.append(str(exc))
            if attempt < attempts:
                time.sleep(min(2 ** attempt, 20))
                continue
            raise PipelineError(f"HTTP request failed: {'; '.join(errors)}") from exc
    raise PipelineError(f"HTTP request failed: {'; '.join(errors)}")


def call_hydra(
    prompt: str,
    call_dir: Path,
    label: str,
    force: bool = False,
    *,
    model: str = HYDRA_MODEL,
    reasoning_effort: str = "high",
    max_tokens: int = 1200,
    temperature: float = 0,
    top_p: float | None = None,
    top_k: int | None = None,
    cache_contract_version: str | None = None,
    cache_validator: Callable[[dict[str, Any]], Any] | None = None,
    max_attempts: int = 6,
    retry_jitter_seconds: float = 0.0,
) -> tuple[dict[str, Any], dict[str, Any]]:
    if max_attempts < 1:
        raise ValueError("Hydra max_attempts must be positive")
    if retry_jitter_seconds < 0:
        raise ValueError("Hydra retry_jitter_seconds must be non-negative")
    call_dir.mkdir(parents=True, exist_ok=True)
    response_path = call_dir / f"{label}.response.json"
    metadata_path = call_dir / f"{label}.metadata.json"
    request_fingerprint = hashlib.sha256(stable_json({
        "prompt": prompt,
        "model": model,
        "reasoning_effort": reasoning_effort,
        "max_tokens": max_tokens,
        "temperature": temperature,
        "top_p": top_p,
        "top_k": top_k,
        "cache_contract_version": cache_contract_version,
    }).encode("utf-8")).hexdigest()
    if not force and response_path.exists() and metadata_path.exists():
        cached_metadata = read_json(metadata_path)
        fingerprint_matches = (
            cache_contract_version is None
            or cached_metadata.get("response_fingerprint") == request_fingerprint
        )
        if fingerprint_matches:
            cached_response = read_json(response_path)
            try:
                if cache_validator is not None:
                    cache_validator(cached_response)
            except Exception as exc:
                write_json(call_dir / f"{label}.cache-rejection.json", {
                    "request_fingerprint": request_fingerprint,
                    "cached_response_fingerprint": cached_metadata.get("response_fingerprint"),
                    "reason": str(exc),
                    "rejected_at_epoch": time.time(),
                })
            else:
                return cached_response, cached_metadata | {"reused": True}
    payload = {
        "model": model,
        "temperature": temperature,
        "reasoning_effort": reasoning_effort,
        "response_format": {"type": "json_object"},
        "max_tokens": max_tokens,
        "messages": [{"role": "user", "content": prompt}],
    }
    if top_p is not None:
        payload["top_p"] = top_p
    if top_k is not None:
        payload["top_k"] = top_k
    # Use the system curl transport on both Windows and Linux.  It keeps the
    # provider certificate handling consistent with the existing production
    # path; deliberately do not add curl's insecure -k option.
    errors: list[str] = []
    validation_diagnostics: list[dict[str, Any]] = []
    saw_nonvalidation_error = False
    for attempt in range(1, max_attempts + 1):
        payload_path: Path | None = None
        started = time.monotonic()
        try:
            with tempfile.NamedTemporaryFile(
                mode="w", suffix=".json", encoding="utf-8", delete=False
            ) as temporary_payload:
                json.dump(payload, temporary_payload, ensure_ascii=False)
                payload_path = Path(temporary_payload.name)

            curl_payload_path = str(payload_path).replace("\\", "/")
            curl_config = "\n".join([
                f'url = "{HYDRA_URL}"',
                'request = "POST"',
                f'header = "Authorization: Bearer {get_secret("HYDRA_API_KEY")}"',
                'header = "Content-Type: application/json"',
                f'data-binary = "@{curl_payload_path}"',
                "silent",
                "show-error",
                "fail-with-body",
                "max-time = 180",
            ])
            completed = subprocess.run(
                [*curl_command(), "--config", "-"], input=curl_config,
                capture_output=True, text=True, encoding="utf-8", errors="replace",
                timeout=195,
            )
            if completed.returncode:
                detail = completed.stderr.strip() or completed.stdout.strip()
                raise PipelineError(f"Hydra curl exit code {completed.returncode}: {detail[:500]}")
            raw = json.loads(completed.stdout)
            if raw.get("error"):
                raise PipelineError(f"Hydra API error: {str(raw['error'])[:500]}")
            result = json.loads(strip_fences(raw["choices"][0]["message"]["content"]))
            metadata = {
                "provider": "hydraai", "model": model, "reasoning_effort": reasoning_effort,
                "temperature": temperature, "top_p": top_p, "top_k": top_k,
                "attempt": attempt,
                "elapsed_seconds": round(time.monotonic() - started, 3),
                "usage": raw.get("usage", {}),
                "request_fingerprint": request_fingerprint,
                "response_fingerprint": request_fingerprint,
                "cache_contract_version": cache_contract_version,
                "response_state": "transport_success",
            }
            if cache_validator is not None:
                try:
                    cache_validator(result)
                except Exception as exc:
                    serialized = stable_json(result)
                    summary = {
                        "attempt": attempt,
                        "valid": False,
                        "error": str(exc),
                        "response_type": type(result).__name__,
                        "response_keys": sorted(result) if isinstance(result, dict) else [],
                        "rows_type": type(result.get("rows")).__name__ if isinstance(result, dict) and "rows" in result else None,
                        "rows_count": len(result["rows"]) if isinstance(result, dict) and isinstance(result.get("rows"), list) else None,
                        "response_sha256": hashlib.sha256(serialized.encode("utf-8")).hexdigest(),
                        "response_excerpt": serialized[:2_000],
                    }
                    validation_diagnostics.append(summary)
                    write_json(call_dir / f"{label}.attempt-{attempt}.validation.json", summary)
                    raise HydraResponseValidationError(label, [str(exc)], [summary]) from exc
                write_json(call_dir / f"{label}.attempt-{attempt}.validation.json", {
                    "attempt": attempt,
                    "valid": True,
                    "rows_count": len(result["rows"]) if isinstance(result, dict) and isinstance(result.get("rows"), list) else None,
                })
            write_json(response_path, result)
            write_json(metadata_path, metadata)
            return result, metadata
        except HydraResponseValidationError as exc:
            errors.append(str(exc))
        except subprocess.TimeoutExpired:
            errors.append("Hydra curl timed out after 195 seconds")
            saw_nonvalidation_error = True
        except (KeyError, TypeError, ValueError, json.JSONDecodeError, PipelineError) as exc:
            errors.append(str(exc))
            saw_nonvalidation_error = True
        finally:
            if payload_path is not None:
                payload_path.unlink(missing_ok=True)
        if attempt < max_attempts:
            delay = min(2 ** attempt, 30) + random.uniform(0.0, retry_jitter_seconds)
            time.sleep(delay)
    error = f"Hydra {label} failed: {'; '.join(errors)}"
    write_json(metadata_path, {
        "provider": "hydraai", "model": model, "reasoning_effort": reasoning_effort,
        "temperature": temperature, "top_p": top_p, "top_k": top_k,
        "attempt": max_attempts,
        "request_fingerprint": request_fingerprint,
        "cache_contract_version": cache_contract_version,
        "response_state": "transport_failed",
        "error": error,
    })
    if validation_diagnostics and not saw_nonvalidation_error:
        raise HydraResponseValidationError(label, errors, validation_diagnostics)
    raise PipelineError(error)


def exact_substring_starts(text: str, quote: str) -> list[int]:
    """Return non-overlapping starts of an exact literal substring.

    Evidence quotes are whole spoken phrases, so non-overlapping matches are
    the useful unit.  Keeping this deterministic helper in ``core`` ensures
    text-evidence validation and visual frame planning resolve repetitions in
    exactly the same way.
    """
    if not quote:
        return []
    starts: list[int] = []
    offset = 0
    while True:
        start = text.find(quote, offset)
        if start < 0:
            return starts
        starts.append(start)
        offset = start + len(quote)


def chunked(rows: list[Utterance], max_chars: int = 10_000) -> list[list[Utterance]]:
    batches: list[list[Utterance]] = []
    current: list[Utterance] = []
    size = 0
    for row in rows:
        row_size = len(row.text) + len(row.id) + 48
        if current and size + row_size > max_chars:
            batches.append(current)
            current, size = [], 0
        current.append(row)
        size += row_size
    if current:
        batches.append(current)
    return batches


def validate_row_coverage(items: Any, expected_ids: Iterable[str], value_validator: Callable[[dict[str, Any]], dict[str, Any]]) -> list[dict[str, Any]]:
    expected = list(expected_ids)
    if not isinstance(items, list) or len(items) != len(expected):
        raise PipelineError(f"Expected {len(expected)} rows, got {len(items) if isinstance(items, list) else 'non-array'}")
    cleaned: list[dict[str, Any]] = []
    for expected_id, item in zip(expected, items):
        if not isinstance(item, dict) or item.get("id") != expected_id:
            raise PipelineError(f"Expected row {expected_id}, got {item.get('id') if isinstance(item, dict) else type(item).__name__}")
        cleaned.append(value_validator(item))
    return cleaned
