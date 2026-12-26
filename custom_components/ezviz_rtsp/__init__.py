"""Support for EZVIZ camera."""

import asyncio
import hashlib
import logging
from pathlib import Path

from homeassistant.components.frontend import add_extra_js_url
from homeassistant.components.http.server import StaticPathConfig
from homeassistant.components.sensor import DOMAIN as SENSOR_DOMAIN
from homeassistant.const import CONF_TIMEOUT, CONF_TYPE, Platform
from homeassistant.core import HomeAssistant
from homeassistant.exceptions import ConfigEntryAuthFailed, ConfigEntryNotReady
from homeassistant.helpers import device_registry as dr
from homeassistant.helpers import entity_registry as er
from homeassistant.helpers.device_registry import CONNECTION_NETWORK_MAC
from homeassistant.loader import async_get_integration

from .const import (
    ATTR_TYPE_CAMERA,
    ATTR_TYPE_CLOUD,
    CARD_FILENAME,
    CARD_URL,
    CONF_FEATURE_CODE,
    CONF_FFMPEG_ARGUMENTS,
    CONF_SESSION_ID,
    DATA_CARD,
    DATA_CARD_LOCK,
    DATA_CARD_PATHS,
    DEFAULT_FFMPEG_ARGUMENTS,
    DEFAULT_TIMEOUT,
    DOMAIN,
    HLS_FILENAME,
    HLS_URL,
)
from .coordinator import EzvizConfigEntry, EzvizDataUpdateCoordinator
from .entity import normalize_mac
from .live import async_close_live_streams, async_setup_live_streams
from .picture import async_load_shapes
from .push import EzvizPushManager
from .pyezvizapi.client import EzvizClient
from .pyezvizapi.exceptions import (
    EzvizAuthTokenExpired,
    EzvizAuthVerificationCode,
    HTTPError,
    InvalidURL,
    PyEzvizError,
)
from .recordings import async_close_store, async_setup_recordings
from .tokens import TokenStore, has_push_login

_LOGGER = logging.getLogger(__name__)

PLATFORMS_BY_TYPE: dict[str, list] = {
    ATTR_TYPE_CAMERA: [],
    ATTR_TYPE_CLOUD: [
        Platform.ALARM_CONTROL_PANEL,
        Platform.BINARY_SENSOR,
        Platform.BUTTON,
        Platform.CAMERA,
        Platform.EVENT,
        Platform.IMAGE,
        Platform.LIGHT,
        Platform.NUMBER,
        Platform.SELECT,
        Platform.SENSOR,
        Platform.SIREN,
        Platform.SWITCH,
        Platform.UPDATE,
    ],
}


async def _async_register_card(hass: HomeAssistant) -> None:
    """Serve the Lovelace card and register its websocket command, once."""
    lock: asyncio.Lock = hass.data.setdefault(DATA_CARD_LOCK, asyncio.Lock())
    async with lock:
        if hass.data.get(DATA_CARD):
            return

        frontend = Path(__file__).parent / "frontend"
        card = frontend / CARD_FILENAME
        hls = frontend / HLS_FILENAME
        content = await hass.async_add_executor_job(card.read_bytes)
        if not hass.data.get(DATA_CARD_PATHS):
            # aiohttp refuses a route registered twice, so a retry after a later
            # failure must not add the static paths again.
            await hass.http.async_register_static_paths(
                [
                    StaticPathConfig(CARD_URL, str(card), True),
                    StaticPathConfig(HLS_URL, str(hls), True),
                ]
            )
            hass.data[DATA_CARD_PATHS] = True
        # The file is served with a long cache, so the URL carries a hash of its
        # content: any change to the card reaches browsers on the next page load.
        # The integration version rides along, so the card can print it in the
        # console and it can never drift from the manifest.
        integration = await async_get_integration(hass, DOMAIN)
        version = integration.version or "?"
        query = f"v={hashlib.sha256(content).hexdigest()[:12]}&version={version}"
        add_extra_js_url(hass, f"{CARD_URL}?{query}")

        from .websocket import async_register_commands

        async_register_commands(hass)
        # Only now that everything is in place: a failure above must let the next
        # setup try again, instead of leaving the card and its commands missing
        # for the rest of the run.
        hass.data[DATA_CARD] = True


def _async_repair_legacy_devices(
    hass: HomeAssistant, entry: EzvizConfigEntry, serials: set[str]
) -> None:
    """Undo devices merged by a malformed MAC address and drop the value.

    Until 2.2.1 every camera's ``deviceInfos.mac`` was added as a device
    connection unchecked. Home Assistant matches a device by its connections
    as well as identifiers and only ever adds connections, so cameras that
    reported the same junk MAC (every BC1C reports ``ffffffecffffff97f``) were
    merged into one device and never split again. Strip those invalid
    connections and, when they are what merged a device, keep one serial so
    this setup registers each camera as its own device. Devices merged by hand
    in the UI have no invalid MAC and are left alone.
    """
    registry = dr.async_get(hass)
    for device in dr.async_entries_for_config_entry(registry, entry.entry_id):
        invalid_macs = {
            connection
            for connection in device.connections
            if connection[0] == CONNECTION_NETWORK_MAC and normalize_mac(connection[1]) is None
        }
        valid_connections = device.connections - invalid_macs

        updates: dict[str, set[tuple[str, str]]] = {}
        if invalid_macs:
            updates["new_connections"] = valid_connections

        camera_identifiers = {
            identifier
            for identifier in device.identifiers
            if identifier[0] == DOMAIN and identifier[1] in serials
        }
        if invalid_macs and len(camera_identifiers) > 1:
            keep = min(camera_identifiers)
            dropped = sorted(identifier[1] for identifier in camera_identifiers - {keep})
            updates["new_identifiers"] = device.identifiers - (camera_identifiers - {keep})
            _LOGGER.warning(
                "Splitting %s into separate devices after an invalid MAC address"
                " merged them: %s",
                keep[1],
                ", ".join(dropped),
            )

        if updates:
            registry.async_update_device(device.id, **updates)


async def async_setup_entry(hass: HomeAssistant, entry: EzvizConfigEntry) -> bool:
    """Set up EZVIZ from a config entry."""
    sensor_type: str = entry.data[CONF_TYPE]
    ezviz_client = None

    if not entry.options:
        options = {
            CONF_FFMPEG_ARGUMENTS: DEFAULT_FFMPEG_ARGUMENTS,
            CONF_TIMEOUT: DEFAULT_TIMEOUT,
        }

        hass.config_entries.async_update_entry(entry, options=options)

    # Initialize EZVIZ cloud entities
    loaded_token: dict | None = None
    if PLATFORMS_BY_TYPE[sensor_type]:
        token_store = TokenStore(hass, entry)
        loaded_token = await token_store.async_load_or_migrate()

        # Initiate reauth config flow if account token is not present.
        if not loaded_token.get(CONF_SESSION_ID):
            await token_store.async_close()
            raise ConfigEntryAuthFailed

        ezviz_client = EzvizClient(
            token=loaded_token,
            timeout=entry.options.get(CONF_TIMEOUT, DEFAULT_TIMEOUT),
            on_token_updated=token_store.save_from_worker,
            feature_code=loaded_token.get(CONF_FEATURE_CODE),
        )

        # Skip an immediate refresh right after a fresh channel-99 login/reauth:
        # enable_channel99() just minted the session and fetched service_urls,
        # and back-to-back login -> refresh -> /v3/push/token can trigger a
        # transient registration rejection on EZVIZ's servers.
        fresh_channel99 = (
            token_store.migrated_fresh_token
            and has_push_login(loaded_token)
            and bool(loaded_token.get("service_urls"))
        )

        if not fresh_channel99:
            try:
                await hass.async_add_executor_job(ezviz_client.login)

            except (EzvizAuthTokenExpired, EzvizAuthVerificationCode) as error:
                await token_store.async_close()
                if hasattr(ezviz_client, "close_session"):
                    await hass.async_add_executor_job(ezviz_client.close_session)
                raise ConfigEntryAuthFailed from error

            except (InvalidURL, HTTPError, PyEzvizError) as error:
                await token_store.async_close()
                if hasattr(ezviz_client, "close_session"):
                    await hass.async_add_executor_job(ezviz_client.close_session)
                _LOGGER.error("Unable to connect to Ezviz service: %s", str(error))
                raise ConfigEntryNotReady from error

        coordinator = EzvizDataUpdateCoordinator(
            hass,
            entry,
            api=ezviz_client,
            api_timeout=entry.options.get(CONF_TIMEOUT, DEFAULT_TIMEOUT),
        )
        coordinator.token_store = token_store

        try:
            await coordinator.async_config_entry_first_refresh()
        except Exception:
            await token_store.async_close()
            if hasattr(ezviz_client, "close_session"):
                await hass.async_add_executor_job(ezviz_client.close_session)
            raise

        entry.runtime_data = coordinator
        # Undo the devices an invalid MAC merged before it was validated, so the
        # platforms below register each camera as its own device.
        _async_repair_legacy_devices(hass, entry, set(coordinator.data or {}))
        # One cloud live stream per camera, for cameras that expose no local RTSP.
        async_setup_live_streams(hass, entry, coordinator)
        # Ship the card that plays those streams.
        await _async_register_card(hass)
        # Sweep the downloaded clips now, and once a day while we run.
        await async_setup_recordings(hass)
        # Remember each camera's picture shape, so the card can size its box
        # before the picture loads.
        await async_load_shapes(hass)

    # Check EZVIZ cloud account entity is present, reload
    # cloud account entities for camera entity change
    # to take effect.
    # Cameras are accessed via local RTSP stream with unique credentials per camera.
    # Separate camera entities allow for credential changes per camera.
    if sensor_type == ATTR_TYPE_CAMERA:
        for item in hass.config_entries.async_loaded_entries(domain=DOMAIN):
            if item.data.get(CONF_TYPE) == ATTR_TYPE_CLOUD:
                _LOGGER.debug("Reload Ezviz main account with camera entry")
                await hass.config_entries.async_reload(item.entry_id)
        return True

    await hass.config_entries.async_forward_entry_setups(
        entry, PLATFORMS_BY_TYPE[sensor_type]
    )

    if sensor_type == ATTR_TYPE_CLOUD:
        # Start instant push after platforms and devices are registered so
        # incoming events immediately resolve device_id and update entities.
        push_manager = EzvizPushManager(hass, entry, entry.runtime_data)
        entry.runtime_data.push_manager = push_manager
        push_manager.async_start(token=loaded_token)

    # Remove any existing last_alarm_pic sensor entities that were migrated away.
    if sensor_type == ATTR_TYPE_CLOUD:
        entity_registry = er.async_get(hass)
        entries = er.async_entries_for_config_entry(entity_registry, entry.entry_id)
        for entity_entry in entries:
            unique_id = entity_entry.unique_id
            if (
                entity_entry.domain == SENSOR_DOMAIN
                and unique_id is not None
                and unique_id.endswith(".last_alarm_pic")
            ):
                entity_registry.async_remove(entity_entry.entity_id)
                _LOGGER.debug(
                    "Removed legacy last_alarm_pic sensor entity: %s",
                    entity_entry.entity_id,
                )

    return True


async def async_unload_entry(hass: HomeAssistant, entry: EzvizConfigEntry) -> bool:
    """Unload a config entry."""
    sensor_type = entry.data[CONF_TYPE]

    if sensor_type == ATTR_TYPE_CLOUD:
        if entry.runtime_data.push_manager is not None:
            await entry.runtime_data.push_manager.async_stop()
        await async_close_live_streams(entry.runtime_data)

    unloaded = await hass.config_entries.async_unload_platforms(
        entry, PLATFORMS_BY_TYPE[sensor_type]
    )
    if unloaded and sensor_type == ATTR_TYPE_CLOUD:
        if entry.runtime_data.token_store is not None:
            await entry.runtime_data.token_store.async_close()
        if hasattr(entry.runtime_data.ezviz_client, "close_session"):
            await hass.async_add_executor_job(
                entry.runtime_data.ezviz_client.close_session
            )
    if unloaded and sensor_type == ATTR_TYPE_CLOUD and not any(
        other.entry_id != entry.entry_id and other.data.get(CONF_TYPE) == ATTR_TYPE_CLOUD
        for other in hass.config_entries.async_loaded_entries(DOMAIN)
    ):
        # The last account is going: forget the day lists. Downloaded clips stay
        # in the media folder until their retention sweeps them.
        await async_close_store(hass)
    return unloaded


async def async_remove_entry(hass: HomeAssistant, entry: EzvizConfigEntry) -> None:
    """Clean up durable private token storage when a cloud account is removed."""
    if entry.data.get(CONF_TYPE) == ATTR_TYPE_CLOUD:
        await TokenStore(hass, entry).async_remove()
