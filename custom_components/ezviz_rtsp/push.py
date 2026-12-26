"""Instant push notifications over EZVIZ's channel-99 MQTT connection."""

from __future__ import annotations

import asyncio
import contextlib
import logging
import re
import threading
from collections.abc import Mapping
from copy import deepcopy
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any, Literal

from homeassistant.core import HomeAssistant
from homeassistant.helpers import device_registry as dr

from .const import DOMAIN, EVENT_PUSH
from .pyezvizapi.devices.intercom_events import (
    intercom_event_type,
    normalize_intercom_call,
)
from .pyezvizapi.exceptions import (
    EzvizAuthTokenExpired,
    EzvizAuthVerificationCode,
    EzvizPushFatalError,
    EzvizTokenPersistenceError,
)
from .pyezvizapi.push.longlink.codec import AuthenticationRejected
from .pyezvizapi.push.mqtt import MQTTClient
from .pyezvizapi.push.notifications import (
    normalize_defence_setting_event,
    normalize_lock_status_event,
    normalize_switch_status_event,
)
from .tokens import has_push_login

if TYPE_CHECKING:
    from .coordinator import EzvizConfigEntry, EzvizDataUpdateCoordinator

_LOGGER = logging.getLogger(__name__)

PUSH_RETRY_SECONDS = 300
PUSH_REGISTRATION_RETRY_SECONDS = 15
PUSH_HEALTH_SECONDS = 5
PUSH_STOP_TIMEOUT_SECONDS = 5

_AUTH_FATAL_MESSAGES = frozenset(
    {
        "Channel-99 session expired; reauthentication required",
        "Channel-99 refresh rejected; reauthentication required",
        "Channel-99 session rejected after refresh; reauthentication required",
    }
)
_REGISTRATION_RETRYABLE_MESSAGES = frozenset(
    {
        "Channel-99 registration rejected",
        "Invalid channel-99 registration response",
    }
)

type PushEventType = Literal["alarm", "ring", "lock_unlocked", "leave_message"]

_ASCII_UINT_RE = re.compile(r"[0-9]{1,10}")


@dataclass(frozen=True, slots=True)
class PushAlarm:
    """Normalized push notification extracted from an EZVIZ MQTT payload."""

    serial: str
    event_type: PushEventType
    code: str | None = None
    name: str | None = None
    time: str | None = None
    image: str | None = None
    channel: int | None = None
    event_id: str | None = None
    is_motion: bool = False
    leave_length: int | None = None
    calling_type: int | None = None
    calling_status: int | None = None

    def as_event_attributes(self) -> dict[str, Any]:
        """Return non-empty attributes for HA EventEntity."""
        attrs: dict[str, Any] = {}
        if self.code is not None:
            attrs["code"] = self.code
        if self.name is not None:
            attrs["name"] = self.name
        if self.time is not None:
            attrs["time"] = self.time
        if self.image is not None:
            attrs["image"] = self.image
        if self.channel is not None:
            attrs["channel"] = self.channel
        if self.event_id is not None:
            attrs["event_id"] = self.event_id
        if self.leave_length is not None:
            attrs["leave_length"] = self.leave_length
        if self.calling_type is not None:
            attrs["calling_type"] = self.calling_type
        if self.calling_status is not None:
            attrs["calling_status"] = self.calling_status
        return attrs


@dataclass(frozen=True, slots=True)
class PushDeviceStatus:
    """Normalized device-status update extracted from a devStatus push."""

    serial: str
    switch_id: int | None = None
    switch_enabled: bool | None = None
    defence_enabled: bool | None = None
    lock_status: dict[str, int] | None = None


def _as_int(value: Any) -> int | None:
    """Parse a non-negative ASCII integer within 32-bit signed range."""
    if isinstance(value, bool):
        return None
    if isinstance(value, str):
        if not _ASCII_UINT_RE.fullmatch(value):
            return None
        value = int(value)
    if isinstance(value, int) and 0 <= value < 2**31:
        return value
    return None


def _non_empty_str(value: Any) -> str | None:
    if isinstance(value, str):
        text = value.strip()
        if text:
            return text
    return None


def _has_conflicting_serial(
    serial: str, event: Mapping[str, Any], ext: Mapping[str, Any]
) -> bool:
    """Return True if envelope or ext device serials disagree with ``serial``."""
    for candidate in (
        ext.get("device_serial"),
        ext.get("deviceSerial"),
        event.get("deviceSerial"),
    ):
        if candidate is None:
            continue
        if not isinstance(candidate, str) or candidate.strip() != serial:
            return True
    return False


def parse_device_status(event: Mapping[str, Any]) -> PushDeviceStatus | None:
    """Parse a ``devStatus`` push into a switch, defence, or v3 lock status update."""
    switch_ev = normalize_switch_status_event(event)
    if switch_ev is not None:
        return PushDeviceStatus(
            serial=switch_ev.serial,
            switch_id=int(switch_ev.switch_type.value),
            switch_enabled=switch_ev.enabled,
        )

    defence_ev = normalize_defence_setting_event(event)
    if defence_ev is not None:
        return PushDeviceStatus(
            serial=defence_ev.serial,
            defence_enabled=defence_ev.enabled,
        )

    lock_ev = normalize_lock_status_event(event)
    if lock_ev is not None:
        codes: dict[str, int] = {"channel": lock_ev.channel}
        if lock_ev.door is not None:
            codes["door"] = lock_ev.door
        if lock_ev.lock is not None:
            codes["lock"] = lock_ev.lock
        if lock_ev.signal is not None:
            codes["signal"] = lock_ev.signal
        return PushDeviceStatus(serial=lock_ev.serial, lock_status=codes)

    return None


def parse_push_event(serial: str, event: Mapping[str, Any]) -> PushAlarm | None:
    """Parse a decoded EZVIZ MQTT payload into a normalized alarm, ring, or leave message.

    Handles CSV alarm pushes (``channel_type == 1``), doorbell leave messages
    (``channel_type == 2``), and video-doorbell / peephole call pushes
    (``channel_type == 14`` via ``normalize_intercom_call`` or ``soundType == 2701``).
    Device updates (``3``), system messages (``4``), status frames (``devStatus``),
    and non-incoming call updates return ``None``.
    """
    ext = event.get("ext")
    if not isinstance(ext, Mapping):
        return None
    if ext.get("x-type") == "devStatus":
        return None
    if _has_conflicting_serial(serial, event, ext):
        return None

    if "channel_type" in ext:
        channel_type = _as_int(ext.get("channel_type"))
        if channel_type is None:
            return None
    else:
        channel_type = None

    sound_type = _as_int(event.get("soundType"))
    is_sound_ring = sound_type == 2701 or event.get("sound") == "doorbell_ring"

    if channel_type in (None, 1):
        raw_code = ext.get("alert_type_code")
        code_int = _as_int(raw_code)
        if (raw_code is None or code_int == 0) and _as_int(ext.get("subType")) == 2701:
            code_int = 2701
        intercom_kind = intercom_event_type(code_int)
        if intercom_kind is None and is_sound_ring:
            intercom_kind = "ring"
            code_int = 2701

        event_type: PushEventType = (
            "ring"
            if intercom_kind == "ring"
            else "lock_unlocked"
            if intercom_kind == "lock_unlocked"
            else "alarm"
        )
        code_str = str(code_int) if code_int is not None else _non_empty_str(raw_code)
        image = _non_empty_str(ext.get("image")) or _non_empty_str(
            ext.get("default_pic_url")
        )
        event_time = _non_empty_str(ext.get("time"))
        name = _non_empty_str(event.get("alert"))
        event_id = _non_empty_str(ext.get("msgId"))
        channel = _as_int(ext.get("channel_no"))

        if not any((code_str, image, name, event_time)):
            return None

        return PushAlarm(
            serial=serial,
            event_type=event_type,
            code=code_str,
            name=name,
            time=event_time,
            image=image,
            channel=channel,
            event_id=event_id,
            is_motion=intercom_kind is None,
        )

    if channel_type == 2:
        leave_id = _non_empty_str(ext.get("leave_id"))
        leave_code = _as_int(ext.get("leave_event_code"))
        if leave_id is None and leave_code is None:
            return None
        return PushAlarm(
            serial=serial,
            event_type="leave_message",
            code=str(leave_code) if leave_code is not None else None,
            name=_non_empty_str(event.get("alert")),
            time=_non_empty_str(ext.get("time")),
            channel=_as_int(ext.get("channel_no")),
            event_id=f"leave:{leave_id}" if leave_id else None,
            is_motion=False,
            leave_length=_as_int(ext.get("leave_length")),
        )

    if channel_type == 14:
        call = normalize_intercom_call(event)
        if call is not None:
            if not call.is_incoming:
                return None
            calling_id: str | None = call.calling_id
            channel = call.channel
            calling_type: int | None = call.calling_type
            calling_status: int | None = call.calling_status
            code_str = "2701" if is_sound_ring else str(call.calling_type)
        else:
            if "calling_status" in ext:
                calling_status = _as_int(ext.get("calling_status"))
                if calling_status != 1:
                    return None
            else:
                calling_status = None
            if not is_sound_ring:
                return None
            calling_id = _non_empty_str(ext.get("calling_id"))
            channel = _as_int(ext.get("channel_no"))
            calling_type = _as_int(ext.get("calling_type"))
            code_str = "2701"

        image = _non_empty_str(ext.get("image"))
        event_time = _non_empty_str(ext.get("time"))
        name = _non_empty_str(event.get("alert")) or _non_empty_str(
            ext.get("alarm_name")
        )
        event_id = f"call:{calling_id}" if calling_id else None
        return PushAlarm(
            serial=serial,
            event_type="ring",
            code=code_str,
            name=name,
            time=event_time,
            image=image,
            channel=channel,
            event_id=event_id,
            is_motion=False,
            calling_type=calling_type,
            calling_status=calling_status,
        )

    return None


def _classify_fatal_error(err: Exception) -> tuple[bool, bool]:
    """Return ``(is_fatal, is_auth_fatal)`` by inspecting the error cause chain."""
    persistence_failed = isinstance(err, EzvizTokenPersistenceError)
    auth_failed = (
        isinstance(err, EzvizPushFatalError) and str(err) in _AUTH_FATAL_MESSAGES
    )
    cause: BaseException | None = err
    seen: set[int] = set()
    while cause is not None and id(cause) not in seen:
        seen.add(id(cause))
        persistence_failed |= isinstance(cause, EzvizTokenPersistenceError)
        auth_failed |= isinstance(
            cause,
            (
                EzvizAuthTokenExpired,
                EzvizAuthVerificationCode,
                AuthenticationRejected,
            ),
        )
        cause = cause.__cause__
    auth_failed &= not persistence_failed
    is_fatal = isinstance(err, EzvizPushFatalError) or auth_failed or persistence_failed
    return is_fatal, auth_failed


class EzvizPushManager:
    """Background manager for the EZVIZ channel-99 MQTT push client."""

    def __init__(
        self,
        hass: HomeAssistant,
        entry: EzvizConfigEntry,
        coordinator: EzvizDataUpdateCoordinator,
    ) -> None:
        self._hass = hass
        self._entry = entry
        self._coordinator = coordinator
        self._client = coordinator.ezviz_client
        self._mqtt: MQTTClient | None = None
        self._mqtt_lock = threading.Lock()
        self._task: asyncio.Task[None] | None = None
        self._health_task: asyncio.Task[None] | None = None
        self._stopping = asyncio.Event()
        self._reauth_requested = False
        self._registration_retried = False

    def async_start(self, *, token: Mapping[str, Any] | None = None) -> None:
        """Start push reception in the background without blocking setup."""
        if self._task is not None or self._stopping.is_set():
            return

        current_token = token if token is not None else self._client.export_token()
        if not has_push_login(current_token):
            _LOGGER.warning(
                "EZVIZ account %s is using a legacy session without channel-99 push; "
                "polling remains active. Reauthenticate the integration to enable "
                "instant push events.",
                self._entry.title,
            )
            self._request_reauth()
            return

        self._task = self._hass.async_create_background_task(
            self._async_connect(), f"{DOMAIN}_push_startup"
        )

    def _request_reauth(self) -> None:
        if self._reauth_requested:
            return
        self._reauth_requested = True
        self._entry.async_start_reauth(self._hass)

    async def _async_connect(self) -> None:
        """Connect to EZVIZ push, retrying transient errors independently of polling."""
        failed = False
        while not self._stopping.is_set():
            try:
                await self._hass.async_add_executor_job(self._start_sync)
            except Exception as err:  # noqa: BLE001 - keep polling alive on any SDK error.
                if await self._async_handle_terminal_failure(err):
                    return
                if not failed:
                    _LOGGER.warning(
                        "EZVIZ push unavailable (%s); continuing with polling. "
                        "Retrying in %s seconds",
                        type(err).__name__,
                        PUSH_RETRY_SECONDS,
                    )
                else:
                    _LOGGER.debug("EZVIZ push retry failed (%s)", type(err).__name__)
                failed = True
                await self._hass.async_add_executor_job(self._stop_sync)
            else:
                if failed and not self._stopping.is_set():
                    _LOGGER.info("EZVIZ push connection restored")
                if not self._stopping.is_set():
                    self._health_task = self._hass.async_create_background_task(
                        self._async_watch_health(), f"{DOMAIN}_push_health"
                    )
                return

            with contextlib.suppress(TimeoutError):
                await asyncio.wait_for(self._stopping.wait(), PUSH_RETRY_SECONDS)

    async def _async_watch_health(self) -> None:
        """Monitor the background push worker for fatal errors."""
        while not self._stopping.is_set():
            try:
                await asyncio.wait_for(self._stopping.wait(), PUSH_HEALTH_SECONDS)
            except TimeoutError:
                pass
            else:
                return

            mqtt = self._mqtt
            if mqtt is None:
                return
            try:
                await self._hass.async_add_executor_job(mqtt.raise_if_failed)
            except Exception as err:  # noqa: BLE001
                if await self._async_retry_initial_registration(err):
                    return
                _LOGGER.warning(
                    "EZVIZ push worker failed (%s: %s); polling remains active",
                    type(err).__name__,
                    err,
                )
                if await self._async_handle_terminal_failure(err):
                    return
                if not self._stopping.is_set():
                    self._task = self._hass.async_create_background_task(
                        self._async_connect(), f"{DOMAIN}_push_recovery"
                    )
                return

    async def _async_retry_initial_registration(self, err: Exception) -> bool:
        """Retry once if /v3/push/token was rejected before any push_state was saved."""
        if (
            self._registration_retried
            or not isinstance(err, EzvizPushFatalError)
            or str(err) not in _REGISTRATION_RETRYABLE_MESSAGES
            or self._stopping.is_set()
        ):
            return False
        token = self._client.export_token()
        if isinstance(token, Mapping) and token.get("push_state"):
            return False

        self._registration_retried = True
        _LOGGER.warning(
            "EZVIZ push registration failed (%s) before device setup; "
            "retrying once in %s seconds",
            err,
            PUSH_REGISTRATION_RETRY_SECONDS,
        )
        await self._hass.async_add_executor_job(self._stop_sync, True)
        with contextlib.suppress(TimeoutError):
            await asyncio.wait_for(
                self._stopping.wait(), PUSH_REGISTRATION_RETRY_SECONDS
            )
        if not self._stopping.is_set():
            self._task = self._hass.async_create_background_task(
                self._async_connect(), f"{DOMAIN}_push_registration_retry"
            )
        return True

    async def _async_handle_terminal_failure(self, err: Exception) -> bool:
        """Stop automatic retries when a fatal push error requires user action."""
        is_fatal, is_auth_fatal = _classify_fatal_error(err)
        if not is_fatal:
            return False

        if is_auth_fatal:
            self._request_reauth()
            _LOGGER.error(
                "EZVIZ push stopped (%s: %s); polling remains active. "
                "Reauthenticate the integration to restore instant push events.",
                type(err).__name__,
                err,
            )
        else:
            _LOGGER.error(
                "EZVIZ push stopped (%s: %s); polling remains active. "
                "Check Home Assistant logs and reload the integration.",
                type(err).__name__,
                err,
            )

        await self._hass.async_add_executor_job(self._stop_sync)
        return True

    def _start_sync(self) -> None:
        """Start the underlying MQTT push client (executor thread)."""
        with self._mqtt_lock:
            if self._stopping.is_set():
                return
            if self._mqtt is not None:
                self._stop_locked()
            mqtt = self._client.get_mqtt_client(on_message_callback=self._on_message)
            self._mqtt = mqtt
        try:
            mqtt.connect()
            _LOGGER.debug("EZVIZ channel-99 push client started")
        finally:
            if self._stopping.is_set():
                self._stop_sync()

    def _stop_locked(self, discard_client: bool = False) -> None:
        """Stop the current MQTT client while holding ``self._mqtt_lock``."""
        mqtt = self._mqtt
        if mqtt is None:
            return
        self._mqtt = None
        try:
            mqtt.stop()
        except Exception as err:  # noqa: BLE001 - never block unload/shutdown.
            _LOGGER.debug("EZVIZ push cleanup failed (%s)", type(err).__name__)
        else:
            _LOGGER.debug("EZVIZ channel-99 push client stopped")
        if discard_client and getattr(self._client, "mqtt_client", None) is mqtt:
            self._client.mqtt_client = None

    def _stop_sync(self, discard_client: bool = False) -> None:
        """Best-effort stop of the MQTT push client (executor thread)."""
        with self._mqtt_lock:
            self._stop_locked(discard_client=discard_client)

    async def async_stop(self) -> None:
        """Stop background tasks and disconnect the MQTT push client."""
        self._stopping.set()
        tasks = [task for task in (self._health_task, self._task) if task is not None]
        self._health_task = None
        self._task = None
        for task in tasks:
            task.cancel()
        if tasks:
            await asyncio.gather(*tasks, return_exceptions=True)

        try:
            await asyncio.wait_for(
                self._hass.async_add_executor_job(self._stop_sync),
                PUSH_STOP_TIMEOUT_SECONDS,
            )
        except TimeoutError:
            _LOGGER.debug("EZVIZ push stop timed out; continuing unload")

    def _on_message(self, event: dict[str, Any]) -> None:
        """Receive a decoded push message on the MQTT worker thread."""
        if self._stopping.is_set() or not isinstance(event, dict):
            return
        ext = event.get("ext")
        if not isinstance(ext, dict):
            return
        if ext.get("x-type") == "devStatus":
            status = parse_device_status(event)
            if status is None:
                return
            payload = deepcopy(event) if status.lock_status is not None else None
            with contextlib.suppress(RuntimeError):
                self._hass.loop.call_soon_threadsafe(
                    self._handle_device_status_on_loop, status, payload
                )
            return

        raw_serial = (
            ext.get("device_serial")
            if "device_serial" in ext
            else ext.get("deviceSerial")
        )
        serial = _non_empty_str(raw_serial)
        if serial is None or _has_conflicting_serial(serial, event, ext):
            return

        payload = deepcopy(event)
        with contextlib.suppress(RuntimeError):
            self._hass.loop.call_soon_threadsafe(self._handle_on_loop, serial, payload)

    def _handle_device_status_on_loop(
        self, status: PushDeviceStatus, payload: dict[str, Any] | None
    ) -> None:
        """Apply a normalized devStatus update on Home Assistant's event loop."""
        if self._stopping.is_set():
            return

        self._coordinator.async_merge_device_status(status)

        if status.lock_status is not None and payload is not None:
            device_registry = dr.async_get(self._hass)
            device = device_registry.async_get_device_by_identifier(
                (DOMAIN, status.serial), self._entry.entry_id
            )
            payload["device_id"] = device.id if device is not None else None
            payload["lock_status"] = dict(status.lock_status)
            self._hass.bus.async_fire(EVENT_PUSH, payload)

    def _handle_on_loop(self, serial: str, payload: dict[str, Any]) -> None:
        """Process a push message on Home Assistant's event loop."""
        if self._stopping.is_set():
            return

        device_registry = dr.async_get(self._hass)
        device = device_registry.async_get_device_by_identifier(
            (DOMAIN, serial), self._entry.entry_id
        )
        payload["device_id"] = device.id if device is not None else None

        _LOGGER.debug(
            "EZVIZ push received: device_id=%s",
            payload["device_id"],
        )

        self._coordinator.async_merge_push_event(serial, payload)
        self._hass.bus.async_fire(EVENT_PUSH, payload)
