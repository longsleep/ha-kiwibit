"""ffmpeg runs that write one file: the archive copy, the playable MP4 of a cloud clip, the share copy.

ffmpeg writes next to the target (*.part.mp4); the result replaces the target only when ffmpeg succeeded. Whatever
ends the wait (an error, the timeout, cancellation on unload or shutdown) ends ffmpeg too and removes the part
file, so no process outlives the task that started it.
"""

from __future__ import annotations

import asyncio
from functools import partial
from pathlib import Path
import re
import shutil

from homeassistant.core import HomeAssistant


class FfmpegError(Exception):
    """ffmpeg failed; the message is its redacted error output."""


class FfmpegMissing(FfmpegError):
    """No ffmpeg on this host."""


class FfmpegTimeout(FfmpegError):
    """ffmpeg did not finish in time."""


def redact(text: str) -> str:
    """Messages without URLs: the cloud's are signed, the relay's carry its credentials."""
    return re.sub(r"\b[a-z][a-z0-9+.-]*://[^\s'\"]+", "<url>", text, flags=re.IGNORECASE).strip()


async def async_ffmpeg_binary(hass: HomeAssistant) -> str | None:
    """Path of ffmpeg (looking it up reads the file system, hence the executor)."""
    return await hass.async_add_executor_job(shutil.which, "ffmpeg")


async def async_end_process(proc: asyncio.subprocess.Process) -> None:
    """Kill a process that is still running and reap it."""
    if proc.returncode is None:
        proc.kill()
        await proc.wait()


async def async_ffmpeg_to_file(hass: HomeAssistant, args: list[str], target: Path, timeout: float) -> None:
    """Run `ffmpeg -v error -y <args> <part file>` and move the part file to `target` when it is not empty."""
    if not (ffmpeg := await async_ffmpeg_binary(hass)):
        raise FfmpegMissing("ffmpeg not available")
    tmp = target.with_suffix(".part.mp4")
    proc = await asyncio.create_subprocess_exec(
        ffmpeg, "-v", "error", "-y", *args, str(tmp),
        stdout=asyncio.subprocess.DEVNULL, stderr=asyncio.subprocess.PIPE,
    )
    try:
        _, err = await asyncio.wait_for(proc.communicate(), timeout)
    except BaseException as stop:
        await async_end_process(proc)
        await hass.async_add_executor_job(partial(tmp.unlink, missing_ok=True))
        if isinstance(stop, TimeoutError):
            raise FfmpegTimeout(f"ffmpeg took longer than {timeout:.0f} s") from None
        raise

    def finish() -> bool:
        if proc.returncode == 0 and tmp.is_file() and tmp.stat().st_size > 0:
            tmp.replace(target)
            return True
        tmp.unlink(missing_ok=True)
        return False

    if not await hass.async_add_executor_job(finish):
        raise FfmpegError(redact(err.decode(errors="replace"))[-300:] or f"ffmpeg exit code {proc.returncode}")
