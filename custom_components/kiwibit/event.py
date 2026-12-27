"""Event entity: fires on new cloud events (ring, person, motion...)."""

from __future__ import annotations

import time

from homeassistant.components.event import EventDeviceClass, EventEntity
from homeassistant.core import HomeAssistant, callback
from homeassistant.helpers.dispatcher import async_dispatcher_connect
from homeassistant.helpers.entity_platform import AddConfigEntryEntitiesCallback
from homeassistant.util import dt as dt_util

from .const import LIBRARY_WINDOW_S
from .coordinator import KiwibitConfigEntry, KiwibitCoordinator, bird_info, ts_seconds
from .entity import KiwibitEntity
from .events import EVENT_TYPES, event_tags, event_type
from .archive import live_signal


async def async_setup_entry(
    hass: HomeAssistant, entry: KiwibitConfigEntry, async_add_entities: AddConfigEntryEntitiesCallback
) -> None:
    coordinator = entry.runtime_data
    async_add_entities(KiwibitEvent(coordinator, sn) for sn in coordinator.data)


class KiwibitEvent(KiwibitEntity, EventEntity):
    """Triggers once per new library item (detected by cloud polling, up to ~60 s late)."""

    _attr_translation_key = "activity"
    _attr_event_types = EVENT_TYPES
    # Signed links that open without a login: for automations, not for the history.
    _unrecorded_attributes = frozenset({"image_url", "video_url"})

    def __init__(self, coordinator: KiwibitCoordinator, serial: str) -> None:
        super().__init__(coordinator, serial, "event")
        dev = self.cam.device
        is_doorbell = str(dev.get("displayModelNo") or "").upper().startswith("DB") or any(
            "DOORBELL" in str(ev.get("doorbellTags") or "").upper() for ev in self.cam.events
        )
        self._attr_device_class = EventDeviceClass.DOORBELL if is_doorbell else EventDeviceClass.MOTION
        # Events already in the cloud at startup are history, not new.
        self._seen: set[str] = {ev["traceId"] for ev in self._recent_events()}

    def _recent_events(self) -> list[dict]:
        """Events of the polled period. The list also holds older ones from the archive, which come and go."""
        since = time.time() - LIBRARY_WINDOW_S
        return [ev for ev in self.cam.events if ev.get("traceId") and (ts_seconds(ev.get("timestamp")) or 0) >= since]

    async def async_added_to_hass(self) -> None:
        await super().async_added_to_hass()
        self.async_on_remove(async_dispatcher_connect(self.hass, live_signal(self.serial), self._handle_live))

    @callback
    def _handle_live(self, clip: dict) -> None:
        """A live view was recorded: list it with the other activity."""
        self._trigger_event("live", {
            "trace_id": clip.get("trace_id"),
            "source": "live",
            "started": dt_util.utc_from_timestamp(clip["ts"]).isoformat() if clip.get("ts") else None,
            "duration_s": clip.get("period"),
        })
        self.async_write_ha_state()

    @callback
    def _handle_coordinator_update(self) -> None:
        if self.serial not in self.coordinator.data:  # no longer shared with the account
            super()._handle_coordinator_update()
            return
        recent = self._recent_events()
        new = [ev for ev in recent if ev["traceId"] not in self._seen]
        self._seen = {ev["traceId"] for ev in recent}
        for ev in reversed(new):  # oldest first
            bird = bird_info(ev) or {}
            self._trigger_event(event_type(ev), {
                "species": bird.get("name"),
                "species_latin": bird.get("latin"),
                "confidence": bird.get("confidence"),
                "tags": event_tags(ev),
                "trace_id": ev.get("traceId"),
                "image_url": ev.get("imageUrl"),
                "video_url": ev.get("videoUrl"),
                "duration_s": ev.get("period"),
            })
        super()._handle_coordinator_update()
