"""Pictures and recordings from the links the cloud gives.

The links are data from outside: only https is followed, so that none of them can name a file or a plain-text
service of this host's network.
"""

from __future__ import annotations

import os
from pathlib import Path

import aiohttp
import certifi

from homeassistant.core import HomeAssistant

from .transcode import async_ffmpeg_to_file

# What ffmpeg may open for a recording: the playlist, its segments and their keys. httpproxy: an https proxy set in
# the environment of Home Assistant.
PROTOCOLS = "https,tls,tcp,crypto,httpproxy"


class UnsafeLink(aiohttp.ClientError):
    """The cloud gave a link that is not followed."""


def require_https(url: str) -> str:
    if not url.lower().startswith("https://"):
        raise UnsafeLink("the cloud gave a link that is not https")
    return url


async def async_download(session: aiohttp.ClientSession, url: str, timeout: float) -> bytes:
    """A picture. The links lead straight to the storage, so a redirect is not expected and not followed."""
    async with session.get(
        require_https(url), timeout=aiohttp.ClientTimeout(total=timeout), allow_redirects=False,
    ) as resp:
        resp.raise_for_status()
        if resp.status != 200:
            raise UnsafeLink(f"unexpected answer {resp.status} to a picture request")
        return await resp.read()


def _ca_file() -> str:
    """The certificate authorities Home Assistant itself trusts."""
    return os.environ.get("REQUESTS_CA_BUNDLE") or certifi.where()


async def async_video_to_file(hass: HomeAssistant, url: str, target: Path, timeout: float) -> None:
    """Remux a recording (HLS) to MP4, without re-encoding.

    ffmpeg checks no certificates unless told to. It applies tls_verify to the playlist only, not to the segments.
    """
    require_https(url)
    ca_file = await hass.async_add_executor_job(_ca_file)
    await async_ffmpeg_to_file(hass, [
        "-protocol_whitelist", PROTOCOLS, "-tls_verify", "1", "-ca_file", ca_file, "-i", url,
        "-c", "copy", "-movflags", "+faststart", "-f", "mp4",
    ], target, timeout)
