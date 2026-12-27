"""Websocket API for the events card: recordings with photo and video URLs."""

from __future__ import annotations

import base64
import binascii
import time
from typing import Any

import voluptuous as vol

from homeassistant.auth.permissions.const import POLICY_CONTROL
from homeassistant.components import websocket_api
from homeassistant.components.http.auth import async_sign_path
from homeassistant.core import HomeAssistant, callback
from homeassistant.helpers import entity_registry as er
from homeassistant.util import dt as dt_util

from .access import may_see
from .clips import SIGN_TTL, async_list_clips
from .const import DOMAIN
from .share import ShareError, async_prepare, share_name, share_url


@callback
def async_setup_websocket(hass: HomeAssistant) -> None:
    websocket_api.async_register_command(hass, ws_events)
    websocket_api.async_register_command(hass, ws_live_still)
    websocket_api.async_register_command(hass, ws_lock)
    websocket_api.async_register_command(hass, ws_share)


@websocket_api.websocket_command({
    vol.Required("type"): f"{DOMAIN}/lock",
    vol.Required("id"): int,
    vol.Required("clip"): str,
    vol.Required("locked"): bool,
})
@websocket_api.require_admin
@websocket_api.async_response
async def ws_lock(hass: HomeAssistant, connection: websocket_api.ActiveConnection, msg: dict[str, Any]) -> None:
    """Protect a local recording from the automatic cleanup, or release it."""
    for entry in hass.config_entries.async_loaded_entries(DOMAIN):
        if await entry.runtime_data.archive.async_set_locked(msg["clip"], msg["locked"]):
            connection.send_result(msg["id"])
            return
    connection.send_error(msg["id"], websocket_api.ERR_NOT_FOUND, "recording not in the local archive")


@websocket_api.websocket_command({
    vol.Required("type"): f"{DOMAIN}/share",
    vol.Required("id"): int,
    vol.Required("clip"): str,
    vol.Optional("language"): str,
})
@websocket_api.async_response
async def ws_share(hass: HomeAssistant, connection: websocket_api.ActiveConnection, msg: dict[str, Any]) -> None:
    """Prepare a small copy of a local recording and return where to download it."""
    for entry in hass.config_entries.async_loaded_entries(DOMAIN):
        archive = entry.runtime_data.archive
        if archive is None or not (clip := archive.clips.get(msg["clip"])):
            continue
        if not may_see(hass, connection.user, clip.serial):
            connection.send_error(msg["id"], websocket_api.ERR_UNAUTHORIZED, "no access to this camera")
            return
        try:
            path = await async_prepare(hass, archive, clip)
        except ShareError as err:
            connection.send_error(msg["id"], websocket_api.ERR_HOME_ASSISTANT_ERROR, str(err))
            return
        name = share_name(clip, msg.get("language") or hass.config.language)
        size = await hass.async_add_executor_job(lambda: path.stat().st_size)
        connection.send_result(msg["id"], {
            "url": async_sign_path(hass, share_url(entry.entry_id, clip.trace_id, name), SIGN_TTL),
            "name": name, "size": size,
        })
        return
    connection.send_error(msg["id"], websocket_api.ERR_NOT_FOUND, "recording not in the local archive")


MAX_STILL_BYTES = 1_500_000


@websocket_api.websocket_command({
    vol.Required("type"): f"{DOMAIN}/live_still",
    vol.Required("entity_id"): str,
    vol.Required("image"): vol.All(str, vol.Length(max=MAX_STILL_BYTES * 4 // 3 + 4)),
})
@callback
def ws_live_still(hass: HomeAssistant, connection: websocket_api.ActiveConnection, msg: dict[str, Any]) -> None:
    """Keep a frame of the live view as the newest still image (the cloud only has images of recordings)."""
    ent = er.async_get(hass).async_get(msg["entity_id"])
    entry = hass.config_entries.async_get_entry(ent.config_entry_id) if ent and ent.config_entry_id else None
    if ent is None or ent.platform != DOMAIN or ent.domain != "camera" or entry not in hass.config_entries.async_loaded_entries(DOMAIN):
        connection.send_error(msg["id"], websocket_api.ERR_NOT_FOUND, "not a Kiwibit camera")
        return
    if not connection.user.permissions.check_entity(msg["entity_id"], POLICY_CONTROL):
        connection.send_error(msg["id"], websocket_api.ERR_UNAUTHORIZED, "no access to this camera")
        return
    try:
        image = base64.b64decode(msg["image"], validate=True)
    except (binascii.Error, ValueError):
        image = b""
    cam = entry.runtime_data.data.get(ent.unique_id.removesuffix("_camera"))
    if not image.startswith(b"\xff\xd8\xff") or cam is None:
        connection.send_error(msg["id"], websocket_api.ERR_INVALID_FORMAT, "a JPEG image is required")
        return
    cam.live_still = (image, time.time())
    entry.runtime_data.async_update_listeners()
    connection.send_result(msg["id"])


@websocket_api.websocket_command({
    vol.Required("type"): f"{DOMAIN}/events",
    vol.Optional("serial"): str,
    vol.Optional("limit", default=40): vol.All(int, vol.Range(min=1, max=500)),
    # Filters, all in Unix seconds: [start, end) for the calendar, before for "load more".
    vol.Optional("start"): vol.Coerce(float),
    vol.Optional("end"): vol.Coerce(float),
    vol.Optional("before"): vol.Coerce(float),
    vol.Optional("kinds"): [str],
    vol.Optional("language"): str,
})
@websocket_api.async_response
async def ws_events(hass: HomeAssistant, connection: websocket_api.ActiveConnection, msg: dict[str, Any]) -> None:
    """Recordings of one camera (or of all cameras), newest first."""
    start, end, before = msg.get("start"), msg.get("end"), msg.get("before")
    kinds = set(msg["kinds"]) if msg.get("kinds") else None
    # The user's language when set in their profile, else the server's.
    language = msg.get("language") or hass.config.language
    items: list[dict] = []
    for entry in hass.config_entries.async_loaded_entries(DOMAIN):
        coord = entry.runtime_data
        for serial, cam in (coord.data or {}).items():
            if (msg.get("serial") and msg["serial"] != serial) or not may_see(hass, connection.user, serial):
                continue
            for clip in await async_list_clips(hass, coord, entry.entry_id, serial):
                if (start is not None and clip.ts < start) or (end is not None and clip.ts >= end):
                    continue
                if (before is not None and clip.ts >= before) or (kinds and clip.kind not in kinds):
                    continue
                items.append({
                    "id": clip.id,
                    "camera": cam.device.get("deviceName") or serial,
                    "time": dt_util.utc_from_timestamp(clip.ts).isoformat() if clip.ts else None,
                    "ts": clip.ts,
                    "kind": clip.kind,
                    "label": clip.label(language),
                    "species": clip.species,
                    "duration": clip.duration,
                    "archived": clip.archived,
                    "locked": clip.locked,
                    "thumbnail": clip.thumbnail,
                    "video": async_sign_path(hass, clip.video_path, SIGN_TTL) if clip.video_path else None,
                })
    items.sort(key=lambda i: i["ts"], reverse=True)
    connection.send_result(msg["id"], items[: msg["limit"]])
