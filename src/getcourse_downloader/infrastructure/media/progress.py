from __future__ import annotations

import time
from dataclasses import replace

from getcourse_downloader.application.ports.download import EventHandler
from getcourse_downloader.domain.events import DownloadEvent, DownloadEventType


class MediaProgress:
    """Track one processing attempt. Repeated FFmpeg samples cannot extend its deadline."""

    def __init__(self, event: DownloadEvent, emit: EventHandler | None = None) -> None:
        self.stalled = False
        self.event = event
        self._emit = emit
        self.started = self.last_change = self._last_report = time.monotonic()
        if emit:
            emit(event)

    @property
    def idle(self) -> float:
        return time.monotonic() - self.last_change

    def advance(
        self,
        *,
        current: int = 0,
        processed_bytes: int = 0,
        input_bytes: int = 0,
        media_time_us: int = 0,
        frame: int = 0,
    ) -> None:
        def increased(previous: int | None, value: int) -> int | None:
            return value if value > (previous or 0) else previous

        updated = replace(
            self.event,
            current=increased(self.event.current, current),
            processed_bytes=increased(self.event.processed_bytes, processed_bytes),
            input_bytes=increased(self.event.input_bytes, input_bytes),
            media_time_us=increased(self.event.media_time_us, media_time_us),
            frame=increased(self.event.frame, frame),
        )
        if updated == self.event:
            return
        now = time.monotonic()
        self.last_change = now
        self.event = replace(updated, elapsed_seconds=int(now - self.started))
        finished = self.event.total and self.event.current == self.event.total
        if self._emit and (finished or now - self._last_report >= 2):
            self._emit(self.event)
            self._last_report = now

    def failure(self, message: str) -> DownloadEvent:
        return replace(
            self.event,
            type=DownloadEventType.ERROR,
            message=message,
            level="error",
            error_code="FFMPEG_STALLED" if self.stalled else "FFMPEG_FAILED",
            idle_seconds=int(self.idle),
            elapsed_seconds=int(time.monotonic() - self.started),
        )
