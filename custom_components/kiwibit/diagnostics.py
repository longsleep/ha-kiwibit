"""Diagnostics: raw cloud payloads (redacted) to learn each model's fields."""

from __future__ import annotations

import json
import re
from typing import Any

from homeassistant.components.diagnostics import REDACTED
from homeassistant.const import CONF_EMAIL, CONF_PASSWORD
from homeassistant.core import HomeAssistant

from .cloud_fields import EMAIL, MAC, PRIVATE, is_private
from .coordinator import KiwibitConfigEntry
from .transcode import redact

TO_REDACT = PRIVATE | {
    CONF_EMAIL, CONF_PASSWORD, "token", "accessToken", "credential", "sign", "linkToken", "macAddress", "ip",
    "imageUrl", "videoUrl", "keyShotUrl", "keyshot", "keyshots", "birdImageUrl", "url", "lastPushImageUrl",
    "shareUserIds", "latitude", "longitude", "deviceName", "location", "locationName", "home",
}
_LOCAL_IP = re.compile(r"\b(?:10|192\.168|172\.(?:1[6-9]|2\d|3[01]))(?:\.\d{1,3}){2,3}\b")


def _text(text: str) -> str:
    """Text without links and addresses; JSON inside a text is cleaned like the rest."""
    if text[:1] in ("{", "["):
        try:
            return json.dumps(clean(json.loads(text)), ensure_ascii=False)
        except ValueError:
            pass
    for pattern in (EMAIL, MAC, _LOCAL_IP):
        text = pattern.sub(REDACTED, text)
    return redact(text)


def clean(data: Any, path: str = "") -> Any:
    """The data without what is private by its name, its place or its value."""
    if isinstance(data, dict):
        out = {}
        for key, value in data.items():
            where = f"{path}.{key}" if path else str(key)
            # Texts and lists are judged by their name here; what is inside them is cleaned below.
            known = None if isinstance(value, (str, list)) else value
            hide = key in TO_REDACT or (not isinstance(value, dict) and is_private(where, known))
            out[key] = REDACTED if hide and value not in (None, "") else clean(value, where)
        return out
    if isinstance(data, list):
        return [clean(item, path) for item in data]
    return _text(data) if isinstance(data, str) else data


async def async_get_config_entry_diagnostics(hass: HomeAssistant, entry: KiwibitConfigEntry) -> dict[str, Any]:
    return {"entry": clean(dict(entry.data)), "raw": clean(entry.runtime_data.raw)}
