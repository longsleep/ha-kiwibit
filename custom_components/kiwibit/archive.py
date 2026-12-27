"""Local archive: keep a copy of every cloud recording on the HA host for a few days.

After each poll the archive looks at the library items whose recording is over and
saves them as MP4 (ffmpeg remux of the cloud HLS, no re-encoding) plus the JPEG
thumbnail, under <config>/kiwibit/<entry_id>/. The index survives the cloud deleting
the event, so the media browser can still play it. Live views recorded by HA are
stored here too (kind "live").
"""

from __future__ import annotations

import asyncio
from dataclasses import asdict, dataclass, field
from datetime import datetime
import json
import logging
from pathlib import Path
import re
import time

import aiohttp

from homeassistant.core import HomeAssistant, callback
from homeassistant.helpers.dispatcher import async_dispatcher_send
from homeassistant.helpers.storage import Store

from . import cache
from .bird_image import async_bird_image, keyshot
from .cloud_media import async_download, async_video_to_file
from .const import DOMAIN
from .coordinator import bird_info, ts_seconds
from .events import event_tags, event_type
from .transcode import redact

_LOGGER = logging.getLogger(__name__)

# Wait this long after the end of a recording before fetching it (the cloud finishes
# uploading the last segments a little later).
SETTLE_S = 60
# Without a duration the event is still being recorded; give up waiting after this.
UNKNOWN_PERIOD_WAIT_S = 240
MAX_ATTEMPTS = 3
FFMPEG_TIMEOUT_S = 180


def archive_store(hass: HomeAssistant, entry_id: str) -> Store[dict[str, float]]:
    return Store(hass, 1, f"{DOMAIN}.archive.{entry_id}")


@dataclass
class ArchivedClip:
    trace_id: str
    serial: str
    ts: float
    kind: str  # ring, person, ... or "live"
    tags: list[str] = field(default_factory=list)
    period: float | None = None
    video: str | None = None  # file name inside the archive folder
    image: str | None = None
    species: str | None = None
    locked: bool = False  # never deleted automatically
    latin: str | None = None
    bird: str | None = None  # picture cropped to the bird

    @property
    def files(self) -> list[str]:
        return [name for name in (self.video, self.image, self.bird) if name]


class KiwibitArchive:
    """Archive of one config entry."""

    def __init__(
        self, hass: HomeAssistant, entry_id: str, session: aiohttp.ClientSession,
        days: int, types: set[str], max_gb: float = 0,
    ) -> None:
        self.hass = hass
        self.days = days
        self.types = types
        self.max_gb = max_gb
        self.dir = Path(hass.config.path("kiwibit", entry_id))
        self._session = session
        self._index_file = self.dir / "index.json"
        self.clips: dict[str, ArchivedClip] = {}
        self._attempts: dict[str, int] = {}
        self._queue: asyncio.Queue[dict] = asyncio.Queue()
        self._queued: set[str] = set()
        self._worker: asyncio.Task | None = None
        self._pruning = asyncio.Lock()
        self._saving = asyncio.Lock()
        # Time of the newest recording that went because of max_gb. The cloud still lists it for a while; without
        # this it would be downloaded and deleted again at every poll.
        self._full_until = 0.0
        self._store = archive_store(hass, entry_id)

    # --- lifecycle -------------------------------------------------------------
    async def async_load(self) -> None:
        def load() -> dict[str, ArchivedClip]:
            self.dir.mkdir(parents=True, exist_ok=True)
            if not self._index_file.exists():
                return {}
            raw = json.loads(self._index_file.read_text("utf-8"))
            return {k: ArchivedClip(**v) for k, v in raw.items()}

        try:
            self.clips = await self.hass.async_add_executor_job(load)
        except (OSError, ValueError, TypeError) as err:
            _LOGGER.warning("Archive index unreadable, starting empty: %s", err)
            self.clips = {}
        self._full_until = (await self._store.async_load() or {}).get("full_until", 0.0)
        await self.async_prune()

    def start(self, create_task) -> None:  # noqa: ANN001
        self._worker = create_task(self._run(), "kiwibit_archive")

    async def async_stop(self) -> None:
        """End the worker and wait for it, so that its ffmpeg is gone too."""
        if self._worker:
            self._worker.cancel()
            await asyncio.wait([self._worker])

    async def async_set_limits(self, days: int, max_gb: float, types: set[str]) -> None:
        """Apply changed options."""
        if self.max_gb and (not max_gb or max_gb > self.max_gb):
            await self._set_full_until(0.0)  # there is room again for what the cloud still has
        self.days, self.max_gb, self.types = days, max_gb, types
        await self.async_prune()

    # --- public ----------------------------------------------------------------
    def path(self, name: str) -> Path:
        return self.dir / name

    def for_camera(self, serial: str) -> list[ArchivedClip]:
        clips = [c for c in self.clips.values() if c.serial == serial and c.video]
        return sorted(clips, key=lambda c: c.ts, reverse=True)

    @callback
    def async_sync(self, events: list[dict]) -> None:
        """Queue the finished recordings that are not archived yet."""
        if not self.types - {"live"}:
            return
        now = time.time()
        for ev in events:
            trace = ev.get("traceId")
            if not trace or trace in self._queued or not ev.get("videoUrl"):
                continue
            if (clip := self.clips.get(trace)) and not self._news(clip, ev):
                continue
            if self._attempts.get(trace, 0) >= MAX_ATTEMPTS:
                continue
            if event_type(ev) not in self.types:
                continue
            start = ts_seconds(ev.get("timestamp")) or now
            if self.days and now - start > self.days * 86400:
                continue
            if not clip and start <= self._full_until:
                continue
            period = ev.get("period")
            if isinstance(period, (int, float)) and period > 0:
                ready = start + period + SETTLE_S
            else:
                ready = start + UNKNOWN_PERIOD_WAIT_S
            if now < ready:
                continue
            self._queued.add(trace)
            self._queue.put_nowait(ev)

    @staticmethod
    def _news(clip: ArchivedClip, ev: dict) -> bool:
        """The cloud recognises birds a while after the recording: does it know more than the archive?"""
        return bool(not clip.species and (bird_info(ev) or {}).get("name")) or bool(not clip.bird and keyshot(ev))

    async def _add_bird(self, clip: ArchivedClip, ev: dict) -> None:
        bird = bird_info(ev) or {}
        if bird.get("name"):
            clip.species, clip.latin, clip.kind = bird["name"], bird["latin"], event_type(ev)
        if not clip.bird and clip.video and (data := await async_bird_image(self.hass, self._session, ev)):
            name = f"{Path(clip.video).stem}_bird.jpg"
            await self.hass.async_add_executor_job((self.dir / name).write_bytes, data)
            clip.bird = name

    async def async_add_live(self, serial: str, started: float, tmp_file: Path, image: bytes | None) -> None:
        """Register a recorded live view (file already written in the archive folder)."""
        trace = f"live-{serial[-6:]}-{int(started)}"
        name = f"{_stamp(started)}_{serial[-6:]}_live.mp4"
        img_name = None

        def move() -> None:
            tmp_file.replace(self.dir / name)
            if image:
                (self.dir / f"{trace}.jpg").write_bytes(image)

        await self.hass.async_add_executor_job(move)
        if image:
            img_name = f"{trace}.jpg"
        self.clips[trace] = ArchivedClip(
            trace, serial, started, "live", period=round(time.time() - started), video=name, image=img_name,
        )
        async_dispatcher_send(self.hass, live_signal(serial), asdict(self.clips[trace]))
        await self._save_index()
        await self.async_prune()

    async def async_set_locked(self, trace_id: str, locked: bool) -> bool:
        """Protect a recording from the automatic cleanup, or release it."""
        clip = self.clips.get(trace_id)
        if clip is None:
            return False
        clip.locked = locked
        await self._save_index()
        return True

    def _over_size(self, clips: list[ArchivedClip]) -> list[ArchivedClip]:
        """The oldest unlocked recordings that have to go to get below max_gb (file access: executor)."""
        sizes = {}
        for clip in clips:
            files = [self.dir / name for name in clip.files]
            sizes[clip.trace_id] = sum(p.stat().st_size for p in files if p.exists())
        excess = sum(sizes.values()) - self.max_gb * 1e9
        out = []
        for clip in sorted(clips, key=lambda c: c.ts):
            if excess <= 0:
                break
            if not clip.locked:
                out.append(clip)
                excess -= sizes[clip.trace_id]
        return out

    async def async_prune(self, _now: datetime | None = None) -> None:
        """Apply the limits. Never raises for a file problem: the next run tries again."""
        async with self._pruning:
            try:
                await self._prune()
            except OSError as err:
                _LOGGER.warning("Archive cleanup failed: %s", err)

    async def _prune(self) -> None:
        # days == 0: no age limit; max_gb == 0: no size limit. Locked recordings always stay.
        limit = time.time() - self.days * 86400
        old = [c for c in self.clips.values() if c.ts < limit and not c.locked] if self.days else []
        if self.max_gb:
            gone = {c.trace_id for c in old}
            rest = [c for c in self.clips.values() if c.trace_id not in gone]
            if excess := await self.hass.async_add_executor_job(self._over_size, rest):
                await self._set_full_until(max(self._full_until, *(c.ts for c in excess)))
                old += excess
        old = [c for c in old if not c.locked]  # locked while the sizes were read

        def remove() -> list[str]:
            """Trace ids whose files are gone; a recording that cannot be deleted stays in the index."""
            removed = []
            for clip in old:
                try:
                    for name in clip.files:
                        (self.dir / name).unlink(missing_ok=True)
                except OSError as err:
                    _LOGGER.warning("Archive: cannot delete %s: %s", clip.trace_id, err)
                else:
                    removed.append(clip.trace_id)
            # Leftovers of a crash.
            for part in self.dir.glob("*.part.mp4"):
                try:
                    if part.stat().st_mtime < time.time() - 3600:
                        part.unlink()
                except OSError as err:  # also a recording that was finished just now
                    _LOGGER.debug("Archive: %s not cleaned up: %s", part.name, err)
            cache.forget(self.hass, removed)
            return removed

        removed = await self.hass.async_add_executor_job(remove)
        for trace in removed:
            self.clips.pop(trace, None)
        if removed:
            _LOGGER.debug("Archive: removed %d clips (limits: %d days, %s GB)", len(removed), self.days, self.max_gb)
            await self._save_index()

    async def _set_full_until(self, ts: float) -> None:
        if ts != self._full_until:
            self._full_until = ts
            await self._store.async_save({"full_until": ts})

    # --- worker ----------------------------------------------------------------
    async def _run(self) -> None:
        while True:
            ev = await self._queue.get()
            trace = ev["traceId"]
            try:
                await self._archive(ev)
            except asyncio.CancelledError:
                raise
            except Exception as err:  # noqa: BLE001
                self._attempts[trace] = self._attempts.get(trace, 0) + 1
                _LOGGER.warning("Archive of %s failed (attempt %d): %s", trace, self._attempts[trace], redact(str(err)))
            finally:
                self._queued.discard(trace)
            if self.max_gb:
                await self.async_prune()

    async def _archive(self, ev: dict) -> None:
        trace, serial = ev["traceId"], ev.get("serialNumber") or ""
        if clip := self.clips.get(trace):
            await self._add_bird(clip, ev)
            await self._save_index()
            return
        start = ts_seconds(ev.get("timestamp")) or time.time()
        if start <= self._full_until:  # the archive filled up while this one was queued
            return
        kind = event_type(ev)
        # Serial number and id come from the cloud: nothing but plain characters in a file name.
        base = re.sub(r"[^A-Za-z0-9_-]", "_", f"{_stamp(start)}_{serial[-6:]}_{kind}_{trace[-8:]}")
        video = f"{base}.mp4"
        await async_video_to_file(self.hass, ev["videoUrl"], self.dir / video, FFMPEG_TIMEOUT_S)
        image = None
        if ev.get("imageUrl"):
            try:
                data = await async_download(self._session, ev["imageUrl"], 30)
                await self.hass.async_add_executor_job((self.dir / f"{base}.jpg").write_bytes, data)
                image = f"{base}.jpg"
            except (aiohttp.ClientError, TimeoutError, OSError) as err:
                _LOGGER.debug("Archive: no thumbnail for %s: %s", trace, redact(str(err)))
        period = ev.get("period")
        self.clips[trace] = ArchivedClip(
            trace, serial, start, kind, event_tags(ev),
            float(period) if isinstance(period, (int, float)) else None, video, image,
            (bird_info(ev) or {}).get("name"),
        )
        try:
            await self._add_bird(self.clips[trace], ev)
        except (aiohttp.ClientError, TimeoutError, OSError) as err:
            _LOGGER.debug("Archive: no bird picture for %s yet: %s", trace, redact(str(err)))
        await self._save_index()
        _LOGGER.debug("Archived %s as %s", trace, video)

    async def _save_index(self) -> None:
        def write(data: dict[str, dict]) -> None:
            tmp = self._index_file.with_suffix(".tmp")
            tmp.write_text(json.dumps(data, ensure_ascii=False), "utf-8")
            tmp.replace(self._index_file)

        async with self._saving:  # one writer at a time, each with the state of its turn
            await self.hass.async_add_executor_job(write, {k: asdict(v) for k, v in self.clips.items()})


def live_signal(serial: str) -> str:
    """Dispatcher signal sent when a live view of `serial` has been recorded."""
    return f"{DOMAIN}_live_{serial}"


def _stamp(ts: float) -> str:
    return time.strftime("%Y%m%d-%H%M%S", time.localtime(ts))
