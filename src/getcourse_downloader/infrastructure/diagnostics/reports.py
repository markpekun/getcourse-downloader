from __future__ import annotations

import hashlib
import json
import re
from collections.abc import Mapping
from pathlib import Path
from urllib.parse import urlsplit, urlunsplit

from getcourse_downloader.domain.events import DownloadEvent, DownloadEventType
from getcourse_downloader.infrastructure.storage.json_repositories import _write_json_atomic

_URL_PATTERN = re.compile(r"https?://[^\s<>\"']+", re.IGNORECASE)


def _without_query(value: str) -> str:
    try:
        parts = urlsplit(value)
    except ValueError:
        return "<некорректный URL>"
    authority = parts.netloc.rsplit("@", maxsplit=1)[-1]
    return urlunsplit((parts.scheme, authority, parts.path, "", ""))


def _source_host(value: str) -> str:
    try:
        parts = urlsplit(value if "://" in value else f"//{value}")
    except ValueError:
        return ""
    return parts.netloc.rsplit("@", maxsplit=1)[-1]


def _sanitize_text(value: str) -> str:
    return _URL_PATTERN.sub(lambda match: _without_query(match.group(0)), value)


class DownloadDiagnostics:
    """Writes one sanitized JSON report per failed lesson and download run."""

    @staticmethod
    def read(path: Path) -> str:
        payload = json.loads(path.read_text(encoding="utf-8-sig"))
        return json.dumps(payload, ensure_ascii=False, indent=2, sort_keys=True)

    def __init__(self, data_directory: Path, *, app_version: str = "") -> None:
        self._root = data_directory / "diagnostics"
        self._lesson_root = self._root / "lessons"
        self._app_version = app_version
        self._failed_lessons: dict[str, dict[str, object]] = {}
        self._no_video_lessons: dict[str, dict[str, object]] = {}
        self._global_errors: list[dict[str, str | int]] = []

    def record(self, event: DownloadEvent) -> Path | None:
        reportable = {
            DownloadEventType.ERROR,
            DownloadEventType.LESSON_FAILED,
            DownloadEventType.LESSON_NO_VIDEO,
        }
        if event.type not in reportable:
            return None
        if not event.lesson:
            if event.type is not DownloadEventType.ERROR:
                return None
            self._global_errors.append(
                {
                    "error_code": event.error_code or "DOWNLOAD_FAILED",
                    "stage": event.stage,
                    "summary": _sanitize_text(event.message),
                    **(
                        {"tls_verify_code": event.tls_verify_code}
                        if event.tls_verify_code is not None
                        else {}
                    ),
                }
            )
            return None
        key = event.lesson_url or event.lesson
        reports = (
            self._no_video_lessons
            if event.type is DownloadEventType.LESSON_NO_VIDEO
            else self._failed_lessons
        )
        if key in reports:
            return self._lesson_root / f"{self._file_stem(key)}.json"
        report = self.describe(event, app_version=self._app_version)
        self._lesson_root.mkdir(parents=True, exist_ok=True)
        target = self._lesson_root / f"{self._file_stem(key)}.json"
        self._write_json(target, report)
        reports[key] = report
        return target

    def finish(
        self,
        *,
        total: int,
        downloaded: int,
        already_present: int,
        no_video: int,
    ) -> Path:
        self._root.mkdir(parents=True, exist_ok=True)
        report = {
            "counts": {
                "total": total,
                "downloaded": downloaded,
                "already_present": already_present,
                "no_video": no_video,
                "failed": len(self._failed_lessons),
            },
            "failed_lessons": list(self._failed_lessons.values()),
            "no_video_lessons": list(self._no_video_lessons.values()),
            "global_errors": self._global_errors,
        }
        target = self._root / "last-run.json"
        self._write_json(target, report)
        return target

    @staticmethod
    def describe(event: DownloadEvent, *, app_version: str = "") -> dict[str, object]:
        """Build the same sanitized details for a file and an in-memory preview."""
        source_host = _source_host(event.source_host or event.lesson_url)
        return {
            "app_version": app_version,
            "error_code": event.error_code or DownloadDiagnostics._default_error_code(event),
            "lesson": event.lesson,
            "lesson_url": _without_query(event.lesson_url),
            "progress": {"current": event.current, "total": event.total},
            **{
                name: value
                for name, value in (
                    ("processed_bytes", event.processed_bytes),
                    ("input_bytes", event.input_bytes),
                    ("media_time_us", event.media_time_us),
                    ("frame", event.frame),
                    ("elapsed_seconds", event.elapsed_seconds),
                    ("idle_seconds", event.idle_seconds),
                    ("tls_verify_code", event.tls_verify_code),
                )
                if value is not None
            },
            "quality": event.quality,
            "source_host": source_host,
            "stage": event.stage,
            "summary": _sanitize_text(event.message),
        }

    @staticmethod
    def _default_error_code(event: DownloadEvent) -> str:
        if event.type is DownloadEventType.LESSON_NO_VIDEO:
            return "VIDEO_NOT_FOUND"
        return "DOWNLOAD_FAILED"

    @staticmethod
    def _file_stem(key: str) -> str:
        return hashlib.sha256(key.encode("utf-8")).hexdigest()[:16]

    @staticmethod
    def _write_json(path: Path, data: Mapping[str, object]) -> None:
        _write_json_atomic(path, data)
