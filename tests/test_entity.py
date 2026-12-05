"""The device info each entity hands Home Assistant."""

from __future__ import annotations

import pytest

from custom_components.ezviz_rtsp.entity import device_info, normalize_mac


@pytest.mark.parametrize(
    "value",
    [
        "ffffffecffffff97f",  # what the BC1C reports
        "",
        "aabbccddee",
        "aabbccddeeff00",
        "gggggggggggg",
        None,
        12345,
        [],
        {},
    ],
)
def test_a_value_that_is_not_a_mac_is_ignored(value) -> None:
    """Only 12 hexadecimal characters make a device connection."""
    assert normalize_mac(value) is None


@pytest.mark.parametrize(
    "value",
    [
        "AA:BB:CC:DD:EE:FF",
        "aa-bb-cc-dd-ee-ff",
        "aabb.ccdd.eeff",
        "aabbccddeeff",
    ],
)
def test_a_valid_mac_is_normalized(value) -> None:
    """Every spelling Home Assistant accepts becomes its canonical form."""
    assert normalize_mac(value) == "aa:bb:cc:dd:ee:ff"


def test_device_info_drops_the_malformed_mac_the_cloud_sends() -> None:
    """The junk MAC must never reach the device registry (#4)."""
    info = device_info({"name": "Front", "mac_address": "ffffffecffffff97f"}, "BC1C1")

    assert info["identifiers"] == {("ezviz_rtsp", "BC1C1")}
    assert info["connections"] == set()


def test_device_info_keeps_a_valid_mac_in_home_assistant_form() -> None:
    info = device_info({"name": "Front", "mac_address": "AA:BB:CC:DD:EE:FF"}, "BC1C1")

    assert info["connections"] == {("mac", "aa:bb:cc:dd:ee:ff")}
