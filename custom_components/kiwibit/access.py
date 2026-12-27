"""Who may see the recordings of a camera: whoever may see its camera entity."""

from __future__ import annotations

from aiohttp import web

from homeassistant.auth.models import User
from homeassistant.auth.permissions.const import POLICY_READ
from homeassistant.components.http import KEY_HASS_USER
from homeassistant.core import HomeAssistant, callback
from homeassistant.helpers import entity_registry as er

from .const import DOMAIN


@callback
def may_see(hass: HomeAssistant, user: User, serial: str | None) -> bool:
    entity_id = er.async_get(hass).async_get_entity_id("camera", DOMAIN, f"{serial}_camera")
    if entity_id is None:  # a camera that is gone
        return user.is_admin
    return user.permissions.check_entity(entity_id, POLICY_READ)


@callback
def check_request(hass: HomeAssistant, request: web.Request, serial: str | None) -> None:
    if not may_see(hass, request[KEY_HASS_USER], serial):
        raise web.HTTPForbidden
