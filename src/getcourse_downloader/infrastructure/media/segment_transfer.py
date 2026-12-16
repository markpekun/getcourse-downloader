"""Bounded HLS request scheduling and incremental response storage."""

from __future__ import annotations

import asyncio
import re
from collections.abc import AsyncIterator, Awaitable, Callable, Sequence
from contextlib import asynccontextmanager
from pathlib import Path

import aiohttp

TRANSIENT_STATUSES = frozenset({408, 429, 500, 502, 503, 504})


class SegmentPool:
    """Keep a fixed number of consumers and adapt admission after transient errors."""

    def __init__(self, maximum: int) -> None:
        if maximum < 1:
            raise ValueError("Segment concurrency must be positive")
        self.maximum = maximum
        self.limit = maximum
        self._active = 0
        self._successes = 0
        self._ready = asyncio.Condition()

    @asynccontextmanager
    async def request(self) -> AsyncIterator[None]:
        async with self._ready:
            await self._ready.wait_for(lambda: self._active < self.limit)
            self._active += 1
            admitted_limit = self.limit
        try:
            yield
        except (TimeoutError, aiohttp.ClientError) as error:
            transient = (
                not isinstance(error, aiohttp.ClientResponseError)
                or error.status in TRANSIENT_STATUSES
            )
            # A burst of failures from the same window should only halve it once.
            if transient and admitted_limit == self.limit:
                self.limit = max(1, self.limit // 2)
                self._successes = 0
            raise
        else:
            if admitted_limit == self.limit and self.limit < self.maximum:
                self._successes += 1
                if self._successes >= self.limit:
                    self.limit += 1
                    self._successes = 0
        finally:
            async with self._ready:
                self._active -= 1
                self._ready.notify_all()

    async def run(
        self,
        indices: Sequence[int],
        download: Callable[[int], Awaitable[None]],
        is_cancelled: Callable[[], bool] | None,
    ) -> None:
        count = min(self.maximum, len(indices))
        queue: asyncio.Queue[int | None] = asyncio.Queue(maxsize=count)

        async def consume() -> None:
            while (index := await queue.get()) is not None:
                if not (is_cancelled and is_cancelled()):
                    await download(index)

        async with asyncio.TaskGroup() as group:
            for _ in range(count):
                group.create_task(consume())
            for index in indices:
                if is_cancelled and is_cancelled():
                    break
                await queue.put(index)
            for _ in range(count):
                await queue.put(None)


async def save_segment(
    response: aiohttp.ClientResponse,
    temporary: Path,
    *,
    offset: int,
    length: int | None,
    is_cancelled: Callable[[], bool] | None,
    on_chunk: Callable[[int], None],
) -> int:
    """Accept an exact partial response or slice a full response from a server ignoring Range."""
    skip = 0
    partial = response.status == 206
    if length is not None:
        if partial:
            content_range = response.headers.get("Content-Range", "")
            match = re.fullmatch(r"bytes (\d+)-(\d+)/(?:\d+|\*)", content_range, re.IGNORECASE)
            if not match or (int(match[1]), int(match[2])) != (offset, offset + length - 1):
                raise OSError("invalid HLS content range")
        else:
            skip = offset
    written = 0
    with temporary.open("wb") as stream:
        async for chunk in response.content.iter_chunked(128 * 1024):
            if is_cancelled and is_cancelled():
                return 0
            if skip:
                ignored = min(skip, len(chunk))
                skip -= ignored
                chunk = chunk[ignored:]
            if not chunk:
                continue
            if length is not None and written + len(chunk) > length:
                if partial:
                    raise OSError("invalid HLS byte range length")
                chunk = chunk[: length - written]
            written += stream.write(chunk)
            on_chunk(len(chunk))
            if length is not None and not partial and written == length:
                break
    if not written:
        raise OSError("empty HLS segment")
    if length is not None and written != length:
        raise OSError("invalid HLS byte range length")
    return written
