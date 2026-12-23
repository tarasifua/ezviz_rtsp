"""Durable private storage for EZVIZ channel-99 tokens.

Channel-99 push requires persisting ``push_state`` (``device_id``, ``master_key``,
``session_hash``, ``identity``) and rotating session credentials synchronously
from ``pyezvizapi``'s worker thread before the library sends its next handshake
frame. Home Assistant's delayed config-entry saves cannot guarantee that a write
reaches disk before returning, so full tokens live in a private atomic ``Store``.
"""

from __future__ import annotations

import asyncio
from collections.abc import Mapping
from concurrent.futures import Future
from copy import deepcopy
from threading import Lock
from typing import Any, override

from homeassistant.config_entries import ConfigEntry
from homeassistant.const import CONF_URL
from homeassistant.core import HomeAssistant
from homeassistant.helpers.storage import Store

from .const import CONF_RFSESSION_ID, CONF_SESSION_ID, CONF_TOKEN, DOMAIN
from .pyezvizapi.cloud.identity import has_channel99_login

STORAGE_VERSION = 1
PERSIST_TIMEOUT = 30


class _AcknowledgedStore(Store[dict[str, Any]]):
    """Store variant that raises instead of silently swallowing write failures."""

    _write_acknowledged: bool = False

    @override
    async def async_save(self, data: dict[str, Any]) -> None:
        self._write_acknowledged = False
        await super().async_save(data)
        if not self._write_acknowledged:
            raise OSError("EZVIZ token persistence did not complete a durable write")

    @override
    async def _async_write_data(self, data: dict[str, Any]) -> None:
        try:
            await super()._async_write_data(data)
        except Exception as error:
            raise OSError("EZVIZ durable token write failed") from error
        self._write_acknowledged = True


def legacy_token_from_entry(entry: ConfigEntry) -> dict[str, Any]:
    """Build the minimal token dict stored by versions prior to channel-99."""
    return {
        CONF_SESSION_ID: entry.data.get(CONF_SESSION_ID),
        CONF_RFSESSION_ID: entry.data.get(CONF_RFSESSION_ID),
        "api_url": entry.data.get(CONF_URL),
    }


def has_push_login(token: Mapping[str, Any] | None) -> bool:
    """Return True when the token was obtained via channel-99 login."""
    if not token:
        return False
    try:
        return has_channel99_login(token)
    except Exception:  # noqa: BLE001 - malformed/foreign tokens simply lack push.
        return False


class TokenStore:
    """Per-config-entry durable token store safe to call from worker threads."""

    def __init__(self, hass: HomeAssistant, entry: ConfigEntry) -> None:
        self._hass = hass
        self._entry = entry
        self._store = _AcknowledgedStore(
            hass,
            STORAGE_VERSION,
            f"{DOMAIN}.tokens.{entry.entry_id}",
            private=True,
            atomic_writes=True,
        )
        self._async_lock = asyncio.Lock()
        self._pending_lock = Lock()
        self._pending: set[Future[None]] = set()
        self._closed = False
        self.migrated_fresh_token = False

    async def async_load(self) -> dict[str, Any] | None:
        """Load the stored token snapshot, or None if none was persisted yet."""
        async with self._async_lock:
            record = await self._store.async_load()
            if isinstance(record, Mapping) and isinstance(record.get("token"), Mapping):
                return deepcopy(dict(record["token"]))
            return None

    async def async_load_or_migrate(self) -> dict[str, Any]:
        """Load the token, committing any fresh hand-off from config/reauth flow."""
        pending_token = self._entry.data.get(CONF_TOKEN)
        if isinstance(pending_token, Mapping):
            token = deepcopy(dict(pending_token))
            await self.async_save(token)
            # Keep entry.data compact: remove the full token once durably stored.
            compact = {k: v for k, v in self._entry.data.items() if k != CONF_TOKEN}
            self._hass.config_entries.async_update_entry(self._entry, data=compact)
            self.migrated_fresh_token = True
            return token

        saved = await self.async_load()
        if saved is not None:
            return saved

        return legacy_token_from_entry(self._entry)

    async def async_save(self, token: dict[str, Any]) -> None:
        """Atomically persist a full token snapshot to private storage."""
        async with self._async_lock:
            with self._pending_lock:
                if self._closed:
                    raise OSError("EZVIZ token store is closed")
            await self._store.async_save({"token": deepcopy(token)})

    def save_from_worker(self, token: dict[str, Any]) -> None:
        """Synchronously persist a token snapshot from a worker/MQTT thread."""
        try:
            running = asyncio.get_running_loop()
        except RuntimeError:
            running = None
        if running is self._hass.loop:
            raise RuntimeError(
                "EZVIZ token persistence must run in a worker thread, not the HA loop"
            )

        snapshot = deepcopy(token)
        with self._pending_lock:
            if self._closed:
                raise OSError("EZVIZ token store is closed")
            future: Future[None] = asyncio.run_coroutine_threadsafe(
                self.async_save(snapshot), self._hass.loop
            )
            self._pending.add(future)
            future.add_done_callback(self._on_save_done)

        future.result(timeout=PERSIST_TIMEOUT)

    def _on_save_done(self, future: Future[None]) -> None:
        with self._pending_lock:
            self._pending.discard(future)

    async def async_drain(self) -> None:
        """Wait for any in-flight worker saves to finish."""
        while True:
            with self._pending_lock:
                pending = tuple(self._pending)
            if not pending:
                return
            await asyncio.gather(
                *(asyncio.shield(asyncio.wrap_future(fut)) for fut in pending),
                return_exceptions=True,
            )

    async def async_close(self) -> None:
        """Reject new writes and drain in-flight saves on entry unload."""
        with self._pending_lock:
            self._closed = True
        await self.async_drain()

    async def async_remove(self) -> None:
        """Delete the stored token when the config entry is removed."""
        await self.async_close()
        async with self._async_lock:
            await self._store.async_remove()
