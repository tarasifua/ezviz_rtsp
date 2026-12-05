"""An abstract class common to all EZVIZ entities."""

import re
from typing import Any, override

from homeassistant.helpers.device_registry import (
    CONNECTION_NETWORK_MAC,
    DeviceInfo,
    format_mac,
)
from homeassistant.helpers.entity import Entity
from homeassistant.helpers.update_coordinator import CoordinatorEntity

from .const import DOMAIN, MANUFACTURER
from .coordinator import EzvizDataUpdateCoordinator

_MAC_ADDRESS = re.compile(r"[0-9a-fA-F]{12}")


def normalize_mac(mac_address: Any) -> str | None:
    """Return the MAC in Home Assistant's form, or None if it is not a MAC.

    The cloud reports ``deviceInfos.mac`` verbatim, and some battery cameras
    send junk there: every BC1C sends the same ``ffffffecffffff97f``. Home
    Assistant matches a device by its connections as well as identifiers, so
    an unchecked value merges separate cameras into one device.
    """
    if not isinstance(mac_address, str):
        return None
    plain = re.sub(r"[:.\-]", "", mac_address)
    if not _MAC_ADDRESS.fullmatch(plain):
        return None
    return format_mac(mac_address)


def device_info(camera: dict[str, Any], serial: str) -> DeviceInfo:
    """Build the device info shared by every entity of one camera."""
    connections = set()
    if mac_address := normalize_mac(camera.get("mac_address")):
        connections.add((CONNECTION_NETWORK_MAC, mac_address))

    return DeviceInfo(
        identifiers={(DOMAIN, serial)},
        connections=connections,
        manufacturer=MANUFACTURER,
        model=camera.get("device_sub_category"),
        name=camera.get("name"),
        sw_version=camera.get("version"),
    )


class EzvizEntity(CoordinatorEntity[EzvizDataUpdateCoordinator], Entity):
    """Generic entity encapsulating common features of EZVIZ device."""

    _attr_has_entity_name = True

    def __init__(
        self,
        coordinator: EzvizDataUpdateCoordinator,
        serial: str,
    ) -> None:
        """Initialize the entity."""
        super().__init__(coordinator)
        self._serial = serial
        camera = self.data
        self._camera_name = camera.get("name")
        self._attr_device_info = device_info(camera, serial)

    @property
    def data(self) -> dict[str, Any]:
        """The coordinator's data for this camera, empty if it left the account.

        An entity is not removed when its camera disappears between two polls,
        so an empty mapping keeps every later read from raising a ``KeyError``
        on each coordinator update.
        """
        return (self.coordinator.data or {}).get(self._serial) or {}

    @property
    @override
    def available(self) -> bool:
        """Return True while the camera is in the account, online and fresh."""
        camera = self.data
        if not camera or not self.coordinator.last_update_success:
            return False
        return camera.get("status") != 2


class EzvizBaseEntity(Entity):
    """Generic entity for EZVIZ individual poll entities."""

    _attr_has_entity_name = True

    def __init__(
        self,
        coordinator: EzvizDataUpdateCoordinator,
        serial: str,
    ) -> None:
        """Initialize the entity."""
        self._serial = serial
        self.coordinator = coordinator
        camera = self.data
        self._camera_name = camera.get("name")
        self._attr_device_info = device_info(camera, serial)

    @property
    def data(self) -> dict[str, Any]:
        """The coordinator's data for this camera, empty if it left the account."""
        return (self.coordinator.data or {}).get(self._serial) or {}

    @property
    @override
    def available(self) -> bool:
        """Return True while the camera is in the account, online and fresh."""
        camera = self.data
        if not camera or not self.coordinator.last_update_success:
            return False
        return camera.get("status") != 2
