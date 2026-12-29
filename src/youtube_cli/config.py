"""Per-project configuration loading for youtube-cli."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import time
import json
import os
from pathlib import Path
from typing import Any, Mapping
from zoneinfo import ZoneInfo

DEFAULT_CONFIG_FILENAME = "youtube-cli.json"
DEFAULT_AUTH_DIR = Path.home() / ".config" / "youtube-cli"
DEFAULT_PUBLISHABLE_STATUSES = ("sample_target_review_passed", "best_effort_limited")


@dataclass(frozen=True)
class ProjectConfig:
    channel_id: str | None = None
    auth_dir: Path = DEFAULT_AUTH_DIR
    timezone: str = "UTC"
    default_time: str = "08:00"
    default_language: str = "en-US"
    default_audio_language: str = "en-US"
    caption_name: str = "English"
    category_id: str = "24"
    url_format: str = "https://www.youtube.com/watch?v={video_id}"
    require_review: bool = True
    publishable_statuses: tuple[str, ...] = DEFAULT_PUBLISHABLE_STATUSES
    config_path: Path | None = None

    @property
    def tzinfo(self) -> ZoneInfo:
        return ZoneInfo(self.timezone)

    @property
    def parsed_default_time(self) -> time:
        return time.fromisoformat(self.default_time)

    def video_url(self, video_id: str) -> str:
        return self.url_format.format(video_id=video_id)


def find_config(start: Path | None = None) -> Path | None:
    """Search upward from start (or CWD) for youtube-cli.json, stopping at the git root if present."""
    current = (start or Path.cwd()).resolve()
    if current.is_file():
        current = current.parent
    for directory in (current, *current.parents):
        candidate = directory / DEFAULT_CONFIG_FILENAME
        if candidate.is_file():
            return candidate
        if (directory / ".git").exists():
            return None
    return None


def _parse_bool(value: Any, name: str) -> bool:
    if isinstance(value, bool):
        return value
    if isinstance(value, str):
        lowered = value.strip().lower()
        if lowered in {"1", "true", "yes", "on"}:
            return True
        if lowered in {"0", "false", "no", "off"}:
            return False
    raise ValueError(f"Invalid boolean value for {name}: {value!r}")


def _resolve_path(raw: str | Path, base_dir: Path) -> Path:
    path = Path(raw).expanduser()
    return path.resolve() if path.is_absolute() else (base_dir / path).resolve()


def load_config(
    *,
    config_path: str | Path | None = None,
    cwd: Path | None = None,
    env: Mapping[str, str] | None = None,
    overrides: Mapping[str, Any] | None = None,
) -> ProjectConfig:
    """Load configuration with precedence: CLI overrides > environment > config file > defaults."""
    environ = os.environ if env is None else env
    cli_overrides = dict(overrides or {})
    working_dir = (cwd or Path.cwd()).resolve()

    explicit_config = config_path or environ.get("YOUTUBE_CLI_CONFIG")
    resolved_config_path: Path | None = None
    file_data: dict[str, Any] = {}

    if explicit_config:
        resolved_config_path = _resolve_path(explicit_config, working_dir)
        if not resolved_config_path.is_file():
            raise ValueError(f"Config file not found: {resolved_config_path}")
    else:
        resolved_config_path = find_config(working_dir)

    if resolved_config_path is not None:
        loaded = json.loads(resolved_config_path.read_text())
        if not isinstance(loaded, dict):
            raise ValueError(f"{resolved_config_path}: config must be a JSON object.")
        file_data = loaded

    def pick_str(key: str, env_key: str, default: str | None) -> str | None:
        if cli_overrides.get(key) is not None:
            return str(cli_overrides[key])
        if environ.get(env_key):
            return environ[env_key]
        if key in file_data and file_data[key] is not None:
            return str(file_data[key])
        return default

    if cli_overrides.get("auth_dir") is not None:
        auth_dir = _resolve_path(cli_overrides["auth_dir"], working_dir)
    elif environ.get("YOUTUBE_CLI_AUTH_DIR"):
        auth_dir = _resolve_path(environ["YOUTUBE_CLI_AUTH_DIR"], working_dir)
    elif file_data.get("auth_dir"):
        base = resolved_config_path.parent if resolved_config_path is not None else working_dir
        auth_dir = _resolve_path(file_data["auth_dir"], base)
    else:
        auth_dir = DEFAULT_AUTH_DIR

    channel_id = pick_str("channel_id", "YOUTUBE_CLI_CHANNEL_ID", None)
    if channel_id is not None and not channel_id.strip():
        channel_id = None

    timezone_name = pick_str("timezone", "YOUTUBE_CLI_TIMEZONE", "UTC") or "UTC"
    default_time_str = pick_str("default_time", "YOUTUBE_CLI_DEFAULT_TIME", "08:00") or "08:00"
    default_language = pick_str("default_language", "YOUTUBE_CLI_LANGUAGE", "en-US") or "en-US"
    default_audio_language = (
        pick_str("default_audio_language", "YOUTUBE_CLI_AUDIO_LANGUAGE", None) or default_language
    )
    caption_name = pick_str("caption_name", "YOUTUBE_CLI_CAPTION_NAME", "English") or "English"
    category_id = pick_str("category_id", "YOUTUBE_CLI_CATEGORY_ID", "24") or "24"
    url_format = (
        pick_str("url_format", "YOUTUBE_CLI_URL_FORMAT", "https://www.youtube.com/watch?v={video_id}")
        or "https://www.youtube.com/watch?v={video_id}"
    )

    if cli_overrides.get("require_review") is not None:
        require_review = _parse_bool(cli_overrides["require_review"], "require_review")
    elif environ.get("YOUTUBE_CLI_REQUIRE_REVIEW"):
        require_review = _parse_bool(environ["YOUTUBE_CLI_REQUIRE_REVIEW"], "YOUTUBE_CLI_REQUIRE_REVIEW")
    elif "require_review" in file_data:
        require_review = _parse_bool(file_data["require_review"], "require_review")
    else:
        require_review = True

    raw_statuses = file_data.get("publishable_statuses", DEFAULT_PUBLISHABLE_STATUSES)
    if not isinstance(raw_statuses, (list, tuple)) or not all(isinstance(s, str) and s.strip() for s in raw_statuses):
        raise ValueError("publishable_statuses must be a list of non-empty strings.")
    publishable_statuses = tuple(raw_statuses)

    # Validate timezone and time format eagerly.
    try:
        ZoneInfo(timezone_name)
    except Exception as exc:
        raise ValueError(f"Invalid IANA timezone: {timezone_name!r}") from exc
    try:
        time.fromisoformat(default_time_str)
    except ValueError as exc:
        raise ValueError(f"Invalid default_time (expected HH:MM): {default_time_str!r}") from exc

    return ProjectConfig(
        channel_id=channel_id,
        auth_dir=auth_dir,
        timezone=timezone_name,
        default_time=default_time_str,
        default_language=default_language,
        default_audio_language=default_audio_language,
        caption_name=caption_name,
        category_id=category_id,
        url_format=url_format,
        require_review=require_review,
        publishable_statuses=publishable_statuses,
        config_path=resolved_config_path,
    )
