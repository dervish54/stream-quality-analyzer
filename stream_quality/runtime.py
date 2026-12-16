"""Small platform helpers shared by the production pipeline.

The project is intentionally usable from both Windows and Linux.  Keep all
executable/path differences here instead of sprinkling ``.exe`` checks and
Windows environment assumptions through the API clients.
"""
from __future__ import annotations

import os
import shlex
import shutil
from pathlib import Path
from urllib.parse import urlsplit


def _environment_value(name: str) -> str:
    """Read command overrides from process environment or Stream Quality .env.

    ``core`` imports this module, so this small parser deliberately avoids an
    import back into ``core.get_environment``. It supports the same one-line
    dotenv form used for command overrides and never exposes secret values.
    """
    value = os.environ.get(name, "").strip()
    if value:
        return value
    configured = os.environ.get("STREAM_QUALITY_ENV_FILE", "").strip()
    dotenv_path = Path(configured).expanduser() if configured else Path(__file__).resolve().parents[1] / ".env"
    try:
        for raw_line in dotenv_path.read_text(encoding="utf-8-sig").splitlines():
            line = raw_line.strip()
            if not line or line.startswith("#") or "=" not in line:
                continue
            key, candidate = line.split("=", 1)
            if key.strip() != name:
                continue
            candidate = candidate.strip()
            if len(candidate) >= 2 and candidate[0] == candidate[-1] and candidate[0] in {"'", '"'}:
                candidate = candidate[1:-1]
            return candidate
    except OSError:
        pass
    return ""


def _configured_command(name: str, default: str) -> list[str]:
    """Return a command configured by environment or resolved from PATH.

    An override may contain a wrapper and its fixed arguments (for example a
    virtualenv launcher), hence ``shlex.split`` on POSIX and ``posix=False`` on
    Windows.  Secrets are never part of these command overrides.
    """
    value = _environment_value(name)
    if value:
        return shlex.split(value, posix=os.name != "nt")
    resolved = shutil.which(default)
    if resolved:
        return [resolved]
    if os.name == "nt":
        resolved = shutil.which(f"{default}.exe")
        if resolved:
            return [resolved]
    return [default]


def _account_environment_name(account_id: str, suffix: str) -> str:
    normalized = "".join(character if character.isalnum() else "_" for character in account_id.upper())
    return f"AGY_{normalized}_{suffix}"


def agy_command(account_id: str | None = None) -> list[str]:
    """Return the executable configured for an optional isolated AGY account."""
    if account_id:
        configured = _environment_value(_account_environment_name(account_id, "COMMAND"))
        if configured:
            return shlex.split(configured, posix=os.name != "nt")
    return _configured_command("AGY_COMMAND", "agy")


def agy_environment(account_id: str | None = None) -> dict[str, str]:
    """Return an environment for one AGY profile and its AGY-only proxy."""
    environment = os.environ.copy()
    if account_id:
        profile_text = _environment_value(_account_environment_name(account_id, "PROFILE_DIR"))
        if not profile_text:
            raise ValueError(f"Missing {_account_environment_name(account_id, 'PROFILE_DIR')}")
        profile = Path(profile_text).expanduser()
        profile.mkdir(parents=True, exist_ok=True)
        environment["HOME"] = str(profile)
        environment["XDG_CONFIG_HOME"] = str(profile / "config")
        environment["XDG_STATE_HOME"] = str(profile / "state")
        environment["XDG_CACHE_HOME"] = str(profile / "cache")
        for directory in (profile / "config", profile / "state", profile / "cache"):
            directory.mkdir(parents=True, exist_ok=True)
    proxy_url = _environment_value("AGY_PROXY_URL")
    if not proxy_url:
        return environment
    if any(character in proxy_url for character in "\r\n"):
        raise ValueError("AGY_PROXY_URL must be a single-line URL")
    parsed = urlsplit(proxy_url)
    if parsed.scheme not in {"http", "https", "socks5", "socks5h"} or not parsed.hostname or parsed.port is None:
        raise ValueError("AGY_PROXY_URL must be an HTTP(S) or SOCKS5 URL with an explicit port")
    for name in (
        "HTTP_PROXY", "HTTPS_PROXY", "ALL_PROXY",
        "http_proxy", "https_proxy", "all_proxy",
    ):
        environment[name] = proxy_url
    return environment


def curl_command() -> list[str]:
    """Return a portable curl command.

    Windows installations commonly expose ``curl.exe`` while Ubuntu exposes
    ``curl``.  The caller can override either with ``CURL_COMMAND``.
    """
    value = _environment_value("CURL_COMMAND")
    if value:
        return shlex.split(value, posix=os.name != "nt")
    # Keep the historical Windows invocation stable for existing callers and
    # tests; CreateProcess resolves the executable through PATH itself.
    if os.name == "nt" and shutil.which("curl.exe"):
        return ["curl.exe"]
    for candidate in ("curl", "curl.exe"):
        resolved = shutil.which(candidate)
        if resolved:
            return [resolved]
    return ["curl"]


def node_command() -> list[str]:
    """Node.js command used by the XLSX builder."""
    return _configured_command("NODE_COMMAND", "node")


def ffmpeg_command() -> list[str]:
    """FFmpeg command used for frame extraction."""
    configured = _environment_value("FFMPEG_COMMAND")
    if configured:
        return shlex.split(configured, posix=os.name != "nt")
    resolved = shutil.which("ffmpeg")
    if resolved:
        return [resolved]
    # Preserve the established Windows fallback while keeping Ubuntu strictly
    # PATH/XDG based.
    windows = Path(r"C:\ffmpeg\bin\ffmpeg.exe")
    if os.name == "nt" and windows.is_file():
        return [str(windows)]
    return ["ffmpeg"]


def state_directory(app_name: str = "stream-quality") -> Path:
    """Return an OS-appropriate directory for resumable auth/state.

    ``STREAM_QUALITY_STATE_DIR`` has highest priority so systemd/container
    deployments can keep state on a dedicated persistent volume.  Linux uses
    XDG state conventions; the old Windows location remains supported.
    """
    configured = os.environ.get("STREAM_QUALITY_STATE_DIR", "").strip()
    if configured:
        return Path(configured).expanduser()
    if os.name == "nt":
        return Path(os.environ.get("LOCALAPPDATA", str(Path.home()))) / app_name
    xdg = os.environ.get("XDG_STATE_HOME", "").strip()
    if xdg:
        return Path(xdg).expanduser() / app_name
    return Path.home() / ".local" / "state" / app_name


def project_root_from_file(file_path: str | os.PathLike[str]) -> Path:
    """Find the repository root from a root-level ``stream_quality`` module."""
    return Path(file_path).resolve().parents[2]
