"""Kiwibit binary sensors."""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass
import time

from homeassistant.components.binary_sensor import (
    BinarySensorDeviceClass,
    BinarySensorEntity,
    BinarySensorEntityDescription,
)
from homeassistant.const import EntityCategory
from homeassistant.core import HomeAssistant
from homeassistant.helpers.entity_platform import AddConfigEntryEntitiesCallback

from .const import RECENT_EVENT_S
from .coordinator import CameraData, KiwibitConfigEntry, ts_seconds
from .cloud_fields import async_add_cloud_fields
from .entity import KiwibitEntity

ONLINE_KEYS = ("online", "onlineStatus", "deviceStatus")


def _online(cam: CameraData) -> bool | None:
    for key in ONLINE_KEYS:
        if key in cam.device:
            v = cam.device[key]
            return v in (1, True, "1", "online", "ONLINE")
    return None


def _recent(cam: CameraData) -> bool:
    ev = cam.last_event
    t = ts_seconds(ev.get("timestamp")) if ev else None
    return bool(t and time.time() - t < RECENT_EVENT_S)


@dataclass(frozen=True, kw_only=True)
class KiwibitBinaryDescription(BinarySensorEntityDescription):
    value_fn: Callable[[CameraData], bool | None]
    exists_fn: Callable[[CameraData], bool] = lambda cam: True


BINARY_SENSORS: tuple[KiwibitBinaryDescription, ...] = (
    KiwibitBinaryDescription(
        key="recent_event",
        translation_key="recent_event",
        device_class=BinarySensorDeviceClass.MOTION,
        value_fn=_recent,
    ),
    KiwibitBinaryDescription(
        key="charging",
        device_class=BinarySensorDeviceClass.BATTERY_CHARGING,
        value_fn=lambda cam: bool(cam.device.get("isCharging")),
        exists_fn=lambda cam: "isCharging" in cam.device,
    ),
    KiwibitBinaryDescription(
        key="awake",
        translation_key="awake",
        entity_category=EntityCategory.DIAGNOSTIC,
        value_fn=lambda cam: bool(cam.device.get("awake")),
        exists_fn=lambda cam: "awake" in cam.device,
    ),
    KiwibitBinaryDescription(
        key="online",
        device_class=BinarySensorDeviceClass.CONNECTIVITY,
        entity_category=EntityCategory.DIAGNOSTIC,
        value_fn=_online,
        exists_fn=lambda cam: any(k in cam.device for k in ONLINE_KEYS),
    ),
)


async def async_setup_entry(
    hass: HomeAssistant, entry: KiwibitConfigEntry, async_add_entities: AddConfigEntryEntitiesCallback
) -> None:
    coordinator = entry.runtime_data
    async_add_entities(
        KiwibitBinarySensor(coordinator, sn, desc)
        for sn, cam in coordinator.data.items()
        for desc in BINARY_SENSORS
        if desc.exists_fn(cam)
    )
    async_add_cloud_fields(entry, async_add_entities, binary=True)


class KiwibitBinarySensor(KiwibitEntity, BinarySensorEntity):
    entity_description: KiwibitBinaryDescription

    def __init__(self, coordinator, serial: str, description: KiwibitBinaryDescription) -> None:
        super().__init__(coordinator, serial, description.key)
        self.entity_description = description

    @property
    def is_on(self) -> bool | None:
        return self.entity_description.value_fn(self.cam)
