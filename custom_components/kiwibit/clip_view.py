"""Serve cloud recordings as MP4.

The cloud gives HLS whose first segments carry an AAC track the browser player
cannot parse (ffprobe: sample_rate=0), so hls.js fails with "Error with media stream
contents". ffmpeg remuxes the whole clip (no re-encoding) into a regular MP4.
"""

from __future__ import annotations

import asyncio
import logging
from pathlib import Path
import re
import tempfile

import aiohttp
from aiohttp import web

from homeassistant.components.http import HomeAssistantView
from homeassistant.core import HomeAssistant

from .api import KiwibitError
from .bird_image import async_bird_image
from .const import DOMAIN
from .transcode import FfmpegError, FfmpegMissing, FfmpegTimeout, async_ffmpeg_to_file, redact

_LOGGER = logging.getLogger(__name__)

URL = "/api/kiwibit/clip/{entry_id}/{trace_id}.mp4"
CACHE_DIR = Path(tempfile.gettempdir()) / "kiwibit_clips"
CACHE_MAX = 30
_SAFE = re.compile(r"^[A-Za-z0-9_-]{1,80}$")


def clip_url(entry_id: str, trace_id: str) -> str:
    return f"/api/kiwibit/clip/{entry_id}/{trace_id}.mp4"


def bird_url(entry_id: str, trace_id: str) -> str:
    return f"/api/kiwibit/bird/{entry_id}/{trace_id}.jpg"


def archive_url(entry_id: str, name: str) -> str:
    return f"/api/kiwibit/archive/{entry_id}/{name}"


_SAFE_FILE = re.compile(r"^[A-Za-z0-9_.-]{1,120}\.(mp4|jpg)$")


class KiwibitBirdView(HomeAssistantView):
    """Cropped bird picture of a recording that is not in the archive yet."""

    url = "/api/kiwibit/bird/{entry_id}/{trace_id}.jpg"
    name = "api:kiwibit:bird"
    requires_auth = True

    def __init__(self, hass: HomeAssistant) -> None:
        self.hass = hass
        self._cache: dict[str, bytes] = {}

    async def get(self, request: web.Request, entry_id: str, trace_id: str) -> web.Response:
        if not _SAFE.match(entry_id) or not _SAFE.match(trace_id):
            raise web.HTTPBadRequest
        entry = self.hass.config_entries.async_get_entry(entry_id)
        coord = getattr(entry, "runtime_data", None)
        if entry is None or entry.domain != DOMAIN or coord is None:
            raise web.HTTPNotFound
        if trace_id not in self._cache:
            try:
                data = await async_bird_image(self.hass, coord.api.session, await coord.api.event(trace_id))
            except (KiwibitError, aiohttp.ClientError, TimeoutError, OSError) as err:
                _LOGGER.debug("No bird picture for %s: %s", trace_id, redact(str(err)))
                data = None
            if not data:
                raise web.HTTPNotFound
            while len(self._cache) >= 20:
                self._cache.pop(next(iter(self._cache)))
            self._cache[trace_id] = data
        return web.Response(body=self._cache[trace_id], content_type="image/jpeg",
                            headers={"Cache-Control": "private, max-age=86400"})


class KiwibitArchiveView(HomeAssistantView):
    """Files of the local archive (signed URLs from the media source)."""

    url = "/api/kiwibit/archive/{entry_id}/{name}"
    name = "api:kiwibit:archive"
    requires_auth = True

    def __init__(self, hass: HomeAssistant) -> None:
        self.hass = hass

    async def get(self, request: web.Request, entry_id: str, name: str) -> web.StreamResponse:
        if not _SAFE.match(entry_id) or not _SAFE_FILE.match(name) or ".." in name:
            raise web.HTTPBadRequest
        entry = self.hass.config_entries.async_get_entry(entry_id)
        archive = getattr(getattr(entry, "runtime_data", None), "archive", None)
        if entry is None or entry.domain != DOMAIN or archive is None:
            raise web.HTTPNotFound
        path = archive.path(name)
        if not await self.hass.async_add_executor_job(path.is_file):
            raise web.HTTPNotFound
        ctype = "video/mp4" if name.endswith(".mp4") else "image/jpeg"
        return web.FileResponse(path, headers={"Content-Type": ctype, "Cache-Control": "private, max-age=86400"})


def _prune() -> None:
    files = sorted((p for p in CACHE_DIR.glob("*.mp4") if not p.name.endswith(".part.mp4")),
                   key=lambda p: p.stat().st_mtime, reverse=True)
    for old in files[CACHE_MAX:]:
        old.unlink(missing_ok=True)


class KiwibitClipView(HomeAssistantView):
    """Authenticated (signed URL from media_source) MP4 of one recording."""

    url = URL
    name = "api:kiwibit:clip"
    requires_auth = True

    def __init__(self, hass: HomeAssistant) -> None:
        self.hass = hass
        self._locks: dict[str, asyncio.Lock] = {}

    async def get(self, request: web.Request, entry_id: str, trace_id: str) -> web.StreamResponse:
        if not _SAFE.match(entry_id) or not _SAFE.match(trace_id):
            raise web.HTTPBadRequest
        entry = self.hass.config_entries.async_get_entry(entry_id)
        if entry is None or entry.domain != DOMAIN or not hasattr(entry, "runtime_data"):
            raise web.HTTPNotFound
        target = CACHE_DIR / f"{trace_id}.mp4"
        lock = self._locks.setdefault(trace_id, asyncio.Lock())
        async with lock:
            if not await self.hass.async_add_executor_job(target.is_file):
                await self._remux(entry.runtime_data.api, trace_id, target)
        return web.FileResponse(target, headers={"Content-Type": "video/mp4", "Cache-Control": "private, max-age=3600"})

    async def _remux(self, api, trace_id: str, target: Path) -> None:
        try:
            ev = await api.event(trace_id)
        except (KiwibitError, aiohttp.ClientError, TimeoutError) as err:
            raise web.HTTPBadGateway(text=redact(str(err))) from err
        url = ev.get("videoUrl")
        if not url:
            raise web.HTTPNotFound(text="no video")
        await self.hass.async_add_executor_job(lambda: CACHE_DIR.mkdir(parents=True, exist_ok=True))
        try:
            await async_ffmpeg_to_file(
                self.hass, ["-i", url, "-c", "copy", "-movflags", "+faststart", "-f", "mp4"], target, 120,
            )
        except FfmpegMissing as err:
            raise web.HTTPNotImplemented(text=str(err)) from err
        except FfmpegTimeout as err:
            raise web.HTTPGatewayTimeout from err
        except FfmpegError as err:
            _LOGGER.warning("Remux of %s failed: %s", trace_id, err)
            raise web.HTTPBadGateway(text="remux failed") from err
        await self.hass.async_add_executor_job(_prune)
