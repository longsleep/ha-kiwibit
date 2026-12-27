"""Everything else the cloud says about a camera, as diagnostic entities.

The fields differ by model, so the entities are made from the data instead of a fixed list. Fields that are empty
and the many "is supported" flags are created disabled: they can be switched on one by one in the device page.
"""

from __future__ import annotations

from collections.abc import Callable, Iterator
from dataclasses import dataclass
from datetime import UTC, datetime
import json
import re
from typing import Any

from homeassistant.components.binary_sensor import BinarySensorEntity
from homeassistant.components.sensor import SensorDeviceClass, SensorEntity
from homeassistant.const import EntityCategory
from homeassistant.core import callback

from .coordinator import CameraData, KiwibitConfigEntry, ts_seconds
from .entity import KiwibitEntity

# Account data of the owner, and ids that say nothing about the camera. Never shown, at any depth.
PRIVATE = {
    "adminEmail", "adminId", "adminName", "adminPhone", "userId", "customerId", "homeId", "homeName", "locationId",
    "userName", "nickName", "networkName", "serialNumber", "userSn",
}
# The fields differ by model: names and values that give away private data in fields nobody has seen yet.
PRIVATE_PARENTS = {"owner", "admin", "user", "account"}
PRIVATE_WORDS = {
    "email", "mail", "phone", "password", "token", "secret", "credential", "ssid", "ip", "mac", "address",
    "latitude", "longitude",
}
EMAIL = re.compile(r"[\w.+-]+@[\w-]+\.[\w.-]+")
MAC = re.compile(r"\b(?:[0-9a-f]{2}[:-]){5}[0-9a-f]{2}\b", re.IGNORECASE)
# Already a sensor of its own, or part of the device entry.
COVERED = {
    "batteryLevel", "isCharging", "awake", "online", "signalStrength", "ip", "networkName", "firmwareId",
    "wifiChannel", "ambientLux", "sdCard.free", "sdCard.used", "sdCard.serialNumber", "macAddress", "serialNumber",
    "userSn", "deviceName", "displayModelNo", "modelNo",
}
# Created disabled even when filled: fixed properties of the model.
QUIET_PREFIXES = ("deviceModel.", "aiBirdDevice.")
QUIET = {"icon", "smallIcon", "displayGitSha", "modelCategory", "subDeviceList", "libraryCountList", "sdCard.formatStatus"}

# Fields with a name in translations/*.json; the others are shown with the cloud's own name.
NAMED = {
    "pir_switch", "pir_sensitivity", "pir_record_time", "pir_cooldown_switch", "pir_cooldown_time",
    "timed_dormancy_switch", "video_resolution", "video_flip_switch", "video_anti_flicker_switch",
    "video_anti_flicker_frequency", "live_stream_codec", "location", "home", "time_zone", "motion_alert_switch",
    "rec_lamp_switch", "night_vision_switch", "night_vision_mode", "night_vision_sensitivity", "alarm_duration",
    "alarm_volume", "voice_language", "voice_volume", "live_audio_switch", "recording_audio_switch", "power_source",
    "charge_auto_power_on_switch", "charge_auto_power_on_capacity", "sd_card_pir_record_time",
    "sd_card_cooldown_switch", "sd_card_video_modes", "sd_card_cooldown_seconds", "video12_hour_switch",
    "ota_auto_upgrade", "wifi_power_mode", "push_switch", "message_merge_switch", "enable_all_record_motions_in_dark",
    "off_zone_recording_switch", "detect_bird_ai", "critical_alerts", "detect_nuisance_animal_ai",
    "nuisance_animal_alarm_switch", "nuisance_animal_alarm_duration", "time_watermark_switch", "logo_watermark_switch",
    "pir_recording_image_quality", "overall_light_intensity", "activated_time", "newest_firmware_id", "mcu_number",
    "charging_mode", "sd_card_total", "wifi_power_level", "signal_level", "role_name", "codec", "rec_resolution",
    "solar_in_present", "solar_out_present", "is_solar", "visit_count", "species_count", "offline_time",
}


def slug(path: str) -> str:
    """pirCooldownTime -> pir_cooldown_time, sdCard.total -> sd_card_total."""
    text = re.sub(r"(?<=[a-z0-9])(?=[A-Z])", "_", path.replace(".", "_"))
    return re.sub(r"[^a-z0-9]+", "_", text.lower()).strip("_")


def is_private(path: str, value: Any) -> bool:
    """Whether a plain value of the cloud data belongs to the owner or the network rather than to the camera."""
    *parents, name = path.split(".")
    if name in PRIVATE or PRIVATE.intersection(parents) or PRIVATE_PARENTS.intersection(parents):
        return True
    if isinstance(value, bool) or value in (0, 1):  # a switch or a "supports e-mail" flag
        return False
    if PRIVATE_WORDS.intersection(slug(name).split("_")):
        return True
    if not isinstance(value, str):
        return False
    if value[:1] in ("{", "["):  # JSON as text would be shown whole
        try:
            return _holds_private(json.loads(value), name)
        except ValueError:
            pass
    return bool(EMAIL.search(value) or MAC.search(value))


def _holds_private(data: Any, path: str) -> bool:
    if isinstance(data, dict):
        return any(_holds_private(value, f"{path}.{key}") for key, value in data.items())
    if isinstance(data, list):
        return any(_holds_private(value, path) for value in data)
    return is_private(path, data)


def flatten(data: Any, path: str = "") -> Iterator[tuple[str, Any]]:
    """(path, plain value) of nested cloud data; lists become text or, for objects, their number."""
    if isinstance(data, dict):
        for key, value in data.items():
            yield from flatten(value, f"{path}.{key}" if path else str(key))
    elif isinstance(data, list):
        yield path, len(data) if data and isinstance(data[0], dict) else ", ".join(map(str, data))
    else:
        yield path, data


def cloud_values(cam: CameraData) -> dict[tuple[str, str], Any]:
    """(source, path) -> value for every field that has no sensor of its own."""
    device = {k: v for k, v in cam.device.items() if k != "deviceSupport"}
    # supportJson repeats the flags next to it.
    support = {k: v for k, v in (cam.device.get("deviceSupport") or {}).items() if k != "supportJson"}
    out: dict[tuple[str, str], Any] = {}
    for source, data in (("device", device), ("setting", cam.settings), ("support", support), ("birds", cam.bird_summary)):
        for path, value in flatten(data):
            if path in COVERED or is_private(path, value):
                continue
            out[source, path] = value
    return out


def is_time(path: str, value: Any) -> bool:
    return path.endswith("Time") and isinstance(value, (int, float)) and value > 1e9


def enabled(source: str, path: str, value: Any) -> bool:
    return value not in (None, "") and source != "support" and path not in QUIET and not path.startswith(QUIET_PREFIXES)


@dataclass(frozen=True)
class Field:
    source: str
    path: str


class CloudFieldEntity(KiwibitEntity):
    """One field of the cloud data."""

    _attr_entity_category = EntityCategory.DIAGNOSTIC

    def __init__(self, coordinator, serial: str, field: Field, value: Any) -> None:  # noqa: ANN001
        super().__init__(coordinator, serial, f"cloud_{field.source}_{field.path}")
        self._field = field
        self._attr_entity_registry_enabled_default = enabled(field.source, field.path, value)
        key = slug(field.path)
        if key in NAMED:
            self._attr_translation_key = key
        else:
            self._attr_name = key.replace("_", " ").capitalize()

    @property
    def _value(self) -> Any:
        return cloud_values(self.cam).get((self._field.source, self._field.path))


class CloudFieldSensor(CloudFieldEntity, SensorEntity):
    def __init__(self, coordinator, serial: str, field: Field, value: Any) -> None:  # noqa: ANN001
        super().__init__(coordinator, serial, field, value)
        if is_time(field.path, value):
            self._attr_device_class = SensorDeviceClass.TIMESTAMP

    @property
    def native_value(self) -> Any:
        value = self._value
        if self.device_class is SensorDeviceClass.TIMESTAMP:
            seconds = ts_seconds(value)
            return datetime.fromtimestamp(seconds, UTC) if seconds else None
        if value in (None, ""):
            return None
        return value if isinstance(value, (int, float)) and not isinstance(value, bool) else str(value)[:255]


class CloudFieldBinarySensor(CloudFieldEntity, BinarySensorEntity):
    @property
    def is_on(self) -> bool | None:
        value = self._value
        return None if value is None else bool(value)


@callback
def async_add_cloud_fields(entry: KiwibitConfigEntry, async_add_entities: Callable, *, binary: bool) -> None:
    """Create the entities now, and later for fields that turn up afterwards."""
    coordinator = entry.runtime_data
    known: set[tuple[str, Field]] = set()
    cls = CloudFieldBinarySensor if binary else CloudFieldSensor

    @callback
    def add_new() -> None:
        new = []
        for serial, cam in (coordinator.data or {}).items():
            for (source, path), value in cloud_values(cam).items():
                field = Field(source, path)
                if isinstance(value, bool) is binary and (serial, field) not in known:
                    known.add((serial, field))
                    new.append(cls(coordinator, serial, field, value))
        if new:
            async_add_entities(new)

    add_new()
    entry.async_on_unload(coordinator.async_add_listener(add_new))
