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


def test_alarm_sound_mode_select_handles_int_and_invalid_values() -> None:
    from unittest.mock import MagicMock

    from custom_components.ezviz_rtsp.select import (
        ALARM_SOUND_MODE_SELECT_TYPE,
        EzvizSelect,
    )

    coordinator = MagicMock()
    coordinator.data = {"BK1": {"name": "Door", "alarm_sound_mod": 1}}
    select = EzvizSelect(coordinator, "BK1", ALARM_SOUND_MODE_SELECT_TYPE)
    assert select.current_option == "intensive"

    coordinator.data["BK1"]["alarm_sound_mod"] = "UNKNOWN_MODE"
    assert select.current_option is None


def test_alarm_control_panel_update_handles_unexpected_state() -> None:
    from unittest.mock import MagicMock

    from custom_components.ezviz_rtsp.alarm_control_panel import ALARM_TYPE, EzvizAlarm

    coordinator = MagicMock()
    coordinator.ezviz_client.get_group_defence_mode.return_value = "99"
    alarm = EzvizAlarm(coordinator, "entry1", {"identifiers": {("ezviz_rtsp", "u1")}}, ALARM_TYPE)
    alarm.update()
    assert alarm.alarm_state is None


async def test_siren_cancels_auto_off_timer_on_removal() -> None:
    from unittest.mock import MagicMock

    from custom_components.ezviz_rtsp.siren import SIREN_ENTITY_TYPE, EzvizSirenEntity

    coordinator = MagicMock()
    coordinator.data = {"BK1": {"name": "Door"}}
    siren = EzvizSirenEntity(coordinator, "BK1", SIREN_ENTITY_TYPE)
    cancel = MagicMock()
    siren._delay_listener = cancel

    await siren.async_will_remove_from_hass()

    cancel.assert_called_once()
    assert siren._delay_listener is None


def test_coordinator_deduplicates_push_before_overwriting_newer_state(hass) -> None:
    from unittest.mock import MagicMock

    from custom_components.ezviz_rtsp.coordinator import EzvizDataUpdateCoordinator

    entry = MagicMock()
    coordinator = EzvizDataUpdateCoordinator(hass, entry, api=MagicMock(), api_timeout=10)
    coordinator.data = {"BK1": {"name": "Door", "last_alarm_type_code": "10002"}}

    first = {
        "alert": "Motion",
        "ext": {
            "channel_type": "1",
            "device_serial": "BK1",
            "alert_type_code": "10002",
            "time": "2026-12-26 10:00:00",
            "msgId": "m1",
        },
    }
    second = {
        "alert": "Person",
        "ext": {
            "channel_type": "1",
            "device_serial": "BK1",
            "alert_type_code": "10003",
            "time": "2026-12-26 10:01:00",
            "msgId": "m2",
        },
    }

    coordinator.async_merge_push_event("BK1", first)
    coordinator.async_merge_push_event("BK1", second)
    # Redelivered older push m1 must not clobber newer m2 state.
    coordinator.async_merge_push_event("BK1", first)

    assert coordinator.data["BK1"]["last_alarm_type_code"] == "10003"
    assert coordinator.data["BK1"]["last_alarm_time"] == "2026-12-26 10:01:00"
