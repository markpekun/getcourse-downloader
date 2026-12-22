from __future__ import annotations

import asyncio
import hashlib
import json
import os
import re
import shutil
import ssl
import time
from collections.abc import Callable
from contextlib import AsyncExitStack, asynccontextmanager
from dataclasses import dataclass
from enum import StrEnum
from functools import cache
from pathlib import Path
from typing import Any, Literal
from urllib.parse import parse_qsl, urlencode, urljoin, urlsplit, urlunsplit

import aiohttp
import certifi

from getcourse_downloader.application.ports.download import EventHandler
from getcourse_downloader.domain.events import DownloadEvent, DownloadEventType
from getcourse_downloader.infrastructure.media.ffmpeg import FfmpegMuxer, normalize_empty_saiz
from getcourse_downloader.infrastructure.media.progress import MediaProgress
from getcourse_downloader.infrastructure.media.segment_transfer import (
    TRANSIENT_STATUSES,
    SegmentPool,
    save_segment,
)
from getcourse_downloader.infrastructure.storage.filenames import (
    existing_output_paths,
    quality_suffixed_path,
)

_PROGRESS_UPDATE_SECONDS = 0.25
_SPEED_UPDATE_SECONDS = 3.0
_monotonic = time.monotonic
_TRANSIENT_SEGMENT_ERRORS = {
    "NETWORK_TIMEOUT",
    "CONNECTION_FAILED",
    *(f"HTTP_{status}" for status in TRANSIENT_STATUSES),
}
_VOLATILE_QUERY_PARAMETERS = {
    "access_token",
    "auth",
    "authorization",
    "exp",
    "expire",
    "expires",
    "expiration",
    "hdntl",
    "hdnts",
    "jwt",
    "kcd",
    "key-pair-id",
    "pathsig",
    "policy",
    "sig",
    "sign",
    "signature",
    "token",
}
# OpenSSL X509_V_ERR_* values from SSLCertVerificationError.verify_code.
_TLS_VERIFY_REASONS = {
    2: "не найден сертификат издателя",
    9: "срок действия сертификата ещё не начался",
    10: "срок действия сертификата истёк",
    18: "самоподписанный сертификат сервера отсутствует в доверенных",
    19: "в цепочке есть недоверенный самоподписанный сертификат",
    20: "не найден доверенный сертификат издателя",
    21: "не удалось проверить подпись сертификата сервера",
    23: "сертификат отозван",
    27: "сертификат не считается доверенным для этой цели",
    62: "сертификат не соответствует имени сервера",
    64: "сертификат не соответствует IP-адресу сервера",
}
_TLS_CERTIFICATE_EXPIRED = 10
_GETCOURSE_CDN_SUFFIX = ".vhcdn.com"


@cache
def _public_ca_context() -> ssl.SSLContext:
    return ssl.create_default_context(cafile=certifi.where())


@dataclass(frozen=True, slots=True)
class _DownloadFailure:
    code: str
    summary: str
    tls_verify_code: int | None = None
    source_host: str = ""


def _download_error_details(error: BaseException, *, playlist: bool = False) -> _DownloadFailure:
    if isinstance(error, aiohttp.ClientResponseError) and error.status:
        return _DownloadFailure(f"HTTP_{error.status}", f"Сервер вернул HTTP {error.status}")
    if isinstance(error, aiohttp.ClientConnectorDNSError):
        return _DownloadFailure("DNS_FAILED", "Не удалось найти сервер видео")
    if isinstance(error, aiohttp.ClientConnectorCertificateError):
        summary = "Не удалось проверить HTTPS-сертификат сервера видео"
        verify_code = getattr(error.certificate_error, "verify_code", None)
        if type(verify_code) is not int:
            return _DownloadFailure("TLS_FAILED", summary, source_host=error.host)
        reason = _TLS_VERIFY_REASONS.get(verify_code)
        if reason:
            summary = f"{summary} — {reason}"
        return _DownloadFailure(
            "TLS_FAILED", f"{summary} (код OpenSSL {verify_code})", verify_code, error.host
        )
    if isinstance(error, (asyncio.TimeoutError, TimeoutError, aiohttp.ServerTimeoutError)):
        return _DownloadFailure("NETWORK_TIMEOUT", "Превышено время ожидания ответа сервера видео")
    if isinstance(error, aiohttp.ClientConnectorError):
        return _DownloadFailure("CONNECTION_FAILED", "Не удалось подключиться к серверу видео")
    if isinstance(error, OSError) and str(error) == "empty HLS segment":
        return _DownloadFailure("EMPTY_SEGMENT", "Сервер вернул пустой сегмент видео")
    if playlist:
        return _DownloadFailure("PLAYLIST_REQUEST_FAILED", "Не удалось получить плейлист видео")
    return _DownloadFailure("SEGMENT_REQUEST_FAILED", "Не удалось получить сегмент видео")


def extract_quality(url: str) -> int:
    path = url.split("?", 1)[0]
    numeric_parts = [part for part in path.split("/") if part.isdigit()]
    return int(numeric_parts[-1]) if numeric_parts else 0


@dataclass(frozen=True, slots=True)
class HlsVariant:
    url: str
    height: int = 0
    bandwidth: int = 0
    audio_url: str = ""


class HlsKeyError(ValueError):
    """A media playlist has no usable clear-key SAMPLE-AES declaration."""


@dataclass(frozen=True, slots=True)
class HlsKeyDeclaration:
    method: str
    uri: str
    key_format: str = "identity"


@dataclass(frozen=True, slots=True)
class HlsByteRange:
    offset: int
    length: int


@dataclass(frozen=True, slots=True)
class HlsMediaResource:
    url: str
    byte_range: HlsByteRange | None
    role: Literal["init", "media"]
    duration: float | None = None


def _hls_attributes(attribute_list: str) -> dict[str, str]:
    attributes: dict[str, str] = {}
    position = 0
    while position < len(attribute_list):
        match = re.match(r"([A-Za-z0-9-]+)=", attribute_list[position:])
        if match is None:
            raise HlsKeyError("invalid HLS key attribute")
        name = match.group(1).upper()
        position += match.end()
        if position < len(attribute_list) and attribute_list[position] == '"':
            end = attribute_list.find('"', position + 1)
            if end == -1:
                raise HlsKeyError("unterminated HLS key string")
            value = attribute_list[position + 1 : end]
            position = end + 1
        else:
            end = attribute_list.find(",", position)
            if end == -1:
                end = len(attribute_list)
            value = attribute_list[position:end]
            position = end
        if not value or name in attributes:
            raise HlsKeyError("invalid HLS key attribute")
        attributes[name] = value
        if position < len(attribute_list):
            if attribute_list[position] != ",":
                raise HlsKeyError("invalid HLS key separator")
            position += 1
    return attributes


def parse_key_tag(line: str, playlist_url: str) -> HlsKeyDeclaration | None:
    """Parse one identity SAMPLE-AES key tag without retaining its signed query."""

    if not line.startswith(("#EXT-X-KEY:", "#EXT-X-SESSION-KEY:")):
        raise HlsKeyError("not an HLS key tag")
    attributes = _hls_attributes(line.split(":", 1)[1])
    method = attributes.get("METHOD", "").upper()
    if method == "NONE":
        return None
    if method != "SAMPLE-AES":
        raise HlsKeyError(f"unsupported HLS encryption method {method or 'missing'}")
    key_format = attributes.get("KEYFORMAT", "identity").casefold()
    if key_format != "identity":
        raise HlsKeyError("SAMPLE-AES requires KEYFORMAT=identity")
    uri = attributes.get("URI")
    if uri is None:
        raise HlsKeyError("SAMPLE-AES key URI is missing")
    absolute_uri = urljoin(playlist_url, uri)
    if urlsplit(absolute_uri).scheme.casefold() != "https":
        raise HlsKeyError("SAMPLE-AES key URI must use HTTPS")
    return HlsKeyDeclaration(method, absolute_uri, key_format)


def parse_session_key(playlist: str, playlist_url: str) -> HlsKeyDeclaration | None:
    for raw_line in playlist.splitlines():
        line = raw_line.strip()
        if line.startswith("#EXT-X-SESSION-KEY:"):
            return parse_key_tag(line, playlist_url)
    return None


def _parse_byte_range(value: str, *, implicit_offset: int | None) -> HlsByteRange:
    length_text, separator, offset_text = value.partition("@")
    try:
        length = int(length_text)
        offset = int(offset_text) if separator else implicit_offset
    except ValueError as error:
        raise HlsKeyError("invalid HLS byte range") from error
    if length <= 0:
        raise HlsKeyError("HLS byte range length must be positive")
    if offset is None:
        raise HlsKeyError("implicit HLS byte range has no preceding offset")
    if offset < 0:
        raise HlsKeyError("HLS byte range offset must not be negative")
    return HlsByteRange(offset, length)


def parse_media_resources(playlist: str, playlist_url: str) -> tuple[HlsMediaResource, ...]:
    """Return the exact init/media byte sequence represented by an HLS playlist."""

    resources: list[HlsMediaResource] = []
    pending_init: HlsMediaResource | None = None
    pending_range: str | None = None
    duration: float | None = None
    next_offset_by_url: dict[str, int] = {}
    for raw_line in playlist.splitlines():
        line = raw_line.strip()
        if not line:
            continue
        if line.startswith("#EXTINF:"):
            seconds = line.split(":", 1)[1].split(",", 1)[0].strip()
            duration = float(seconds) if re.fullmatch(r"[0-9]{1,9}(?:\.[0-9]+)?", seconds) else None
            continue
        if line.startswith("#EXT-X-MAP:"):
            attributes = _hls_attributes(line.split(":", 1)[1])
            uri = attributes.get("URI")
            if uri is None:
                raise HlsKeyError("EXT-X-MAP URI is missing")
            url = urljoin(playlist_url, uri)
            value = attributes.get("BYTERANGE")
            byte_range = (
                _parse_byte_range(value, implicit_offset=None) if value is not None else None
            )
            pending_init = HlsMediaResource(url, byte_range, "init")
            continue
        if line.startswith("#EXT-X-BYTERANGE:"):
            pending_range = line.split(":", 1)[1]
            continue
        if line.startswith("#"):
            continue
        url = urljoin(playlist_url, line)
        if urlsplit(url).path.casefold().endswith(".m3u8"):
            continue
        byte_range = None
        if pending_range is not None:
            byte_range = _parse_byte_range(
                pending_range,
                implicit_offset=next_offset_by_url.get(url),
            )
            next_offset_by_url[url] = byte_range.offset + byte_range.length
            pending_range = None
        if pending_init is not None:
            init_parts = urlsplit(pending_init.url)
            media_parts = urlsplit(url)
            if not init_parts.query and (
                init_parts.scheme,
                init_parts.netloc,
                init_parts.path,
            ) == (
                media_parts.scheme,
                media_parts.netloc,
                media_parts.path,
            ):
                pending_init = HlsMediaResource(url, pending_init.byte_range, "init")
            resources.append(pending_init)
            pending_init = None
        resources.append(HlsMediaResource(url, byte_range, "media", duration))
        duration = None

    if pending_range is not None:
        raise HlsKeyError("HLS byte range has no media URI")
    return tuple(resources)


def has_unsupported_hls_encryption(text: str) -> str | None:
    """Return a protected method that is outside the clear-key SAMPLE-AES scope."""

    for raw_line in text.splitlines():
        line = raw_line.strip()
        if not line.startswith(("#EXT-X-KEY:", "#EXT-X-SESSION-KEY:")):
            continue
        try:
            attributes = _hls_attributes(line.split(":", 1)[1])
        except HlsKeyError:
            return "UNKNOWN"
        method = attributes.get("METHOD", "").upper()
        if method == "NONE":
            continue
        key_format = attributes.get("KEYFORMAT", "identity").casefold()
        if method == "SAMPLE-AES" and key_format == "identity":
            continue
        return method or "UNKNOWN"
    return None


def parse_master_variants(text: str, master_url: str) -> tuple[HlsVariant, ...]:
    audio_groups: dict[str, str] = {}
    for raw_line in text.strip().splitlines():
        line = raw_line.strip()
        if not line.startswith("#EXT-X-MEDIA:"):
            continue
        try:
            audio_attributes = _hls_attributes(line.split(":", 1)[1])
        except HlsKeyError:
            continue
        if audio_attributes.get("TYPE", "").upper() != "AUDIO":
            continue
        group_id = audio_attributes.get("GROUP-ID")
        uri = audio_attributes.get("URI")
        if group_id and uri:
            audio_groups[group_id] = urljoin(master_url, uri)

    variants: list[HlsVariant] = []
    stream_attributes: str | None = None
    for raw_line in text.strip().splitlines():
        line = raw_line.strip()
        if line.startswith("#EXT-X-STREAM-INF:"):
            stream_attributes = line
        elif line and not line.startswith("#") and stream_attributes is not None:
            absolute_url = urljoin(master_url, line)
            resolution = re.search(r"(?:[:,])RESOLUTION=\d+x(\d+)", stream_attributes)
            bandwidth = re.search(r"(?:[:,])BANDWIDTH=(\d+)", stream_attributes)
            try:
                audio_group = _hls_attributes(stream_attributes.split(":", 1)[1]).get("AUDIO", "")
            except HlsKeyError:
                audio_group = ""
            variants.append(
                HlsVariant(
                    absolute_url,
                    int(resolution.group(1)) if resolution else extract_quality(absolute_url),
                    int(bandwidth.group(1)) if bandwidth else 0,
                    audio_groups.get(audio_group, ""),
                )
            )
            stream_attributes = None
    return tuple(variants)


def parse_master_playlist(text: str, master_url: str) -> dict[int, str]:
    return {
        variant.height: variant.url
        for variant in parse_master_variants(text, master_url)
        if variant.height > 0
    }


def is_hls_playlist(text: str) -> bool:
    return text.lstrip().startswith("#EXTM3U")


def is_hls_master_playlist(text: str) -> bool:
    return is_hls_playlist(text) and "#EXT-X-STREAM-INF" in text


def encrypted_hls_method(text: str) -> str | None:
    for raw_line in text.splitlines():
        line = raw_line.strip()
        if not line.startswith(("#EXT-X-KEY:", "#EXT-X-SESSION-KEY:")):
            continue
        match = re.search(r"(?::|,)METHOD=([^,]+)", line, flags=re.IGNORECASE)
        if match:
            method = match.group(1).strip().upper()
            if method != "NONE":
                return method
    return None


def select_quality_url(qualities: dict[int, str], quality: str) -> str | None:
    if not qualities:
        return None
    available = sorted(qualities)
    if not quality or quality == "auto":
        return qualities[available[-1]]
    target = int(quality)
    if target in qualities:
        return qualities[target]
    below = [candidate for candidate in available if candidate < target]
    return qualities[below[-1] if below else available[0]]


def select_stream_playlist_url(text: str, playlist_url: str, quality: str) -> str | None:
    variant = select_stream_variant(text, playlist_url, quality)
    return variant.url if variant is not None else None


def select_stream_variant(text: str, playlist_url: str, quality: str) -> HlsVariant | None:
    if is_hls_master_playlist(text):
        variants = parse_master_variants(text, playlist_url)
        qualities = {variant.height: variant.url for variant in variants if variant.height > 0}
        if qualities:
            selected_url = select_quality_url(qualities, quality)
            return next((variant for variant in variants if variant.url == selected_url), None)
        return max(variants, key=lambda variant: variant.bandwidth) if variants else None
    if is_hls_playlist(text):
        return HlsVariant(playlist_url)
    return None


def extract_segment_urls(playlist: str, playlist_url: str) -> list[str]:
    segments: list[str] = []
    for raw_line in playlist.splitlines():
        line = raw_line.strip()
        if not line or line.startswith("#"):
            continue
        absolute_url = urljoin(playlist_url, line)
        if urlsplit(absolute_url).path.casefold().endswith(".m3u8"):
            continue
        segments.append(absolute_url)
    return segments


def canonical_media_url(url: str) -> str:
    """Retain media identity without persisting query values or rotating credentials."""

    parts = urlsplit(url)
    identity = sorted(
        (key, value)
        for key, value in parse_qsl(parts.query, keep_blank_values=True)
        if key.casefold() not in _VOLATILE_QUERY_PARAMETERS
        and not key.casefold().startswith(("x-amz-", "x-goog-"))
    )
    digest = hashlib.sha256(urlencode(identity).encode("utf-8")).hexdigest() if identity else ""
    return urlunsplit((parts.scheme.casefold(), parts.netloc.casefold(), parts.path, "", digest))


class HlsDownloadStatus(StrEnum):
    DOWNLOADED = "downloaded"
    ALREADY_PRESENT = "already_present"
    FAILED = "failed"
    CANCELLED = "cancelled"


@dataclass(frozen=True, slots=True)
class HlsDownloadResult:
    status: HlsDownloadStatus
    resumed_segments: int = 0
    total_segments: int = 0
    output_path: Path | None = None
    quality: str = ""


def _checkpoint_path(output_mp4: Path) -> Path:
    return output_mp4.with_name(f".{output_mp4.name}.gcd-part")


def _reset_checkpoint(checkpoint: Path, output_mp4: Path) -> None:
    expected = _checkpoint_path(output_mp4)
    if checkpoint.resolve() != expected.resolve():
        raise ValueError("Refusing to remove an unexpected checkpoint path")
    if checkpoint.is_symlink() or checkpoint.is_file():
        checkpoint.unlink(missing_ok=True)
    elif checkpoint.is_dir():
        shutil.rmtree(checkpoint)


def _write_json_atomic(path: Path, payload: object) -> None:
    temporary = path.with_name(f".{path.name}.tmp")
    with temporary.open("w", encoding="utf-8") as stream:
        json.dump(payload, stream, ensure_ascii=False, indent=2)
        stream.write("\n")
        stream.flush()
        os.fsync(stream.fileno())
    os.replace(temporary, path)


def _write_binary_stream(
    path: Path,
    segment_paths: list[Path],
    progress: MediaProgress,
    is_cancelled: Callable[[], bool] | None,
    *,
    normalize: bool = False,
) -> bool:
    """Copy in playback order, keeping the checkpoint usable on cancellation."""
    temporary = path.with_name(f"{path.name}.tmp")
    with temporary.open("wb") as destination:
        for index, segment_path in enumerate(segment_paths, 1):
            if is_cancelled and is_cancelled():
                return False
            if normalize:
                destination.write(normalize_empty_saiz(segment_path.read_bytes()))
            else:
                with segment_path.open("rb") as source:
                    while chunk := source.read(1024 * 1024):
                        if is_cancelled and is_cancelled():
                            return False
                        destination.write(chunk)
                        progress.advance(processed_bytes=destination.tell())
            progress.advance(current=index, processed_bytes=destination.tell())
    os.replace(temporary, path)
    return True


def _write_concat_list(
    path: Path,
    segment_paths: list[Path],
    progress: MediaProgress | None = None,
    is_cancelled: Callable[[], bool] | None = None,
    *,
    resources: tuple[HlsMediaResource, ...] = (),
) -> bool:
    """Write an FFmpeg concat-demuxer list inside the checkpoint."""
    with path.open("w", encoding="utf-8") as stream:
        stream.write("ffconcat version 1.0\n")
        for index, segment in enumerate(segment_paths, 1):
            if is_cancelled and is_cancelled():
                return False
            value = segment.resolve().as_posix().replace("'", r"'\''")
            stream.write(f"file '{value}'\n")
            if resources:
                duration = resources[index - 1].duration
                if duration:
                    stream.write(f"duration {duration:.6f}\n")
            if progress:
                progress.advance(current=index)
    return True


def _can_stream(playlist: str, resources: tuple[HlsMediaResource, ...], first: Path) -> bool:
    if any(line.strip() == "#EXT-X-DISCONTINUITY" for line in playlist.splitlines()):
        return False
    init_count = sum(item.role == "init" for item in resources)
    if init_count:
        return init_count == 1 and resources[0].role == "init"
    # A playlist may contain independent MP4 or AAC files even without EXT-X-MAP.
    with first.open("rb") as source:
        header = source.read(377)
    # MPEG-TS uses a 0x47 sync byte at the start of every 188-byte packet.
    return header[::188] == b"\x47" * 3


def _matches_timeline(resources: tuple[HlsMediaResource, ...], progress: MediaProgress) -> bool:
    """Retry with seekable inputs if stream copy lost time across a timestamp reset."""
    actual = progress.event.media_time_us
    if actual is None:
        return True
    expected = 0.0
    for item in resources:
        if item.role == "media":
            if not item.duration:
                return True
            expected += item.duration
    # Allow for encoder padding and per-segment rounding in HLS manifests.
    return abs(actual / 1_000_000 - expected) <= max(0.5, expected * 0.001)


def _allows_local_decryption_fallback(message: str) -> bool:
    normalized = message.casefold()
    return bool(normalized) and normalized != "cancelled"


def _prepare_checkpoint(
    output_mp4: Path,
    *,
    lesson_url: str,
    requested_quality: str,
    playlist_url: str,
    segment_urls: list[str],
    segment_encryption: list[dict[str, str | int] | None] | None = None,
    resource_ranges: list[HlsByteRange | None] | None = None,
    resource_roles: list[str] | None = None,
    selected_height: int = 0,
) -> tuple[Path, list[Path], int]:
    checkpoint = _checkpoint_path(output_mp4)
    manifest_path = checkpoint / "manifest.json"
    canonical_segments = [canonical_media_url(url) for url in segment_urls]
    ranges = resource_ranges or [None] * len(segment_urls)
    roles = resource_roles or ["media"] * len(segment_urls)
    expected_manifest: dict[str, Any] = {
        "schema_version": 3,
        "lesson_url": lesson_url,
        "requested_quality": requested_quality,
        "playlist_url": canonical_media_url(playlist_url),
        "resources": [
            {
                "role": role,
                "url": url,
                "offset": byte_range.offset if byte_range else None,
                "length": byte_range.length if byte_range else None,
            }
            for role, url, byte_range in zip(roles, canonical_segments, ranges, strict=True)
        ],
        "segment_encryption": segment_encryption or [None] * len(segment_urls),
    }
    if selected_height > 0:
        expected_manifest["selected_height"] = selected_height

    current_manifest: object = None
    if manifest_path.is_file():
        try:
            current_manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            current_manifest = None
    if current_manifest != expected_manifest and checkpoint.exists():
        _reset_checkpoint(checkpoint, output_mp4)

    segment_dir = checkpoint / "segments"
    segment_dir.mkdir(parents=True, exist_ok=True)
    _write_json_atomic(manifest_path, expected_manifest)

    for temporary in segment_dir.glob("*.tmp"):
        temporary.unlink(missing_ok=True)

    segment_paths = [segment_dir / f"{index:06d}.bin" for index in range(len(segment_urls))]
    resumed = 0
    for segment in segment_paths:
        try:
            if segment.is_file() and segment.stat().st_size > 0:
                resumed += 1
            elif segment.exists():
                segment.unlink(missing_ok=True)
        except OSError:
            segment.unlink(missing_ok=True)
    return checkpoint, segment_paths, resumed


class HlsDownloader:
    def __init__(
        self,
        muxer: FfmpegMuxer,
        *,
        concurrency: int = 10,
        session_factory: Callable[..., Any] | None = None,
    ) -> None:
        self._muxer = muxer
        self._concurrency = concurrency
        self._session_factory = session_factory or aiohttp.ClientSession

    async def probe_quality(self, media: Path, fallback: str = "") -> str:
        probe = getattr(self._muxer, "probe_height", None)
        if probe is not None:
            try:
                height = await probe(media)
            except (OSError, RuntimeError):
                height = None
            if isinstance(height, int) and height > 0:
                return f"{height}p"
        return fallback

    async def find_existing_output(self, stem: Path, height: int) -> HlsDownloadResult | None:
        """Reuse only a completed version matching a known target resolution."""

        if height <= 0:
            return None
        for path in existing_output_paths(stem):
            suffix = (
                path.stem[len(stem.name) + 1 :] if path.stem.startswith(f"{stem.name}_") else ""
            )
            fallback = f"{suffix}p" if suffix.isdigit() else ""
            quality = await self.probe_quality(path, fallback)
            if quality == f"{height}p":
                return HlsDownloadResult(
                    HlsDownloadStatus.ALREADY_PRESENT, output_path=path, quality=quality
                )
        return None

    async def merge_audio_video(
        self,
        video: Path,
        audio: Path,
        destination: Path,
        *,
        is_cancelled: Callable[[], bool] | None = None,
        progress: MediaProgress | None = None,
    ) -> tuple[bool, str]:
        return await self._muxer.merge_audio_video(
            video,
            audio,
            destination,
            is_cancelled=is_cancelled,
            progress=progress,
        )

    async def download(
        self,
        playlist_url: str,
        output_without_suffix: Path,
        lesson_title: str,
        emit: EventHandler,
        *,
        lesson_url: str = "",
        referer_url: str = "",
        user_agent: str = "",
        course_path: tuple[str, ...] = (),
        requested_quality: str = "auto",
        selected_height: int = 0,
        video_index: int = 1,
        video_total: int = 1,
        session_key: HlsKeyDeclaration | None = None,
        audio_only: bool = False,
        is_cancelled: Callable[[], bool] | None = None,
    ) -> HlsDownloadResult:
        output_mp4 = output_without_suffix.parent / f"{output_without_suffix.name}.mp4"
        output_mp4.parent.mkdir(parents=True, exist_ok=True)
        resolved_height = selected_height or extract_quality(playlist_url)
        existing_output = await self.find_existing_output(output_without_suffix, resolved_height)
        if existing_output is not None:
            checkpoint = _checkpoint_path(output_mp4)
            if checkpoint.exists():
                _reset_checkpoint(checkpoint, output_mp4)
            return existing_output

        if is_cancelled and is_cancelled():
            return HlsDownloadResult(HlsDownloadStatus.CANCELLED)

        def event(
            event_type: DownloadEventType,
            message: str,
            *,
            stage: str,
            current: int | None = None,
            total: int | None = None,
            level: str = "info",
            speed_bps: float | None = None,
            processed_bytes: int | None = None,
            error_code: str = "",
            source_host: str = "",
            tls_verify_code: int | None = None,
        ) -> DownloadEvent:
            return DownloadEvent(
                event_type,
                message=message,
                stage=stage,
                lesson=lesson_title,
                lesson_url=lesson_url,
                course_path=course_path,
                video_index=video_index,
                video_total=video_total,
                current=current,
                total=total,
                speed_bps=speed_bps,
                processed_bytes=processed_bytes,
                level=level,
                error_code=error_code,
                source_host=source_host,
                tls_verify_code=tls_verify_code,
            )

        segment_stage = "audio_segments" if audio_only else "segments"
        parts = urlsplit(playlist_url)
        request_referer = referer_url or lesson_url or f"{parts.scheme}://{parts.netloc}/"
        headers = {
            "User-Agent": user_agent
            or (
                "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
                "(KHTML, like Gecko) Chrome/153.0.0.0 Safari/537.36"
            ),
            "Referer": request_referer,
        }
        referer_parts = urlsplit(request_referer)
        if referer_parts.scheme and referer_parts.netloc:
            headers["Origin"] = f"{referer_parts.scheme}://{referer_parts.netloc}"
        timeout = aiohttp.ClientTimeout(
            total=600,
            connect=15,
            sock_connect=15,
            sock_read=15,
        )

        async with self._session_factory(headers=headers, timeout=timeout) as session:
            recovered_hosts: set[str] = set()

            @asynccontextmanager
            async def open_media(url: str, **options: Any):
                request = urlsplit(url)
                host = (request.hostname or "").rstrip(".")
                if request.scheme == "https" and host in recovered_hosts:
                    options["ssl"] = _public_ca_context()
                async with AsyncExitStack() as stack:
                    try:
                        response = await stack.enter_async_context(session.get(url, **options))
                    except aiohttp.ClientConnectorCertificateError as error:
                        if (
                            "ssl" in options
                            or request.scheme != "https"
                            or not host.endswith(_GETCOURSE_CDN_SUFFIX)
                            or error.host.rstrip(".").lower() != host
                            or getattr(error.certificate_error, "verify_code", None)
                            != _TLS_CERTIFICATE_EXPIRED
                            or (is_cancelled and is_cancelled())
                        ):
                            raise
                        response = await stack.enter_async_context(
                            session.get(url, ssl=_public_ca_context(), **options)
                        )
                        if host not in recovered_hosts:
                            recovered_hosts.add(host)
                            emit(
                                event(
                                    DownloadEventType.LOG,
                                    "HTTPS-подключение к видеосерверу прошло с набором certifi",
                                    stage="network",
                                    error_code="TLS_CERTIFI_RECOVERED",
                                )
                            )
                    yield response

            try:
                async with open_media(playlist_url) as response:
                    response.raise_for_status()
                    playlist = await response.text()
            except Exception as error:
                failure = _download_error_details(error, playlist=True)
                emit(
                    event(
                        DownloadEventType.ERROR,
                        failure.summary,
                        stage="playlist",
                        level="error",
                        error_code=failure.code,
                        source_host=failure.source_host or parts.netloc,
                        tls_verify_code=failure.tls_verify_code,
                    )
                )
                return HlsDownloadResult(HlsDownloadStatus.FAILED)

            encryption_method = has_unsupported_hls_encryption(playlist)
            if encryption_method:
                emit(
                    event(
                        DownloadEventType.ERROR,
                        f"Плейлист использует защищённое шифрование {encryption_method}",
                        stage="playlist",
                        level="error",
                        error_code="ENCRYPTED_PLAYLIST_UNSUPPORTED",
                        source_host=parts.netloc,
                    )
                )
                return HlsDownloadResult(HlsDownloadStatus.FAILED)

            try:
                resources = parse_media_resources(playlist, playlist_url)
            except HlsKeyError as error:
                emit(
                    event(
                        DownloadEventType.ERROR,
                        f"Некорректная структура HLS: {error}",
                        stage="playlist",
                        level="error",
                        error_code="HLS_STRUCTURE_INVALID",
                        source_host=parts.netloc,
                    )
                )
                return HlsDownloadResult(HlsDownloadStatus.FAILED)

            try:
                key_lines = [
                    raw_line.strip()
                    for raw_line in playlist.splitlines()
                    if raw_line.strip().startswith("#EXT-X-KEY:")
                ]
                parsed_media_keys = [parse_key_tag(line, playlist_url) for line in key_lines]
                media_keys = [key for key in parsed_media_keys if key is not None]
                unique_keys = {key.uri: key for key in media_keys}
                if len(unique_keys) > 1:
                    raise HlsKeyError("multiple SAMPLE-AES keys are unsupported")
                key_declaration = (
                    next(iter(unique_keys.values()), None) if key_lines else session_key
                )
            except HlsKeyError as error:
                emit(
                    event(
                        DownloadEventType.ERROR,
                        f"Некорректный ключ SAMPLE-AES: {error}",
                        stage="playlist",
                        level="error",
                        error_code="HLS_KEY_INVALID",
                        source_host=parts.netloc,
                    )
                )
                return HlsDownloadResult(HlsDownloadStatus.FAILED)

            segment_urls = [resource.url for resource in resources]
            total = len(resources)
            if not total:
                emit(
                    event(
                        DownloadEventType.ERROR,
                        "В плейлисте нет сегментов",
                        stage="segments",
                        level="error",
                        error_code="EMPTY_PLAYLIST",
                        source_host=parts.netloc,
                    )
                )
                return HlsDownloadResult(HlsDownloadStatus.FAILED)

            if key_declaration is not None:
                support_check = getattr(self._muxer, "sample_aes_support", None)
                if support_check is not None:
                    supported, support_message = await support_check()
                    if not supported:
                        emit(
                            event(
                                DownloadEventType.ERROR,
                                support_message,
                                stage="ffmpeg",
                                level="error",
                                error_code="FFMPEG_VERSION_UNSUPPORTED",
                            )
                        )
                        return HlsDownloadResult(HlsDownloadStatus.FAILED)

            checkpoint, segment_paths, resumed = _prepare_checkpoint(
                output_mp4,
                lesson_url=lesson_url,
                requested_quality=requested_quality,
                selected_height=resolved_height,
                playlist_url=playlist_url,
                segment_urls=segment_urls,
                segment_encryption=[
                    {"method": "SAMPLE-AES"} if key_declaration is not None else None
                    for _ in resources
                ],
                resource_ranges=[resource.byte_range for resource in resources],
                resource_roles=[resource.role for resource in resources],
            )
            decryption_key_hex: str | None = None
            if key_declaration is not None:
                key_host = urlsplit(key_declaration.uri).netloc
                try:
                    async with open_media(key_declaration.uri) as response:
                        response.raise_for_status()
                        key_data = await response.read()
                    if len(key_data) != 16:
                        raise HlsKeyError("сервер ключа вернул не 16 байт")
                    decryption_key_hex = key_data.hex()
                except HlsKeyError as error:
                    emit(
                        event(
                            DownloadEventType.ERROR,
                            f"Некорректный ключ SAMPLE-AES: {error}",
                            stage="playlist",
                            level="error",
                            error_code="HLS_KEY_INVALID",
                            source_host=key_host,
                        )
                    )
                    return HlsDownloadResult(HlsDownloadStatus.FAILED)
                except (TimeoutError, aiohttp.ClientError, OSError) as error:
                    failure = _download_error_details(error)
                    summary = failure.summary
                    if failure.code == "HTTP_403":
                        summary = (
                            "Ссылка для получения ключа истекла. Перезапустите загрузку урока."
                        )
                    emit(
                        event(
                            DownloadEventType.ERROR,
                            summary,
                            stage="playlist",
                            level="error",
                            error_code=f"HLS_KEY_{failure.code}",
                            source_host=failure.source_host or key_host,
                            tls_verify_code=failure.tls_verify_code,
                        )
                    )
                    return HlsDownloadResult(HlsDownloadStatus.FAILED)
            completed = resumed
            emit(
                event(
                    DownloadEventType.VIDEO_FOUND,
                    f"Видео найдено: {completed}/{total}",
                    stage=segment_stage,
                    current=completed,
                    total=total,
                    level="success",
                )
            )

            pool = SegmentPool(self._concurrency)
            last_progress_report = float("-inf")
            started_at = _monotonic()
            last_speed_report = started_at
            transferred_bytes = 0
            segment_failures: dict[int, tuple[_DownloadFailure, str]] = {}

            last_chunk_report = time.monotonic()

            def report_progress(now: float) -> None:
                nonlocal last_progress_report, last_speed_report, last_chunk_report
                last_progress_report = now
                last_chunk_report = time.monotonic()
                speed_bps = None
                if now - last_speed_report >= _SPEED_UPDATE_SECONDS or completed == total:
                    last_speed_report = now
                    speed_bps = transferred_bytes / max(now - started_at, 0.001)
                emit(
                    event(
                        DownloadEventType.PROGRESS,
                        f"Сегменты: {completed}/{total}",
                        stage=segment_stage,
                        current=completed,
                        total=total,
                        speed_bps=speed_bps,
                        processed_bytes=transferred_bytes,
                    )
                )

            def received(size: int) -> None:
                nonlocal transferred_bytes
                transferred_bytes += size
                if time.monotonic() - last_chunk_report >= 2:
                    report_progress(_monotonic())

            async def download_segment(index: int) -> None:
                nonlocal completed
                resource = resources[index]
                path = segment_paths[index]
                if path.is_file() and path.stat().st_size > 0:
                    return
                temporary = path.with_suffix(".tmp")
                request_headers = None
                byte_range = resource.byte_range
                if byte_range is not None:
                    start = byte_range.offset
                    end = start + byte_range.length - 1
                    request_headers = {
                        "Range": f"bytes={start}-{end}",
                        "Accept-Encoding": "identity",
                    }
                for attempt in range(3):
                    if is_cancelled and is_cancelled():
                        return
                    published = False
                    try:
                        async with pool.request():
                            if is_cancelled and is_cancelled():
                                return
                            async with open_media(
                                resource.url, headers=request_headers
                            ) as response:
                                response.raise_for_status()
                                written = await save_segment(
                                    response,
                                    temporary,
                                    offset=byte_range.offset if byte_range else 0,
                                    length=byte_range.length if byte_range else None,
                                    is_cancelled=is_cancelled,
                                    on_chunk=received,
                                )
                        if not written or (is_cancelled and is_cancelled()):
                            return
                        os.replace(temporary, path)
                        published = True
                    except (TimeoutError, aiohttp.ClientError, OSError) as error:
                        if attempt == 2:
                            segment_failures[index] = (
                                _download_error_details(error),
                                urlsplit(resource.url).netloc,
                            )
                            return
                    else:
                        segment_failures.pop(index, None)
                        completed += 1
                        now = _monotonic()
                        if (
                            now - last_progress_report >= _PROGRESS_UPDATE_SECONDS
                            or completed == total
                        ):
                            report_progress(now)
                        return
                    finally:
                        if not published:
                            temporary.unlink(missing_ok=True)
                    await asyncio.sleep(2**attempt)

            await pool.run(range(total), download_segment, is_cancelled)
            retry_indices = [
                index
                for index, (failure, _) in segment_failures.items()
                if failure.code in _TRANSIENT_SEGMENT_ERRORS
            ]
            if retry_indices and completed and not (is_cancelled and is_cancelled()):
                emit(
                    event(
                        DownloadEventType.LOG,
                        f"Повторяю загрузку {len(retry_indices)} сегментов "
                        "после временного сбоя сервера",
                        stage=segment_stage,
                        current=completed,
                        total=total,
                        level="warning",
                    )
                )
                for _ in range(20):
                    if is_cancelled and is_cancelled():
                        break
                    await asyncio.sleep(0.1)
                if not (is_cancelled and is_cancelled()):
                    await pool.run(retry_indices, download_segment, is_cancelled)
            if is_cancelled and is_cancelled():
                return HlsDownloadResult(
                    HlsDownloadStatus.CANCELLED,
                    resumed_segments=resumed,
                    total_segments=total,
                )
            if segment_failures:
                failed_count = len(segment_failures)
                failed_index = min(segment_failures)
                failure, source_host = segment_failures[failed_index]
                emit(
                    event(
                        DownloadEventType.ERROR,
                        f"{failure.summary}: сегмент {failed_index + 1}/{total}; "
                        f"ошибок: {failed_count}",
                        stage=segment_stage,
                        current=completed,
                        total=total,
                        level="error",
                        error_code=failure.code,
                        source_host=failure.source_host or source_host,
                        tls_verify_code=failure.tls_verify_code,
                    )
                )
                return HlsDownloadResult(
                    HlsDownloadStatus.FAILED,
                    resumed_segments=resumed,
                    total_segments=total,
                )

            def prepare() -> MediaProgress:
                return MediaProgress(
                    event(
                        DownloadEventType.PROGRESS,
                        "Подготовка сегментов",
                        stage="prepare",
                        current=0,
                        total=total,
                    ),
                    emit,
                )

            def assemble() -> MediaProgress:
                return MediaProgress(
                    event(
                        DownloadEventType.PROGRESS,
                        "Сборка звука" if audio_only else "Сборка видео",
                        stage="audio_ffmpeg" if audio_only else "ffmpeg",
                    ),
                    emit,
                )

            cancelled = HlsDownloadResult(
                HlsDownloadStatus.CANCELLED, resumed_segments=resumed, total_segments=total
            )
            temporary_output = checkpoint / "output.part.mp4"
            fragmented_mp4 = any(resource.role == "init" for resource in resources)
            if decryption_key_hex is not None:
                progress = assemble()
                success, error_message = await self._muxer.decrypt_fragments(
                    segment_paths,
                    temporary_output,
                    decryption_key_hex=decryption_key_hex,
                    is_cancelled=is_cancelled,
                    progress=progress,
                )
                if (
                    not success
                    and not progress.stalled
                    and _allows_local_decryption_fallback(error_message)
                ):
                    encrypted_mp4 = checkpoint / "video.enc.mp4"
                    if not _write_binary_stream(
                        encrypted_mp4, segment_paths, prepare(), is_cancelled, normalize=True
                    ):
                        return cancelled
                    progress = assemble()
                    success, error_message = await self._muxer.decrypt_file(
                        encrypted_mp4,
                        temporary_output,
                        decryption_key_hex=decryption_key_hex,
                        is_cancelled=is_cancelled,
                        progress=progress,
                    )
                    if success:
                        encrypted_mp4.unlink(missing_ok=True)
            else:
                progress = prepare()
                success = False
                error_message = ""
                if _can_stream(playlist, resources, segment_paths[0]):
                    if is_cancelled and is_cancelled():
                        return cancelled
                    progress = assemble()
                    success, error_message = await self._muxer.mux_fragments(
                        segment_paths,
                        temporary_output,
                        is_cancelled=is_cancelled,
                        progress=progress,
                    )
                    if success:
                        success = (
                            temporary_output.is_file()
                            and temporary_output.stat().st_size > 0
                            and _matches_timeline(resources, progress)
                        )
                    if not success and not progress.stalled:
                        if is_cancelled and is_cancelled():
                            return cancelled
                        progress = prepare()
                if not success and not progress.stalled and not fragmented_mp4:
                    concat_list = checkpoint / "segments.ffconcat"
                    if not _write_concat_list(
                        concat_list, segment_paths, progress, is_cancelled, resources=resources
                    ):
                        return cancelled
                    progress = assemble()
                    success, error_message = await self._muxer.mux_concat(
                        concat_list,
                        temporary_output,
                        is_cancelled=is_cancelled,
                        progress=progress,
                    )
                if not success and not progress.stalled:
                    if is_cancelled and is_cancelled():
                        return cancelled
                    if not fragmented_mp4:
                        progress = prepare()
                    source = checkpoint / ("video.fmp4" if fragmented_mp4 else "video.ts")
                    if not _write_binary_stream(source, segment_paths, progress, is_cancelled):
                        return cancelled
                    progress = assemble()
                    success, error_message = await self._muxer.mux(
                        source,
                        temporary_output,
                        is_cancelled=is_cancelled,
                        progress=progress,
                    )
            if is_cancelled and is_cancelled():
                return cancelled
            if success and (not temporary_output.is_file() or temporary_output.stat().st_size == 0):
                success, error_message = False, "FFmpeg не создал непустой файл"
            if not success:
                emit(progress.failure(f"Ошибка FFmpeg: {error_message}"))
                return HlsDownloadResult(
                    HlsDownloadStatus.FAILED,
                    resumed_segments=resumed,
                    total_segments=total,
                )
            emit(event(DownloadEventType.PROGRESS, "Сохранение файла", stage="finalizing"))
            fallback = (
                f"{resolved_height}p"
                if resolved_height
                else (f"{requested_quality}p" if requested_quality.isdigit() else "")
            )
            quality = await self.probe_quality(temporary_output, fallback)
            if is_cancelled and is_cancelled():
                return cancelled
            final_output = quality_suffixed_path(output_without_suffix, quality)
            os.replace(temporary_output, final_output)
            _reset_checkpoint(checkpoint, output_mp4)
            return HlsDownloadResult(
                HlsDownloadStatus.DOWNLOADED,
                resumed_segments=resumed,
                total_segments=total,
                output_path=final_output,
                quality=quality,
            )
