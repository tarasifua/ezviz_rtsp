"""Support for EZVIZ instant push event entities."""

from __future__ import annotations

from typing import Any, override

from homeassistant.components.event import EventDeviceClass, EventEntity
from homeassistant.core import HomeAssistant, callback
from homeassistant.helpers.dispatcher import async_dispatcher_connect
from homeassistant.helpers.entity_platform import AddConfigEntryEntitiesCallback

from .const import SIGNAL_DOORBELL_EVENT, SIGNAL_PUSH_ALARM
from .coordinator import EzvizConfigEntry, EzvizDataUpdateCoordinator
from .entity import EzvizEntity
from .push import PushAlarm
from .pyezvizapi.constants import DeviceCatagories, SupportExt

PARALLEL_UPDATES = 0

_DOORBELL_CATEGORIES = frozenset(
    {
        DeviceCatagories.DOORBELL_DEVICE_CATEGORY.value,
        DeviceCatagories.CAT_EYE_CATEGORY.value,
    }
)
_DOORBELL_CAPABILITIES = (
    str(SupportExt.SupportDoorbellTalk.value),
    str(SupportExt.SupportDeviceRing.value),
    str(SupportExt.SupportDoorbellIndicatorLight.value),
)


def is_doorbell_camera(data: dict[str, Any]) -> bool:
    """Return True for video doorbells and smart peepholes that can ring."""
    if data.get("device_category") in _DOORBELL_CATEGORIES:
        return True
    support = data.get("supportExt")
    if isinstance(support, dict):
        return any(str(support.get(cap)) == "1" for cap in _DOORBELL_CAPABILITIES)
    return False


async def async_setup_entry(
    hass: HomeAssistant,
    entry: EzvizConfigEntry,
    async_add_entities: AddConfigEntryEntitiesCallback,
) -> None:
    """Set up EZVIZ event entities based on a config entry."""
    coordinator = entry.runtime_data
    entities: list[EventEntity] = []
    for serial, data in (coordinator.data or {}).items():
        entities.append(EzvizAlarmEvent(coordinator, serial))
        if is_doorbell_camera(data):
            entities.append(EzvizDoorbellEvent(coordinator, serial))
    async_add_entities(entities)


class EzvizAlarmEvent(EzvizEntity, EventEntity):
    """Fires on every instant push alarm/ring delivered for a camera."""

    _attr_translation_key = "alarm"

    def __init__(
        self, coordinator: EzvizDataUpdateCoordinator, serial: str
    ) -> None:
        super().__init__(coordinator, serial)
        self._attr_unique_id = f"{serial}_alarm"
        self._attr_event_types = ["alarm", "ring", "lock_unlocked", "leave_message"]

    @override
    async def async_added_to_hass(self) -> None:
        await super().async_added_to_hass()
        self.async_on_remove(
            async_dispatcher_connect(
                self.hass,
                SIGNAL_PUSH_ALARM.format(self._serial),
                self._handle_push,
            )
        )

    @callback
    def _handle_push(self, alarm: PushAlarm) -> None:
        self._trigger_event(alarm.event_type, alarm.as_event_attributes())
        self.async_write_ha_state()


class EzvizDoorbellEvent(EzvizEntity, EventEntity):
    """Fires when a doorbell or smart peephole (e.g. DP2C) is rung."""

    _attr_device_class = EventDeviceClass.DOORBELL
    _attr_translation_key = "doorbell"

    def __init__(
        self, coordinator: EzvizDataUpdateCoordinator, serial: str
    ) -> None:
        super().__init__(coordinator, serial)
        self._attr_unique_id = f"{serial}_doorbell"
        self._attr_event_types = ["ring"]

    @override
    async def async_added_to_hass(self) -> None:
        await super().async_added_to_hass()
        self.async_on_remove(
            async_dispatcher_connect(
                self.hass,
                SIGNAL_DOORBELL_EVENT.format(self._serial),
                self._handle_ring,
            )
        )

    @callback
    def _handle_ring(self, alarm: PushAlarm) -> None:
        self._trigger_event("ring", alarm.as_event_attributes())
        self.async_write_ha_state()
