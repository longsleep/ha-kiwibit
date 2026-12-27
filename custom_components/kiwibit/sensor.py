"""Kiwibit sensors."""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Any

from homeassistant.components.sensor import (
    SensorDeviceClass,
    SensorEntity,
    SensorEntityDescription,
    SensorStateClass,
)
from homeassistant.const import (
    LIGHT_LUX,
    PERCENTAGE,
    SIGNAL_STRENGTH_DECIBELS_MILLIWATT,
    EntityCategory,
    UnitOfInformation,
)
from homeassistant.core import HomeAssistant
from homeassistant.util import dt as dt_util
from homeassistant.helpers.entity_platform import AddConfigEntryEntitiesCallback

from .coordinator import CameraData, KiwibitConfigEntry, bird_info, ts_seconds
from .cloud_fields import async_add_cloud_fields
from .entity import KiwibitEntity
from .events import event_tags, event_type


def _event_time(cam: CameraData) -> datetime | None:
    ev = cam.last_event
    t = ts_seconds(ev.get("timestamp")) if ev else None
    return datetime.fromtimestamp(t, UTC) if t else None


@dataclass(frozen=True, kw_only=True)
class KiwibitSensorDescription(SensorEntityDescription):
    value_fn: Callable[[CameraData], Any]
    exists_fn: Callable[[CameraData], bool] = lambda cam: True
    attrs_fn: Callable[[CameraData], dict | None] = lambda cam: None


def _sd(cam: CameraData) -> dict:
    card = cam.device.get("sdCard")
    return card if isinstance(card, dict) and card.get("total") else {}


def _last_bird_attrs(cam: CameraData) -> dict | None:
    if not cam.last_bird:
        return None
    ev, bird = cam.last_bird
    t = ts_seconds(ev.get("timestamp"))
    return {
        "latin": bird["latin"],
        "confidence": bird["confidence"],
        "seen": datetime.fromtimestamp(t, UTC).isoformat() if t else None,
        "trace_id": ev.get("traceId"),
    }


def _last_event_attrs(cam: CameraData) -> dict | None:
    ev = cam.last_event
    if not ev:
        return None
    return {
        "type": event_type(ev),
        "species": (bird_info(ev) or {}).get("name"),
        "tags": event_tags(ev),
        "image_url": ev.get("imageUrl"),
        "video_url": ev.get("videoUrl"),
        "duration_s": ev.get("period"),
        "trace_id": ev.get("traceId"),
    }


SENSORS: tuple[KiwibitSensorDescription, ...] = (
    KiwibitSensorDescription(
        key="battery",
        device_class=SensorDeviceClass.BATTERY,
        native_unit_of_measurement=PERCENTAGE,
        state_class=SensorStateClass.MEASUREMENT,
        value_fn=lambda cam: cam.device.get("batteryLevel"),
        exists_fn=lambda cam: cam.device.get("batteryLevel") is not None,
    ),
    KiwibitSensorDescription(
        key="battery_trend",
        translation_key="battery_trend",
        native_unit_of_measurement="%/h",
        state_class=SensorStateClass.MEASUREMENT,
        value_fn=lambda cam: cam.battery_trend,
        exists_fn=lambda cam: cam.device.get("batteryLevel") is not None,
    ),
    KiwibitSensorDescription(
        key="ambient_light",
        device_class=SensorDeviceClass.ILLUMINANCE,
        native_unit_of_measurement=LIGHT_LUX,
        state_class=SensorStateClass.MEASUREMENT,
        value_fn=lambda cam: cam.device.get("ambientLux"),
        # In the cloud's data for every model, filled only by some.
        exists_fn=lambda cam: cam.device.get("ambientLux") is not None,
    ),
    KiwibitSensorDescription(
        key="sd_free",
        translation_key="sd_free",
        device_class=SensorDeviceClass.DATA_SIZE,
        native_unit_of_measurement=UnitOfInformation.MEGABYTES,
        state_class=SensorStateClass.MEASUREMENT,
        entity_category=EntityCategory.DIAGNOSTIC,
        value_fn=lambda cam: _sd(cam).get("free"),
        exists_fn=lambda cam: bool(_sd(cam)),
    ),
    KiwibitSensorDescription(
        key="sd_used",
        translation_key="sd_used",
        native_unit_of_measurement=PERCENTAGE,
        state_class=SensorStateClass.MEASUREMENT,
        entity_category=EntityCategory.DIAGNOSTIC,
        value_fn=lambda cam: round(100 * _sd(cam).get("used", 0) / _sd(cam)["total"], 1) if _sd(cam) else None,
        exists_fn=lambda cam: bool(_sd(cam)),
    ),
    KiwibitSensorDescription(
        key="wifi_channel",
        translation_key="wifi_channel",
        entity_category=EntityCategory.DIAGNOSTIC,
        value_fn=lambda cam: cam.device.get("wifiChannel"),
        exists_fn=lambda cam: cam.device.get("wifiChannel") is not None,
    ),
    KiwibitSensorDescription(
        key="firmware",
        translation_key="firmware",
        entity_category=EntityCategory.DIAGNOSTIC,
        value_fn=lambda cam: cam.device.get("firmwareId"),
        attrs_fn=lambda cam: {"newest": cam.device.get("newestFirmwareId")},
        exists_fn=lambda cam: bool(cam.device.get("firmwareId")),
    ),
    KiwibitSensorDescription(
        key="signal",
        translation_key="signal",
        device_class=SensorDeviceClass.SIGNAL_STRENGTH,
        native_unit_of_measurement=SIGNAL_STRENGTH_DECIBELS_MILLIWATT,
        state_class=SensorStateClass.MEASUREMENT,
        entity_category=EntityCategory.DIAGNOSTIC,
        value_fn=lambda cam: cam.device.get("signalStrength"),
        exists_fn=lambda cam: cam.device.get("signalStrength") is not None,
    ),
    KiwibitSensorDescription(
        key="ip",
        translation_key="ip",
        entity_category=EntityCategory.DIAGNOSTIC,
        entity_registry_enabled_default=False,
        value_fn=lambda cam: cam.device.get("ip"),
        exists_fn=lambda cam: "ip" in cam.device,
    ),
    KiwibitSensorDescription(
        key="wifi",
        translation_key="wifi",
        entity_category=EntityCategory.DIAGNOSTIC,
        entity_registry_enabled_default=False,
        value_fn=lambda cam: cam.device.get("networkName"),
        exists_fn=lambda cam: "networkName" in cam.device,
    ),
    KiwibitSensorDescription(
        key="last_event",
        translation_key="last_event",
        device_class=SensorDeviceClass.TIMESTAMP,
        value_fn=_event_time,
        attrs_fn=_last_event_attrs,
    ),
    KiwibitSensorDescription(
        key="visits_today",
        translation_key="visits_today",
        state_class=SensorStateClass.TOTAL,
        value_fn=lambda cam: sum(1 for ev in cam.events_today if bird_info(ev)),
    ),
    KiwibitSensorDescription(
        key="events_today",
        translation_key="events_today",
        state_class=SensorStateClass.TOTAL,
        value_fn=lambda cam: len(cam.events_today),
    ),
    KiwibitSensorDescription(
        key="species_today",
        translation_key="species_today",
        state_class=SensorStateClass.TOTAL,
        value_fn=lambda cam: len(cam.species_today),
        attrs_fn=lambda cam: {"species": cam.species_today},
    ),
    KiwibitSensorDescription(
        key="last_bird",
        translation_key="last_bird",
        value_fn=lambda cam: cam.last_bird[1]["name"] if cam.last_bird else None,
        attrs_fn=_last_bird_attrs,
    ),
)


async def async_setup_entry(
    hass: HomeAssistant, entry: KiwibitConfigEntry, async_add_entities: AddConfigEntryEntitiesCallback
) -> None:
    coordinator = entry.runtime_data
    async_add_entities(
        KiwibitSensor(coordinator, sn, desc)
        for sn, cam in coordinator.data.items()
        for desc in SENSORS
        if desc.exists_fn(cam)
    )
    async_add_cloud_fields(entry, async_add_entities, binary=False)


class KiwibitSensor(KiwibitEntity, SensorEntity):
    entity_description: KiwibitSensorDescription
    # Signed links that open without a login: for automations, not for the history.
    _unrecorded_attributes = frozenset({"image_url", "video_url"})

    def __init__(self, coordinator, serial: str, description: KiwibitSensorDescription) -> None:
        super().__init__(coordinator, serial, description.key)
        self.entity_description = description

    @property
    def native_value(self):
        return self.entity_description.value_fn(self.cam)

    @property
    def last_reset(self) -> datetime | None:
        """Daily counters start again at local midnight."""
        return dt_util.start_of_local_day() if self.entity_description.state_class is SensorStateClass.TOTAL else None

    @property
    def extra_state_attributes(self) -> dict | None:
        return self.entity_description.attrs_fn(self.cam)
