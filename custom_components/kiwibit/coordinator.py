"""Cloud polling for Kiwibit: devices, cover images and recent events."""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import timedelta
import logging
import time
from collections import Counter
from typing import Any

import aiohttp

from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant
from homeassistant.exceptions import ConfigEntryAuthFailed
from homeassistant.helpers.storage import Store
from homeassistant.helpers.update_coordinator import DataUpdateCoordinator, UpdateFailed
from homeassistant.util import dt as dt_util

from .api import KiwibitApi, KiwibitAuthError, KiwibitError
from .const import (
    BIRD_SUMMARY_DAYS,
    DETAIL_INTERVAL_S,
    DOMAIN,
    LIBRARY_MAX_PAGES,
    LIBRARY_PAGE,
    LIBRARY_WINDOW_S,
    MAX_UPDATE_INTERVAL_S,
    TREND_MAX_STEP,
    TREND_MIN_S,
    TREND_WINDOW_S,
    UPDATE_INTERVAL_S,
)

_LOGGER = logging.getLogger(__name__)


def battery_store(hass: HomeAssistant, entry_id: str) -> Store[dict[str, list]]:
    return Store(hass, 1, f"{DOMAIN}.battery.{entry_id}")


def ts_seconds(value: Any) -> float | None:
    """Timestamps come as seconds or milliseconds, as int or string."""
    try:
        t = float(value)
    except (TypeError, ValueError):
        return None
    return t / 1000 if t > 1e12 else t


def bird_info(ev: dict) -> dict | None:
    """Recognised bird of an event: {name, latin, confidence}; None when it is no bird event.

    `name` is None for a bird the cloud saw but could not name.
    """
    found = None
    for info in ev.get("subcategoryInfoList") or []:
        if not isinstance(info, dict) or str(info.get("objectType") or "").lower() != "bird":
            continue
        name = str(info.get("objectName") or "").strip()
        if name.lower() in ("", "unidentified", "unknown"):
            name = ""
        try:
            conf = float(info.get("confidence"))
            # 0 is what the cloud sends when it gives no value.
            conf = round(conf * 100 if conf <= 1 else conf, 1) or None
        except (TypeError, ValueError):
            conf = None
        bird = {"name": name or None, "latin": info.get("birdStdName") or None, "confidence": conf}
        if name:
            return bird
        found = found or bird
    if found is None and "BIRD" in str(ev.get("tags") or "").upper():
        found = {"name": None, "latin": None, "confidence": None}
    return found


def add_battery_sample(samples: list[tuple[float, float]], now: float, level: Any) -> float | None:
    """Remember a charge level and return the trend in % per hour, None while there is too little data."""
    try:
        level = float(level)
    except (TypeError, ValueError):
        return None
    if samples and abs(level - samples[-1][1]) > TREND_MAX_STEP:
        samples.clear()
    # One value a minute is enough; a change of the level is always kept.
    if not samples or level != samples[-1][1] or now - samples[-1][0] >= 60:
        samples.append((now, level))
    while samples[0][0] < now - TREND_WINDOW_S:
        samples.pop(0)
    span = now - samples[0][0]
    return round((level - samples[0][1]) / span * 3600, 1) if span >= TREND_MIN_S else None


def clip_event(clip: Any) -> dict:
    """An archived recording in the shape of a cloud event."""
    ev = {"traceId": clip.trace_id, "serialNumber": clip.serial, "timestamp": clip.ts, "period": clip.period,
          "tags": ",".join(clip.tags)}
    if clip.species:
        ev["subcategoryInfoList"] = [{"objectType": "bird", "objectName": clip.species, "birdStdName": clip.latin}]
    return ev


@dataclass
class CameraData:
    """Everything known about one camera after a poll."""

    device: dict
    cover_url: str | None = None
    cover_time: float | None = None
    events: list[dict] = field(default_factory=list)
    live_still: tuple[bytes, float] | None = None
    battery_trend: float | None = None
    settings: dict[str, Any] = field(default_factory=dict)
    bird_summary: dict[str, Any] = field(default_factory=dict)

    @property
    def snapshot_time(self) -> float | None:
        """Unix time of the newest still image, live view frames included."""
        times = [self.cover_time, ts_seconds(self.last_event.get("timestamp")) if self.last_event else None,
                 self.live_still[1] if self.live_still else None]
        return max((t for t in times if t), default=None)

    @property
    def newest_live_still(self) -> bytes | None:
        """The last live view frame, if the cloud has nothing newer."""
        return self.live_still[0] if self.live_still and self.live_still[1] == self.snapshot_time else None

    @property
    def last_event(self) -> dict | None:
        return self.events[0] if self.events else None

    @property
    def events_today(self) -> list[dict]:
        start = dt_util.start_of_local_day().timestamp()
        return [ev for ev in self.events if (ts_seconds(ev.get("timestamp")) or 0) >= start]

    @property
    def species_today(self) -> dict[str, int]:
        """Visits per recognised species since local midnight, most frequent first."""
        names = [b["name"] for ev in self.events_today if (b := bird_info(ev)) and b["name"]]
        return dict(Counter(names).most_common())

    @property
    def last_bird(self) -> tuple[dict, dict] | None:
        """(event, bird) of the newest event with a recognised species."""
        for ev in self.events:
            bird = bird_info(ev)
            if bird and bird["name"]:
                return ev, bird
        return None

    @property
    def snapshot_url(self) -> str | None:
        """Newest still image: cover image or last event image."""
        ev = self.last_event
        ev_t = ts_seconds(ev.get("timestamp")) if ev else None
        if ev and ev.get("imageUrl") and (self.cover_time is None or (ev_t or 0) >= self.cover_time):
            return ev["imageUrl"]
        return self.cover_url or (ev.get("imageUrl") if ev else None)


type KiwibitConfigEntry = ConfigEntry[KiwibitCoordinator]


class KiwibitCoordinator(DataUpdateCoordinator[dict[str, CameraData]]):
    """Poll the Kiwibit cloud."""

    config_entry: KiwibitConfigEntry

    def __init__(self, hass: HomeAssistant, entry: KiwibitConfigEntry, api: KiwibitApi) -> None:
        super().__init__(
            hass,
            _LOGGER,
            config_entry=entry,
            name=DOMAIN,
            update_interval=timedelta(seconds=UPDATE_INTERVAL_S),
        )
        self.api = api
        # Raw payloads of the last poll, for diagnostics (field names vary by model).
        self.raw: dict[str, Any] = {}
        self._events: dict[str, dict] = {}
        self._details: dict[str, dict] = {}
        self._details_at = 0.0
        self.archive: Any = None
        self._battery: dict[str, list[tuple[float, float]]] = {}
        # Kept on disk: the trend needs half an hour of values and must survive a restart.
        self._battery_store = battery_store(hass, entry.entry_id)
        self._battery_loaded = False
        self._settings: dict[str, dict] = {}
        self._bird_summary: dict[str, dict] = {}

    async def _read_events(self, serials: list[str], now: int) -> list[dict]:
        """Library of the last day. Pages are read until one brings nothing new."""
        start = now - LIBRARY_WINDOW_S
        for page in range(LIBRARY_MAX_PAGES):
            items = await self.api.library(
                serials, start=start, end=now, offset=page * LIBRARY_PAGE, limit=LIBRARY_PAGE,
            )
            fresh = [ev for ev in items if ev["traceId"] not in self._events]
            # Known items are replaced too: species and duration can arrive later.
            self._events.update({ev["traceId"]: ev for ev in items})
            if len(items) < LIBRARY_PAGE or not fresh:
                break
        self._events = {k: ev for k, ev in self._events.items() if (ts_seconds(ev.get("timestamp")) or 0) >= start}
        return list(self._events.values())

    def _with_archive(self, events: list[dict], serials: list[str], now: int) -> list[dict]:
        """Add recordings that are only kept locally.

        The cloud shows a shared account nothing from before the sharing, and deletes old items.
        """
        if self.archive is None:
            return events
        known = {ev["traceId"] for ev in events}
        found = []
        for sn in serials:
            clips = [c for c in self.archive.for_camera(sn) if c.kind != "live"]  # newest first
            # The last event and the last bird stay known, however long ago they were.
            keep = {c.trace_id for c in (clips[:1] + [c for c in clips if c.species][:1])}
            found += [clip_event(c) for c in clips if c.trace_id not in known
                      and (c.ts >= now - LIBRARY_WINDOW_S or c.trace_id in keep)]
        return events + found

    async def _read_details(self, serials: list[str]) -> None:
        if time.monotonic() - self._details_at < DETAIL_INTERVAL_S and self._details_at:
            return
        for sn in serials:
            try:
                detail = await self.api.device(sn)
            except KiwibitAuthError:
                raise
            except KiwibitError as err:
                _LOGGER.debug("Camera details not available: %s", err)
                continue
            if isinstance(detail, dict):
                self._details[sn] = detail
            for target, read in ((self._settings, lambda: self.api.settings(sn)),
                                 (self._bird_summary, lambda: self.api.bird_summary(sn, BIRD_SUMMARY_DAYS))):
                try:
                    target[sn] = await read()
                except KiwibitAuthError:
                    raise
                except KiwibitError as err:
                    _LOGGER.debug("Extra data not available: %s", err)
        self._details_at = time.monotonic()

    async def _async_load_battery(self) -> None:
        """Values from before the restart, as far as they are recent."""
        self._battery_loaded = True
        since = time.time() - TREND_WINDOW_S
        for sn, samples in (await self._battery_store.async_load() or {}).items():
            self._battery[sn] = [(ts, level) for ts, level in samples if since <= ts <= time.time()]

    async def async_save_battery(self) -> None:
        """Write now: a delayed save would come after the entry was unloaded, or even removed."""
        await self._battery_store.async_save(self._battery)

    async def _async_update_data(self) -> dict[str, CameraData]:
        if not self._battery_loaded:
            await self._async_load_battery()
        try:
            data = await self._poll()
        except UpdateFailed:
            self.update_interval = min(self.update_interval * 2, timedelta(seconds=MAX_UPDATE_INTERVAL_S))
            raise
        self.update_interval = timedelta(seconds=UPDATE_INTERVAL_S)
        return data

    async def _poll(self) -> dict[str, CameraData]:
        try:
            devices = await self.api.devices()
            try:
                covers = await self.api.cover_images()
            except KiwibitError as err:
                _LOGGER.debug("Cover images not available: %s", err)
                covers = []
            now = int(time.time())
            serials = [d["serialNumber"] for d in devices if d.get("serialNumber")]
            events = await self._read_events(serials, now) if serials else []
            events = self._with_archive(events, serials, now)
            await self._read_details(serials)
        except KiwibitAuthError as err:
            raise ConfigEntryAuthFailed(str(err)) from err
        except (KiwibitError, aiohttp.ClientError, TimeoutError) as err:
            raise UpdateFailed(str(err)) from err

        self.raw = {"devices": devices, "covers": covers, "events": events[:5]}
        data: dict[str, CameraData] = {}
        for dev in devices:
            sn = dev.get("serialNumber")
            if sn:
                extra = {k: v for k, v in self._details.get(sn, {}).items() if dev.get(k) is None}
                data[sn] = CameraData(
                    device={**dev, **extra}, settings=self._settings.get(sn, {}),
                    bird_summary=self._bird_summary.get(sn, {}),
                )
                samples = self._battery.setdefault(sn, [])
                before = len(samples), samples[-1:]
                if dev.get("online") == 0:
                    samples.clear()  # the cloud repeats the last known level
                else:
                    data[sn].battery_trend = add_battery_sample(samples, time.time(), dev.get("batteryLevel"))
                if before != (len(samples), samples[-1:]):
                    self._battery_store.async_delay_save(lambda: self._battery, 30)
                if self.data and sn in self.data:
                    data[sn].live_still = self.data[sn].live_still
        for c in covers:
            cam = data.get(c.get("serialNumber"))
            if cam:
                cam.cover_url = c.get("lastPushImageUrl")
                cam.cover_time = ts_seconds(c.get("lastPushTime"))
        for ev in sorted(events, key=lambda e: ts_seconds(e.get("timestamp")) or 0, reverse=True):
            cam = data.get(ev.get("serialNumber"))
            if cam:
                cam.events.append(ev)
        return data
