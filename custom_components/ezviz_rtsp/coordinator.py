"""Provides the ezviz DataUpdateCoordinator."""

import asyncio
import logging
from collections import OrderedDict
from collections.abc import Mapping
from datetime import timedelta
from typing import TYPE_CHECKING, Any, override

from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant, callback
from homeassistant.exceptions import ConfigEntryAuthFailed
from homeassistant.helpers.dispatcher import async_dispatcher_send
from homeassistant.helpers.update_coordinator import DataUpdateCoordinator, UpdateFailed

from .const import DOMAIN, SIGNAL_DOORBELL_EVENT, SIGNAL_PUSH_ALARM
from .push import parse_push_event
from .pyezvizapi.client import EzvizClient
from .pyezvizapi.exceptions import (
    EzvizAuthTokenExpired,
    EzvizAuthVerificationCode,
    HTTPError,
    InvalidURL,
    PyEzvizError,
)

if TYPE_CHECKING:
    from .live import LiveStream
    from .push import EzvizPushManager, PushDeviceStatus
    from .tokens import TokenStore

_LOGGER = logging.getLogger(__name__)
_MAX_SEEN_PUSH_IDS = 1024

type EzvizConfigEntry = ConfigEntry[EzvizDataUpdateCoordinator]


class EzvizDataUpdateCoordinator(DataUpdateCoordinator):
    """Class to manage fetching EZVIZ data."""

    def __init__(
        self,
        hass: HomeAssistant,
        entry: EzvizConfigEntry,
        *,
        api: EzvizClient,
        api_timeout: int,
    ) -> None:
        """Initialize global EZVIZ data updater."""
        self.ezviz_client = api
        self._api_timeout = api_timeout
        # Cloud live streams per serial, for cameras with no local RTSP.
        self.live_streams: dict[str, LiveStream] = {}
        # capture_picture throttle per serial: (when the last capture started,
        # its picture URL). Shared by the camera service, the Snapshot button
        # and the cards' automatic requests, so a press followed by a dashboard
        # opening does not wake the camera twice.
        self.snapshot_captures: dict[str, tuple[float | None, str | None]] = {}
        # Durable token store & channel-99 push manager attached during setup.
        self.token_store: TokenStore | None = None
        self.push_manager: EzvizPushManager | None = None
        self._seen_push_ids: OrderedDict[tuple[str, str], None] = OrderedDict()
        update_interval = timedelta(seconds=30)

        super().__init__(
            hass,
            _LOGGER,
            config_entry=entry,
            name=DOMAIN,
            update_interval=update_interval,
        )

    @override
    async def _async_update_data(self) -> dict:
        """Fetch data from EZVIZ."""
        try:
            async with asyncio.timeout(self._api_timeout):
                return await self.hass.async_add_executor_job(
                    self.ezviz_client.load_cameras
                )

        except (EzvizAuthTokenExpired, EzvizAuthVerificationCode) as error:
            raise ConfigEntryAuthFailed from error

        except (InvalidURL, HTTPError, PyEzvizError) as error:
            raise UpdateFailed(f"Invalid response from API: {error}") from error

        except TimeoutError as error:
            # asyncio.timeout raises a bare TimeoutError; without this it reaches
            # DataUpdateCoordinator as an unexpected error and logs a traceback
            # every interval instead of a clean "update failed".
            raise UpdateFailed(f"The EZVIZ API did not answer in time: {error}") from error

    @callback
    def async_merge_push_event(
        self, serial: str, event: Mapping[str, Any]
    ) -> None:
        """Merge an instant MQTT push payload into coordinator state and notify entities."""
        if not self.data or serial not in self.data:
            return

        alarm = parse_push_event(serial, event)
        if alarm is None:
            return

        if alarm.event_id is not None:
            dedupe_key = (serial, alarm.event_id)
            if dedupe_key in self._seen_push_ids:
                return
            self._seen_push_ids[dedupe_key] = None
            while len(self._seen_push_ids) > _MAX_SEEN_PUSH_IDS:
                self._seen_push_ids.popitem(last=False)

        changes: dict[str, Any] = {}
        if alarm.event_type != "leave_message":
            if alarm.code is not None:
                changes["last_alarm_type_code"] = alarm.code
            if alarm.name is not None:
                changes["last_alarm_type_name"] = alarm.name
            if alarm.time is not None:
                changes["last_alarm_time"] = alarm.time
            if alarm.image is not None:
                changes["last_alarm_pic"] = alarm.image
            if alarm.is_motion:
                changes["Motion_Trigger"] = True

        current = self.data[serial]
        if changes and any(current.get(key) != val for key, val in changes.items()):
            snapshot = dict(self.data)
            updated = dict(current)
            updated.update(changes)
            snapshot[serial] = updated
            # Push is a partial observation: keep last_update_success and the
            # polling schedule untouched while notifying listening entities.
            self.data = snapshot
            self.async_update_listeners()

        async_dispatcher_send(self.hass, SIGNAL_PUSH_ALARM.format(serial), alarm)
        if alarm.event_type == "ring":
            async_dispatcher_send(
                self.hass, SIGNAL_DOORBELL_EVENT.format(serial), alarm
            )

    @callback
    def async_merge_device_status(self, status: PushDeviceStatus) -> None:
        """Merge a normalized devStatus switch/defence push into coordinator state."""
        if not self.data or status.serial not in self.data:
            return

        current = self.data[status.serial]
        updated: dict[str, Any] | None = None

        if status.switch_id is not None and status.switch_enabled is not None:
            switches = current.get("switches")
            if (
                isinstance(switches, dict)
                and status.switch_id in switches
                and switches[status.switch_id] != status.switch_enabled
            ):
                updated = dict(current)
                updated["switches"] = {**switches, status.switch_id: status.switch_enabled}

        if (
            status.defence_enabled is not None
            and "alarm_notify" in current
            and current.get("alarm_notify") != status.defence_enabled
        ):
            if updated is None:
                updated = dict(current)
            updated["alarm_notify"] = status.defence_enabled

        if updated is None:
            return

        snapshot = dict(self.data)
        snapshot[status.serial] = updated
        self.data = snapshot
        self.async_update_listeners()
