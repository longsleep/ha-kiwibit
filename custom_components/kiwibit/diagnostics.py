"""Diagnostics: raw cloud payloads (redacted) to learn each model's fields."""

from __future__ import annotations

from typing import Any

from homeassistant.components.diagnostics import async_redact_data
from homeassistant.const import CONF_EMAIL, CONF_PASSWORD
from homeassistant.core import HomeAssistant

from .cloud_fields import PRIVATE
from .coordinator import KiwibitConfigEntry

TO_REDACT = PRIVATE | {
    CONF_EMAIL, CONF_PASSWORD, "token", "accessToken", "credential", "sign", "linkToken",
    "macAddress", "ip", "networkName", "adminName", "userId", "imageUrl", "videoUrl",
    "keyShotUrl", "keyshot", "keyshots", "birdImageUrl", "url", "shareUserIds", "lastPushImageUrl", "latitude", "longitude", "adminEmail", "homeName", "userName", "email", "adminId", "customerId", "serialNumber", "userSn", "deviceName", "locationName",
}


async def async_get_config_entry_diagnostics(hass: HomeAssistant, entry: KiwibitConfigEntry) -> dict[str, Any]:
    return {
        "entry": async_redact_data(dict(entry.data), TO_REDACT),
        "raw": async_redact_data(entry.runtime_data.raw, TO_REDACT),
    }
