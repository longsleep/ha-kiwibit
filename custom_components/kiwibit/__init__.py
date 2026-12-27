"""Kiwibit cloud cameras and doorbells, with native WebRTC live view."""

from __future__ import annotations

from datetime import datetime, timedelta
import json
from pathlib import Path

from homeassistant.components.frontend import add_extra_js_url
from homeassistant.components.http import StaticPathConfig
from homeassistant.const import CONF_EMAIL, CONF_PASSWORD, EVENT_HOMEASSISTANT_STOP, Platform
from homeassistant.core import Event, HomeAssistant, callback
from homeassistant.helpers import config_validation as cv
from homeassistant.helpers.aiohttp_client import async_get_clientsession
from homeassistant.helpers.event import async_track_time_interval
from homeassistant.helpers.typing import ConfigType

from . import cache
from .api import KiwibitApi
from .archive import KiwibitArchive, archive_store
from .clip_view import KiwibitArchiveView, KiwibitBirdView, KiwibitClipView
from .const import (
    CONF_COUNTRY,
    CONF_LANGUAGE,
    CONF_REGION,
    CONF_MAX_GB,
    CONF_RETENTION_DAYS,
    DEFAULT_COUNTRY,
    DEFAULT_LANGUAGE,
    DEFAULT_REGION,
    DEFAULT_MAX_GB,
    DEFAULT_RETENTION_DAYS,
    DOMAIN,
    recorded_types,
)
from .coordinator import KiwibitConfigEntry, KiwibitCoordinator, battery_store
from .relay import RELAY_KEY, KiwibitRelay, KiwibitWhepView
from .share import KiwibitShareView
from .websocket import async_setup_websocket

CONFIG_SCHEMA = cv.config_entry_only_config_schema(DOMAIN)

CARD_DIR_URL = "/kiwibit_static"
# The version in the URL makes browsers fetch the card again after an update.
_VERSION = json.loads((Path(__file__).parent / "manifest.json").read_text(encoding="utf-8"))["version"]
CARD_URLS = [f"{CARD_DIR_URL}/{name}.js?v={_VERSION}" for name in ("kiwibit-events-card", "kiwibit-live-card")]

PLATFORMS = [Platform.BINARY_SENSOR, Platform.CAMERA, Platform.EVENT, Platform.SENSOR]

# How often the age and size limits of the archive and the cache are applied, besides after each new file.
PRUNE_INTERVAL = timedelta(hours=1)


async def async_setup(hass: HomeAssistant, config: ConfigType) -> bool:
    """Set up what all accounts share. Runs once, before any config entry; those are set up concurrently."""
    hass.http.register_view(KiwibitClipView(hass))
    hass.http.register_view(KiwibitArchiveView(hass))
    hass.http.register_view(KiwibitBirdView(hass))
    hass.http.register_view(KiwibitShareView(hass))
    relay = KiwibitRelay(hass)
    hass.data[RELAY_KEY] = relay
    hass.http.register_view(KiwibitWhepView(hass, relay))

    async def _stop_relay(_event: Event) -> None:
        await relay.async_stop()

    hass.bus.async_listen_once(EVENT_HOMEASSISTANT_STOP, _stop_relay)
    async_setup_websocket(hass)

    async def _prune_cache(_now: datetime | None = None) -> None:
        await hass.async_add_executor_job(cache.prune, hass)

    await _prune_cache()
    async_track_time_interval(hass, _prune_cache, PRUNE_INTERVAL, cancel_on_shutdown=True)
    await hass.http.async_register_static_paths([
        StaticPathConfig(CARD_DIR_URL, str(Path(__file__).parent / "frontend"), cache_headers=False),
    ])
    # Always loaded (a few kB): the cards are then in "Add card" for whoever wants them.
    for url in CARD_URLS:
        add_extra_js_url(hass, url)
    return True


async def async_setup_entry(hass: HomeAssistant, entry: KiwibitConfigEntry) -> bool:
    """Set up Kiwibit from a config entry."""
    api = KiwibitApi(
        async_get_clientsession(hass),
        entry.data[CONF_EMAIL],
        entry.data[CONF_PASSWORD],
        entry.data.get(CONF_REGION, DEFAULT_REGION),
        entry.data.get(CONF_COUNTRY, DEFAULT_COUNTRY),
        entry.data.get(CONF_LANGUAGE, DEFAULT_LANGUAGE),
    )
    coordinator = KiwibitCoordinator(hass, entry, api)
    # Local copy of the recordings, kept as many days as the options say.
    archive = KiwibitArchive(
        hass, entry.entry_id, api.session,
        days=int(entry.options.get(CONF_RETENTION_DAYS, DEFAULT_RETENTION_DAYS)),
        max_gb=float(entry.options.get(CONF_MAX_GB, DEFAULT_MAX_GB)),
        types=recorded_types(entry.options),
    )
    await archive.async_load()
    coordinator.archive = archive  # before the first poll: its recordings count in the statistics
    await coordinator.async_config_entry_first_refresh()
    entry.runtime_data = coordinator
    archive.start(lambda coro, name: entry.async_create_background_task(hass, coro, name))

    @callback
    def _sync_archive() -> None:
        if coordinator.data:
            archive.async_sync([ev for cam in coordinator.data.values() for ev in cam.events])

    entry.async_on_unload(coordinator.async_add_listener(_sync_archive))
    _sync_archive()

    async def _options_updated(hass: HomeAssistant, entry: KiwibitConfigEntry) -> None:
        # The camera reads the options at every live; the archive is updated here.
        await archive.async_set_limits(
            days=int(entry.options.get(CONF_RETENTION_DAYS, DEFAULT_RETENTION_DAYS)),
            max_gb=float(entry.options.get(CONF_MAX_GB, DEFAULT_MAX_GB)),
            types=recorded_types(entry.options),
        )
        _sync_archive()

    entry.async_on_unload(entry.add_update_listener(_options_updated))
    entry.async_on_unload(async_track_time_interval(hass, archive.async_prune, PRUNE_INTERVAL))
    await hass.config_entries.async_forward_entry_setups(entry, PLATFORMS)

    return True


async def async_unload_entry(hass: HomeAssistant, entry: KiwibitConfigEntry) -> bool:
    """Unload a config entry."""
    if not await hass.config_entries.async_unload_platforms(entry, PLATFORMS):
        return False
    await entry.runtime_data.archive.async_stop()
    await entry.runtime_data.async_save_battery()
    if not hass.config_entries.async_loaded_entries(DOMAIN):  # this one no longer counts as loaded
        await hass.data[RELAY_KEY].async_stop()
    return True


async def async_remove_entry(hass: HomeAssistant, entry: KiwibitConfigEntry) -> None:
    """Forget the account. The recordings in <config>/kiwibit stay: only the user deletes those."""
    await battery_store(hass, entry.entry_id).async_remove()
    await archive_store(hass, entry.entry_id).async_remove()
    await hass.async_add_executor_job(cache.clear, hass)
