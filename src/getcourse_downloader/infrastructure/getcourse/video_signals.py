import re
from html import unescape
from typing import Any
from urllib.parse import parse_qs, urljoin, urlsplit

MASTER_PLAYLIST_PATH = "/api/playlist/master/"
MEDIA_PLAYLIST_PATH = "/api/playlist/media/"
VK_PLAYER_HOSTS = ("vkvideo.ru", "vk.com", "vk.ru")
VK_API_HOSTS = {f"api.{host}" for host in VK_PLAYER_HOSTS}
VIDEO_PLAYER_SELECTOR = ", ".join(
    (
        "iframe.vhi-iframe",
        "iframe.js--vhi-iframe",
        "iframe[src*='rutube.ru/play/embed/']",
        "iframe[src*='kinescope.io/embed/']",
        "iframe[src*='player.vimeo.com/video/']",
        *(f"iframe[src*='//{host}/video_ext.php']" for host in VK_PLAYER_HOSTS),
        *(f"iframe[src*='//www.{host}/video_ext.php']" for host in VK_PLAYER_HOSTS),
        "iframe[src*='/sign-player/']",
    )
)


def is_vk_embed_response(url: str) -> bool:
    parts = urlsplit(url)
    return (
        parts.scheme == "https"
        and parts.hostname in VK_API_HOSTS
        and parts.path == "/method/video.getEmbed"
    )


def vk_playlist_urls(payload: Any, frame_url: str) -> list[str]:
    """Use only the current VK embed's full recording, never trailers or ads."""
    frame = urlsplit(frame_url)
    if (
        frame.scheme != "https"
        or (frame.hostname or "").removeprefix("www.") not in VK_PLAYER_HOSTS
        or frame.path != "/video_ext.php"
    ):
        return []
    response = payload.get("response") if isinstance(payload, dict) else None
    video = response.get("video") if isinstance(response, dict) else None
    if not isinstance(video, dict) or not isinstance(video.get("files"), dict):
        return []
    query = parse_qs(frame.query)
    if query.get("id") != [str(video.get("id"))] or query.get("oid") != [
        str(video.get("owner_id"))
    ]:
        return []
    urls: list[str] = []
    for key in ("hls", "hls_fmp4"):
        url = video["files"].get(key)
        if not isinstance(url, str) or url in urls:
            continue
        try:
            parts = urlsplit(url)
        except ValueError:
            continue
        if (
            parts.scheme == "https"
            and parts.hostname
            and parts.username is None
            and parts.hostname.endswith((".okcdn.ru", ".vkuser.net", ".vkvideo.ru", ".vk.com"))
        ):
            urls.append(url)
    return urls


def frame_lineage_ids(frame: Any) -> tuple[int, ...]:
    """Keep ephemeral frame identities for associating nested player responses.

    These identities live only during discovery; no signed frame URLs are retained.
    """
    frame_ids = []
    while frame is not None:
        frame_ids.append(id(frame))
        frame = getattr(frame, "parent_frame", None)
    return tuple(frame_ids)


_URL_REFERENCE_RE = re.compile(r"(?:(?:https?:)?//|/)[^\"'<>\s]+", flags=re.IGNORECASE)
_HLS_REFERENCE_RE = re.compile(
    r"(?:(?:https?:)?//|/)[^\"'<>\s]+?\.m3u8(?:\?[^\"'<>\s]*)?",
    flags=re.IGNORECASE,
)


def is_hls_playlist_url(url: str) -> bool:
    normalized = url.casefold()
    return (
        MASTER_PLAYLIST_PATH in normalized
        or MEDIA_PLAYLIST_PATH in normalized
        or urlsplit(normalized).path.endswith(".m3u8")
    )


def is_master_playlist_url(url: str) -> bool:
    return is_hls_playlist_url(url)


def stream_manifest_kind(url: str, content_type: str = "") -> str | None:
    """Classify a manifest response without retaining its sensitive URL query."""

    normalized_content_type = content_type.casefold()
    if is_hls_playlist_url(url) or "mpegurl" in normalized_content_type:
        return "hls"
    path = urlsplit(url.casefold()).path
    if path.endswith(".mpd") or "dash+xml" in normalized_content_type:
        return "dash"
    if any(marker in path for marker in ("/playlist", "/manifest", "/video", "/media", "/stream")):
        return "media_api"
    return None


def extract_hls_urls(content: str, base_url: str) -> list[str]:
    normalized = unescape(content).replace("\\u0026", "&").replace("\\/", "/")
    urls: list[str] = []
    seen: set[str] = set()
    # Match each URL-like token once. Searching for a required .m3u8 suffix over
    # the whole document retries at every slash in large inline image values.
    for reference in _URL_REFERENCE_RE.finditer(normalized):
        match = _HLS_REFERENCE_RE.match(reference.group(0))
        if match is None:
            continue
        url = urljoin(base_url, match.group(0))
        parts = urlsplit(url)
        if parts.scheme not in {"http", "https"} or not parts.netloc or url in seen:
            continue
        seen.add(url)
        urls.append(url)
    return urls
