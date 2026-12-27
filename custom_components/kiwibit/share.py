"""A copy of a local recording that every phone can play and send: 720p, H.264, small.

The camera records 4K H.265, which many messengers and older phones refuse. The copy is made on this
machine from the local archive; the Kiwibit cloud is not involved and nothing is published.
"""

from __future__ import annotations

import asyncio
import logging
from pathlib import Path
import re

from aiohttp import web

from homeassistant.components.http import HomeAssistantView
from homeassistant.core import HomeAssistant
from homeassistant.util import dt as dt_util

from . import cache
from .access import check_request
from .archive import ArchivedClip, KiwibitArchive
from .const import DOMAIN
from .events import type_label
from .transcode import FfmpegError, FfmpegMissing, FfmpegTimeout, async_ffmpeg_to_file

_LOGGER = logging.getLogger(__name__)

TIMEOUT = 600  # a small computer needs a while for 4K
_SAFE = re.compile(r"^[A-Za-z0-9_-]{1,80}$")
_UMLAUTS = str.maketrans({"ä": "ae", "ö": "oe", "ü": "ue", "Ä": "Ae", "Ö": "Oe", "Ü": "Ue", "ß": "ss"})
_locks: dict[str, asyncio.Lock] = {}
# Encoding takes all the processor it gets: one copy after the other.
_encoder = asyncio.Lock()


class ShareError(Exception):
    """The copy could not be made."""


def share_name(clip: ArchivedClip, language: str | None) -> str:
    """File name the receiver sees, e.g. Kohlmeise_2026-12-27_13-09.mp4 (plain ASCII for every phone)."""
    label = (clip.species or type_label(clip.kind, language)).translate(_UMLAUTS)
    label = re.sub(r"[^A-Za-z0-9]+", "-", label).strip("-") or "Video"
    return f"{label}_{dt_util.as_local(dt_util.utc_from_timestamp(clip.ts)):%Y-%m-%d_%H-%M}.mp4"


def share_url(entry_id: str, trace_id: str, name: str) -> str:
    return f"/api/kiwibit/share/{entry_id}/{trace_id}/{name}"


async def async_prepare(hass: HomeAssistant, archive: KiwibitArchive, clip: ArchivedClip) -> Path:
    """Make the copy, or reuse the one made before."""
    if not _SAFE.match(clip.trace_id) or not clip.video:
        raise ShareError("recording not available")
    source, target = archive.path(clip.video), cache.cache_file(hass, cache.SHARE, clip.trace_id)
    async with _locks.setdefault(clip.trace_id, asyncio.Lock()):
        if await hass.async_add_executor_job(target.is_file):
            return target
        if not await hass.async_add_executor_job(source.is_file):
            raise ShareError("recording not available")
        await hass.async_add_executor_job(cache.make_dir, target)
        try:
            async with _encoder:
                await async_ffmpeg_to_file(hass, [
                    "-i", str(source), "-map", "0:v:0", "-map", "0:a:0?",
                    "-vf", "scale=-2:'min(720,ih)'", "-c:v", "libx264", "-preset", "veryfast", "-crf", "25",
                    "-maxrate", "1500k", "-bufsize", "3000k", "-pix_fmt", "yuv420p", "-c:a", "aac", "-b:a", "64k",
                    "-movflags", "+faststart", "-f", "mp4",
                ], target, TIMEOUT)
        except FfmpegMissing as err:
            raise ShareError(str(err)) from err
        except FfmpegTimeout as err:
            raise ShareError("converting the video took too long") from err
        except FfmpegError as err:
            _LOGGER.warning("Copy of %s failed: %s", clip.trace_id, err)
            raise ShareError("converting the video failed") from err

        await hass.async_add_executor_job(cache.prune, hass)
    return target


class KiwibitShareView(HomeAssistantView):
    """Download of a prepared copy (signed URL). The last part of the path is the file name on the phone."""

    url = "/api/kiwibit/share/{entry_id}/{trace_id}/{name}"
    name = "api:kiwibit:share"
    requires_auth = True

    def __init__(self, hass: HomeAssistant) -> None:
        self.hass = hass

    async def get(self, request: web.Request, entry_id: str, trace_id: str, name: str) -> web.StreamResponse:
        if not _SAFE.match(entry_id) or not _SAFE.match(trace_id) or not re.fullmatch(r"[A-Za-z0-9_-]{1,120}\.mp4", name):
            raise web.HTTPBadRequest
        entry = self.hass.config_entries.async_get_entry(entry_id)
        archive = getattr(getattr(entry, "runtime_data", None), "archive", None)
        if entry is None or entry.domain != DOMAIN or archive is None or not (clip := archive.clips.get(trace_id)):
            raise web.HTTPNotFound
        check_request(self.hass, request, clip.serial)
        try:
            path = await async_prepare(self.hass, archive, clip)
        except ShareError as err:
            raise web.HTTPNotFound(text=str(err)) from err
        return web.FileResponse(path, headers={
            "Content-Type": "video/mp4", "Content-Disposition": f'attachment; filename="{name}"',
            "Cache-Control": "private, max-age=3600",
        })
