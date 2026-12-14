from __future__ import annotations

import asyncio
import contextlib
import json
import os
import re
import shutil
from collections.abc import Callable, Iterator, Sequence
from pathlib import Path

from getcourse_downloader.domain.events import DownloadEvent, DownloadEventType
from getcourse_downloader.infrastructure.media.progress import MediaProgress
from getcourse_downloader.infrastructure.platform.paths import AppPaths

_FFMPEG_IDLE_SECONDS = 300.0
_STALL_MESSAGE = "Нет прогресса обработки в течение 5 минут"
_PROGRESS_FIELDS = {
    "total_size": "processed_bytes",
    "out_time_us": "media_time_us",
    "frame": "frame",
}


async def _read_progress(stream: asyncio.StreamReader, progress: MediaProgress) -> None:
    sample: dict[str, int] = {}
    async for line in stream:
        key, _, value = line.decode("ascii", errors="replace").strip().partition("=")
        if key == "progress":
            progress.advance(**sample)
            sample.clear()
        elif key in _PROGRESS_FIELDS and value.strip().isdigit():
            sample[_PROGRESS_FIELDS[key]] = int(value)


async def _read_errors(stream: asyncio.StreamReader) -> bytes:
    tail = b""
    while chunk := await stream.read(16384):
        tail = (tail + chunk)[-4096:]
    return tail


def _fragment_chunks(path: Path, normalize: bool) -> Iterator[bytes]:
    chunk_size = 1024 * 1024
    if normalize:
        # SAMPLE-AES needs complete MP4 boxes before the fragment can be sent.
        data = normalize_empty_saiz(path.read_bytes())
        for offset in range(0, len(data), chunk_size):
            yield data[offset : offset + chunk_size]
    else:
        with path.open("rb") as source:
            while chunk := source.read(chunk_size):
                yield chunk


async def _feed_fragments(
    writer: asyncio.StreamWriter,
    sources: Sequence[Path],
    progress: MediaProgress,
    *,
    normalize: bool,
) -> None:
    sent = 0
    try:
        for path in sources:
            for chunk in _fragment_chunks(path, normalize):
                writer.write(chunk)
                await writer.drain()
                sent += len(chunk)
                progress.advance(input_bytes=sent)
                await asyncio.sleep(0)
    finally:
        writer.close()
    await writer.wait_closed()


def _mp4_boxes(data: bytes, start: int, end: int) -> Iterator[tuple[bytes, int, int, int]]:
    position = start
    while position + 8 <= end:
        size = int.from_bytes(data[position : position + 4], "big")
        header_size = 8
        if size == 1:
            if position + 16 > end:
                return
            size = int.from_bytes(data[position + 8 : position + 16], "big")
            header_size = 16
        elif size == 0:
            size = end - position
        if size < header_size or position + size > end:
            return
        yield data[position + 4 : position + 8], position, position + header_size, position + size
        position += size


def normalize_empty_saiz(data: bytes) -> bytes:
    """Hide empty auxiliary-size boxes that FFmpeg rejects before reading cbcs samples."""

    changed: bytearray | None = None
    for kind, _, moof_content, moof_end in _mp4_boxes(data, 0, len(data)):
        if kind != b"moof":
            continue
        for child_kind, _, traf_content, traf_end in _mp4_boxes(data, moof_content, moof_end):
            if child_kind != b"traf":
                continue
            children = list(_mp4_boxes(data, traf_content, traf_end))
            has_saio = any(box_kind == b"saio" for box_kind, *_ in children)
            has_samples = any(
                box_kind == b"senc"
                and box_end - content >= 8
                and int.from_bytes(data[content + 4 : content + 8], "big") > 0
                for box_kind, _, content, box_end in children
            )
            if not (has_saio and has_samples):
                continue
            for box_kind, box_start, content, box_end in children:
                if box_kind == b"saiz" and data[content:box_end] == b"\x00" * 9:
                    if changed is None:
                        changed = bytearray(data)
                    changed[box_start + 4 : box_start + 8] = b"free"
    return bytes(changed) if changed is not None else data


def _supports_sample_aes(version_output: str) -> bool:
    release = re.search(r"^ffmpeg version (\d+)\.(\d+)", version_output)
    if release is not None:
        return (int(release.group(1)), int(release.group(2))) >= (6, 1)
    libavformat = re.search(r"^libavformat\s+(\d+)\.", version_output, flags=re.MULTILINE)
    return libavformat is not None and int(libavformat.group(1)) >= 60


class FfmpegMuxer:
    def __init__(self, paths: AppPaths) -> None:
        self._paths = paths

    def executable(self) -> str:
        bundled = self._paths.resources / "ffmpeg.exe"
        if bundled.is_file():
            return str(bundled.resolve())
        system = shutil.which("ffmpeg")
        if system:
            return system
        raise FileNotFoundError(
            "ffmpeg не найден. Установите его в PATH или поместите ffmpeg.exe в resources/."
        )

    def probe_executable(self) -> str | None:
        bundled = self._paths.resources / "ffprobe.exe"
        if bundled.is_file():
            return str(bundled.resolve())
        return shutil.which("ffprobe")

    async def sample_aes_support(self) -> tuple[bool, str]:
        flags = getattr(__import__("subprocess"), "CREATE_NO_WINDOW", 0) if os.name == "nt" else 0
        process = await asyncio.create_subprocess_exec(
            self.executable(),
            "-version",
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.STDOUT,
            creationflags=flags,
        )
        try:
            stdout, _ = await asyncio.wait_for(process.communicate(), timeout=15)
        except TimeoutError:
            return False, "Не удалось проверить версию FFmpeg"
        finally:
            if process.returncode is None:
                with contextlib.suppress(ProcessLookupError):
                    process.kill()
                await process.wait()
        output = stdout.decode("utf-8", errors="replace")
        if process.returncode == 0 and _supports_sample_aes(output):
            return True, ""
        return False, "Для расшифровки SAMPLE-AES требуется FFmpeg 6.1 или новее"

    async def mux(
        self,
        source: Path,
        destination: Path,
        *,
        is_cancelled: Callable[[], bool] | None = None,
        progress: MediaProgress | None = None,
    ) -> tuple[bool, str]:
        return await self._run_mux(
            ("-y", "-i", str(source), "-c", "copy", "-bsf:a", "aac_adtstoasc", str(destination)),
            is_cancelled=is_cancelled,
            progress=progress,
        )

    async def mux_fragments(
        self,
        sources: Sequence[Path],
        destination: Path,
        *,
        is_cancelled: Callable[[], bool] | None = None,
        progress: MediaProgress | None = None,
    ) -> tuple[bool, str]:
        """Read a continuous transport stream or init + fMP4 fragments in playlist order."""
        return await self._run_mux(
            (
                "-y",
                "-v",
                "error",
                "-xerror",
                "-i",
                "pipe:0",
                "-c",
                "copy",
                "-bsf:a",
                "aac_adtstoasc",
                str(destination),
            ),
            sources=sources,
            is_cancelled=is_cancelled,
            progress=progress,
        )

    async def mux_concat(
        self,
        source: Path,
        destination: Path,
        *,
        is_cancelled: Callable[[], bool] | None = None,
        progress: MediaProgress | None = None,
    ) -> tuple[bool, str]:
        return await self._run_mux(
            (
                "-y",
                "-f",
                "concat",
                "-safe",
                "0",
                "-i",
                str(source),
                "-c",
                "copy",
                "-bsf:a",
                "aac_adtstoasc",
                str(destination),
            ),
            is_cancelled=is_cancelled,
            progress=progress,
        )

    async def decrypt_file(
        self,
        source: Path,
        destination: Path,
        *,
        decryption_key_hex: str,
        is_cancelled: Callable[[], bool] | None = None,
        progress: MediaProgress | None = None,
    ) -> tuple[bool, str]:
        self._validate_decryption_key(decryption_key_hex)
        return await self._run_mux(
            (
                "-y",
                "-v",
                "error",
                "-decryption_key",
                decryption_key_hex,
                "-i",
                str(source),
                "-map",
                "0",
                "-c",
                "copy",
                str(destination),
            ),
            is_cancelled=is_cancelled,
            progress=progress,
            redactions=(decryption_key_hex,),
        )

    async def merge_audio_video(
        self,
        video: Path,
        audio: Path,
        destination: Path,
        *,
        is_cancelled: Callable[[], bool] | None = None,
        progress: MediaProgress | None = None,
    ) -> tuple[bool, str]:
        return await self._run_mux(
            (
                "-y",
                "-v",
                "error",
                "-i",
                str(video),
                "-i",
                str(audio),
                "-map",
                "0:v:0",
                "-map",
                "1:a:0",
                "-c",
                "copy",
                str(destination),
            ),
            is_cancelled=is_cancelled,
            progress=progress,
        )

    async def decrypt_fragments(
        self,
        sources: Sequence[Path],
        destination: Path,
        *,
        decryption_key_hex: str,
        is_cancelled: Callable[[], bool] | None = None,
        progress: MediaProgress | None = None,
    ) -> tuple[bool, str]:
        self._validate_decryption_key(decryption_key_hex)
        return await self._run_mux(
            (
                "-y",
                "-v",
                "error",
                "-decryption_key",
                decryption_key_hex,
                "-i",
                "pipe:0",
                "-map",
                "0",
                "-c",
                "copy",
                str(destination),
            ),
            sources=sources,
            normalize=True,
            is_cancelled=is_cancelled,
            progress=progress,
            redactions=(decryption_key_hex,),
        )

    @staticmethod
    def _validate_decryption_key(value: str) -> None:
        if len(value) != 32 or re.fullmatch(r"[0-9a-fA-F]{32}", value) is None:
            raise ValueError("FFmpeg decryption key must contain 32 hexadecimal characters")

    async def _run_mux(
        self,
        arguments: tuple[str, ...],
        *,
        is_cancelled: Callable[[], bool] | None,
        progress: MediaProgress | None,
        sources: Sequence[Path] | None = None,
        normalize: bool = False,
        redactions: tuple[str, ...] = (),
    ) -> tuple[bool, str]:
        if is_cancelled and is_cancelled():
            return False, "cancelled"
        if progress is None:
            progress = MediaProgress(DownloadEvent(DownloadEventType.PROGRESS, stage="ffmpeg"))
        flags = getattr(__import__("subprocess"), "CREATE_NO_WINDOW", 0) if os.name == "nt" else 0
        process = await asyncio.create_subprocess_exec(
            self.executable(),
            "-abort_on",
            "empty_output",
            "-nostats",
            "-progress",
            "pipe:1",
            "-stats_period",
            "2",
            *arguments,
            stdin=asyncio.subprocess.PIPE if sources is not None else asyncio.subprocess.DEVNULL,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
            creationflags=flags,
        )
        assert process.stdout is not None and process.stderr is not None
        errors = asyncio.create_task(_read_errors(process.stderr))
        reader = asyncio.create_task(_read_progress(process.stdout, progress))
        tasks: list[asyncio.Task[object]] = [errors, reader, asyncio.create_task(process.wait())]
        writer = None
        if sources is not None:
            assert process.stdin is not None
            writer = asyncio.create_task(
                _feed_fragments(process.stdin, sources, progress, normalize=normalize)
            )
            tasks.append(writer)
        try:
            pending = set(tasks)
            while pending:
                if is_cancelled and is_cancelled():
                    return False, "cancelled"
                if progress.idle >= _FFMPEG_IDLE_SECONDS:
                    progress.stalled = True
                    return False, _STALL_MESSAGE
                done, pending = await asyncio.wait(
                    pending, timeout=0.1, return_when=asyncio.FIRST_COMPLETED
                )
                for task in done:
                    task.result()
        except OSError as error:
            message = str(error)
        else:
            if process.returncode == 0:
                return True, ""
            message = errors.result().decode("utf-8", errors="replace")
        finally:
            if process.returncode is None:
                with contextlib.suppress(ProcessLookupError):
                    process.kill()
            # Drain both pipes even when the writer is blocked or the parent was cancelled.
            if writer is not None:
                writer.cancel()
            await asyncio.gather(*tasks, return_exceptions=True)
            await process.wait()
        for secret in redactions:
            message = message.replace(secret, "[redacted]")
        return False, message[-300:]

    async def probe_height(self, media: Path) -> int | None:
        executable = self.probe_executable()
        if not executable:
            return None
        flags = getattr(__import__("subprocess"), "CREATE_NO_WINDOW", 0) if os.name == "nt" else 0
        process = await asyncio.create_subprocess_exec(
            executable,
            "-v",
            "error",
            "-select_streams",
            "v:0",
            "-show_entries",
            "stream=height",
            "-of",
            "json",
            str(media),
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.DEVNULL,
            creationflags=flags,
        )
        try:
            stdout, _ = await asyncio.wait_for(process.communicate(), timeout=15)
        except TimeoutError:
            return None
        finally:
            if process.returncode is None:
                with contextlib.suppress(ProcessLookupError):
                    process.kill()
                await process.wait()
        if process.returncode != 0:
            return None
        try:
            payload = json.loads(stdout.decode("utf-8", errors="replace"))
            streams = payload.get("streams", [])
            height = streams[0].get("height") if streams else None
            return height if isinstance(height, int) and height > 0 else None
        except (AttributeError, IndexError, json.JSONDecodeError):
            return None
