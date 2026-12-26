"""Tests for channel-99 token storage, instant MQTT push, and event entities."""

from __future__ import annotations

import asyncio
import copy
from threading import Thread
from typing import Any, ClassVar
from unittest.mock import MagicMock, patch

import pytest
from homeassistant.components.event import ATTR_EVENT_TYPE, EventDeviceClass
from homeassistant.const import CONF_TYPE, CONF_URL, Platform
from homeassistant.helpers import device_registry as dr
from homeassistant.helpers import entity_registry as er
from pytest_homeassistant_custom_component.common import MockConfigEntry

from custom_components.ezviz_rtsp.config_flow import (
    EzvizConfigFlow,
    _validate_and_create_auth,
)
from custom_components.ezviz_rtsp.const import (
    ATTR_TYPE_CLOUD,
    CONF_FEATURE_CODE,
    CONF_RFSESSION_ID,
    CONF_SESSION_ID,
    CONF_TOKEN,
    DOMAIN,
    EVENT_PUSH,
)
from custom_components.ezviz_rtsp.event import is_doorbell_camera
from custom_components.ezviz_rtsp.push import (
    EzvizPushManager,
    parse_device_status,
    parse_push_event,
)
from custom_components.ezviz_rtsp.pyezvizapi.constants import ANDROID_PROFILE
from custom_components.ezviz_rtsp.pyezvizapi.exceptions import (
    EzvizAuthVerificationCode,
    EzvizPushFatalError,
)
from custom_components.ezviz_rtsp.tokens import TokenStore, has_push_login

FEATURE_CODE = "a" * 32

CHANNEL99_TOKEN: dict[str, Any] = {
    CONF_SESSION_ID: "sid-c99",
    CONF_RFSESSION_ID: "rf-c99",
    "api_url": "apiieu.ezvizlife.com",
    "username": "user_internal",
    "user_id": "uid123",
    "feature_code": FEATURE_CODE,
    "push_profile": ANDROID_PROFILE.name,
    "service_urls": {"pushDasDomain": "push.ezvizlife.com", "pushDasPort": 8666},
}

CAMS_DATA: dict[str, dict[str, Any]] = {
    "DP2C1": {
        "name": "Front Door",
        "mac_address": None,
        "device_category": "CatEye",
        "device_sub_category": "DP2C",
        "version": "1.0",
        "status": 1,
        "alarm_notify": True,
        "local_ip": "192.168.1.60",
        "local_rtsp_port": 554,
        "battery_level": 80,
        "battery_camera_work_mode": 5,
        "supported_channels": 1,
        "encrypted": False,
        "Motion_Trigger": False,
        "last_alarm_type_code": "0000",
        "last_alarm_type_name": "NoAlarm",
        "last_alarm_time": "2026-12-23 10:00:00",
        "last_alarm_pic": "https://img.example/initial.jpg",
        "switches": {},
        "supportExt": {},
    },
    "IPC1": {
        "name": "Backyard",
        "mac_address": None,
        "device_category": "IPC",
        "device_sub_category": "C6N",
        "version": "2.0",
        "status": 1,
        "alarm_notify": True,
        "local_ip": "192.168.1.61",
        "local_rtsp_port": 554,
        "supported_channels": 1,
        "encrypted": False,
        "Motion_Trigger": False,
        "last_alarm_type_code": "0000",
        "last_alarm_type_name": "NoAlarm",
        "last_alarm_time": "2026-12-23 10:00:00",
        "last_alarm_pic": "https://img.example/backyard0.jpg",
        "switches": {3: False, 21: False},
        "supportExt": {"14": "1"},
    },
}


class _FakeMqttClient:
    """In-memory stand-in for pyezvizapi's MQTTClient."""

    def __init__(self, on_message_callback) -> None:
        self.on_message_callback = on_message_callback
        self.connect_calls = 0
        self.stop_calls = 0
        self.connect_error: Exception | None = None
        self.health_error: Exception | None = None

    def connect(self) -> None:
        self.connect_calls += 1
        if self.connect_error is not None:
            raise self.connect_error

    def raise_if_failed(self) -> None:
        if self.health_error is not None:
            raise self.health_error

    def stop(self) -> None:
        self.stop_calls += 1


class _FakePushClient:
    """Fake EzvizClient that records channel-99 wiring and exposes a FakeMqttClient."""

    instances: ClassVar[list[_FakePushClient]] = []
    connect_error: ClassVar[Exception | None] = None

    def __init__(
        self,
        *_args: Any,
        token: dict[str, Any] | None = None,
        on_token_updated=None,
        feature_code: str | None = None,
        **_kwargs: Any,
    ) -> None:
        self.token = copy.deepcopy(token or {})
        self.on_token_updated = on_token_updated
        self.feature_code = feature_code
        self.mqtt_client: _FakeMqttClient | None = None
        self.mqtt_clients: list[_FakeMqttClient] = []
        self.login_calls = 0
        self.closed = False
        self.__class__.instances.append(self)

    @property
    def mqtt(self) -> _FakeMqttClient | None:
        return self.mqtt_client

    def login(self, sms_code=None) -> dict[str, Any]:
        self.login_calls += 1
        return copy.deepcopy(self.token)

    def load_cameras(self, refresh: bool = True) -> dict[str, dict[str, Any]]:
        return copy.deepcopy(CAMS_DATA)

    def export_token(self) -> dict[str, Any]:
        return copy.deepcopy(self.token)

    def get_mqtt_client(self, on_message_callback=None) -> _FakeMqttClient:
        if self.mqtt_client is None:
            client = _FakeMqttClient(on_message_callback)
            client.connect_error = self.__class__.connect_error
            self.mqtt_client = client
            self.mqtt_clients.append(client)
        return self.mqtt_client

    def close_session(self) -> None:
        self.closed = True


@pytest.fixture(autouse=True)
def auto_enable_custom_integrations(enable_custom_integrations):
    _FakePushClient.instances.clear()
    _FakePushClient.connect_error = None
    yield


def _cloud_entry(*, with_channel99_token: bool) -> MockConfigEntry:
    data: dict[str, Any] = {
        CONF_TYPE: ATTR_TYPE_CLOUD,
        CONF_SESSION_ID: CHANNEL99_TOKEN[CONF_SESSION_ID] if with_channel99_token else "legacy-sid",
        CONF_RFSESSION_ID: CHANNEL99_TOKEN[CONF_RFSESSION_ID] if with_channel99_token else "legacy-rf",
        CONF_URL: "apiieu.ezvizlife.com",
    }
    if with_channel99_token:
        data[CONF_TOKEN] = copy.deepcopy(CHANNEL99_TOKEN)
    return MockConfigEntry(
        domain=DOMAIN,
        title="owner@example.com",
        data=data,
        options={"ffmpeg_arguments": "/Streaming/Channels/102", "timeout": 25},
        unique_id="owner@example.com",
    )


async def _setup_entry(hass, entry: MockConfigEntry) -> None:
    with (
        patch("custom_components.ezviz_rtsp.EzvizClient", _FakePushClient),
        patch.dict(
            "custom_components.ezviz_rtsp.PLATFORMS_BY_TYPE",
            {
                ATTR_TYPE_CLOUD: [
                    Platform.BINARY_SENSOR,
                    Platform.EVENT,
                    Platform.IMAGE,
                    Platform.SENSOR,
                    Platform.SWITCH,
                ]
            },
        ),
    ):
        assert await hass.config_entries.async_setup(entry.entry_id)
        await hass.async_block_till_done()


# ---------------------------------------------------------------------------
# Unit tests: push parsing & doorbell detection
# ---------------------------------------------------------------------------


def test_parse_push_event_handles_motion_alarm() -> None:
    alarm = parse_push_event(
        "IPC1",
        {
            "alert": "Motion detected",
            "ext": {
                "channel_type": 1,
                "device_serial": "IPC1",
                "alert_type_code": 10002,
                "time": "2026-12-23 11:45:00",
                "image": "https://img.example/m1.jpg",
                "msgId": "msg-1",
                "channel_no": 1,
            },
        },
    )
    assert alarm is not None
    assert alarm.event_type == "alarm"
    assert alarm.code == "10002"
    assert alarm.name == "Motion detected"
    assert alarm.image == "https://img.example/m1.jpg"
    assert alarm.event_id == "msg-1"
    assert alarm.is_motion is True


def test_parse_push_event_handles_doorbell_ring_alarm_and_subtype() -> None:
    alarm = parse_push_event(
        "DP2C1",
        {
            "alert": "Someone is ringing",
            "soundType": 2701,
            "sound": "doorbell_ring",
            "ext": {
                "channel_type": 1,
                "device_serial": "DP2C1",
                "alert_type_code": 0,
                "subType": 2701,
                "time": "2026-12-23 11:45:10",
                "image": "https://img.example/ring1.jpg",
                "msgId": "msg-ring-1",
            },
        },
    )
    assert alarm is not None
    assert alarm.event_type == "ring"
    assert alarm.code == "2701"
    assert alarm.is_motion is False


def test_parse_push_event_handles_dp2c_channel14_call_ring() -> None:
    ring = parse_push_event(
        "DP2C1",
        {
            "alert": "Doorbell call",
            "soundType": 2701,
            "sound": "doorbell_ring",
            "ext": {
                "channel_type": 14,
                "device_serial": "DP2C1",
                "calling_id": "call-99",
                "calling_status": 1,
                "time": "2026-12-23 11:46:00",
                "image": "https://img.example/call1.jpg",
            },
        },
    )
    assert ring is not None
    assert ring.event_type == "ring"
    assert ring.code == "2701"
    assert ring.event_id == "call:call-99"
    assert ring.image == "https://img.example/call1.jpg"
    assert ring.is_motion is False

    # Call hangup / cancel without doorbell sound markers is ignored as a ring.
    hangup = parse_push_event(
        "DP2C1",
        {
            "ext": {
                "channel_type": 14,
                "device_serial": "DP2C1",
                "calling_id": "call-99",
                "calling_status": 2,
            }
        },
    )
    assert hangup is None


def test_parse_push_event_handles_lock_unlock_and_ignores_dev_status() -> None:
    unlock = parse_push_event(
        "HP7",
        {
            "alert": "Door unlocked",
            "ext": {
                "channel_type": 1,
                "device_serial": "HP7",
                "alert_type_code": 10242,
                "msgId": "unlock-1",
            },
        },
    )
    assert unlock is not None
    assert unlock.event_type == "lock_unlocked"
    assert unlock.is_motion is False

    assert (
        parse_push_event(
            "IPC1",
            {"ext": {"x-type": "devStatus", "deviceSerial": "IPC1", "key": "switch_3"}},
        )
        is None
    )


def test_parse_push_event_rejects_conflicting_serials() -> None:
    assert (
        parse_push_event(
            "IPC1",
            {
                "deviceSerial": "DP2C1",
                "alert": "Motion detected",
                "ext": {
                    "channel_type": 1,
                    "device_serial": "IPC1",
                    "alert_type_code": 10002,
                    "msgId": "conflict-1",
                },
            },
        )
        is None
    )
    assert (
        parse_push_event(
            "IPC1",
            {
                "alert": "Motion detected",
                "ext": {
                    "channel_type": 1,
                    "device_serial": "IPC1",
                    "deviceSerial": "DP2C1",
                    "alert_type_code": 10002,
                    "msgId": "conflict-2",
                },
            },
        )
        is None
    )


def test_parse_push_event_handles_intercom_call_without_sound_markers() -> None:
    # Full family-14 incoming call triggers a ring even without soundType=2701.
    ring = parse_push_event(
        "DP2C1",
        {
            "alert": "Visitor at the door",
            "ext": {
                "channel_type": 14,
                "device_serial": "DP2C1",
                "calling_id": "call-100",
                "calling_type": 1,
                "calling_status": 1,
                "channel_no": 1,
                "time": "2026-12-26 12:00:00",
            },
        },
    )
    assert ring is not None
    assert ring.event_type == "ring"
    assert ring.code == "1"
    assert ring.event_id == "call:call-100"
    assert ring.calling_type == 1
    assert ring.calling_status == 1
    assert ring.as_event_attributes()["calling_type"] == 1
    assert ring.as_event_attributes()["calling_status"] == 1

    # Hangup/cancel (calling_status == 2) does NOT ring even if soundType is echoed.
    hangup = parse_push_event(
        "DP2C1",
        {
            "soundType": 2701,
            "sound": "doorbell_ring",
            "ext": {
                "channel_type": 14,
                "device_serial": "DP2C1",
                "calling_id": "call-100",
                "calling_type": 1,
                "calling_status": 2,
            },
        },
    )
    assert hangup is None


def test_parse_push_event_handles_leave_message_and_ignores_device_and_system() -> None:
    leave = parse_push_event(
        "DP2C1",
        {
            "alert": "Visitor left a message",
            "ext": {
                "channel_type": "2",
                "device_serial": "DP2C1",
                "channel_no": 1,
                "leave_event_code": 1001,
                "leave_id": "lv-42",
                "leave_length": 15,
                "time": "2026-12-26 12:05:00",
            },
        },
    )
    assert leave is not None
    assert leave.event_type == "leave_message"
    assert leave.code == "1001"
    assert leave.event_id == "leave:lv-42"
    assert leave.leave_length == 15
    assert leave.is_motion is False
    assert leave.as_event_attributes()["leave_length"] == 15

    # Device updates (family 3) and system messages (family 4) are not alarms.
    assert (
        parse_push_event(
            "IPC1",
            {
                "ext": {
                    "channel_type": "3",
                    "device_serial": "IPC1",
                    "device_event_code": 2001,
                    "time": "2026-12-26 12:06:00",
                }
            },
        )
        is None
    )
    assert (
        parse_push_event(
            "IPC1",
            {
                "ext": {
                    "channel_type": "4",
                    "device_serial": "IPC1",
                    "system_event_code": 3001,
                }
            },
        )
        is None
    )


def test_parse_push_event_rejects_malformed_channel_type_and_non_ascii_codes() -> None:
    assert (
        parse_push_event(
            "IPC1",
            {
                "alert": "Bad family",
                "ext": {
                    "channel_type": "abc",
                    "device_serial": "IPC1",
                    "alert_type_code": 10002,
                },
            },
        )
        is None
    )
    assert (
        parse_push_event(
            "IPC1",
            {
                "alert": "Negative family",
                "ext": {
                    "channel_type": -1,
                    "device_serial": "IPC1",
                    "alert_type_code": 10002,
                },
            },
        )
        is None
    )
    # Non-ASCII digits must not be treated as soundType 2701.
    alarm = parse_push_event(
        "DP2C1",
        {
            "soundType": "٢٧٠١",
            "ext": {
                "channel_type": 1,
                "device_serial": "DP2C1",
                "alert_type_code": 10002,
            },
        },
    )
    assert alarm is not None
    assert alarm.event_type == "alarm"


def test_parse_device_status_handles_switch_defence_and_v3_lock_status() -> None:
    sw = parse_device_status(
        {
            "ext": {
                "x-type": "devStatus",
                "deviceSerial": "IPC1",
                "localIndex": "0",
                "key": "switch_3",
                "value": True,
            }
        }
    )
    assert sw is not None
    assert sw.serial == "IPC1"
    assert sw.switch_id == 3
    assert sw.switch_enabled is True
    assert sw.defence_enabled is None
    assert sw.lock_status is None

    defence = parse_device_status(
        {
            "ext": {
                "x-type": "devStatus",
                "deviceSerial": "IPC1",
                "localIndex": "0",
                "key": "defence_setting",
                "value": {"status": 0},
            }
        }
    )
    assert defence is not None
    assert defence.serial == "IPC1"
    assert defence.defence_enabled is False

    lock = parse_device_status(
        {
            "ext": {
                "x-type": "devStatus",
                "version": "v3",
                "deviceSerial": "HP7",
                "localIndex": "0",
                "key": "lock_status",
                "value": '{"door": 1, "lock": 2, "signal": 80}',
            }
        }
    )
    assert lock is not None
    assert lock.serial == "HP7"
    assert lock.lock_status == {"channel": 0, "door": 1, "lock": 2, "signal": 80}

    # Conflicting envelope serial is rejected.
    assert (
        parse_device_status(
            {
                "deviceSerial": "OTHER",
                "ext": {
                    "x-type": "devStatus",
                    "deviceSerial": "IPC1",
                    "localIndex": "0",
                    "key": "switch_3",
                    "value": True,
                },
            }
        )
        is None
    )


def test_is_doorbell_camera_covers_doorbell_cateye_and_capabilities() -> None:
    assert is_doorbell_camera({"device_category": "BDoorBell"}) is True
    assert is_doorbell_camera({"device_category": "CatEye"}) is True
    assert is_doorbell_camera({"device_category": "IPC", "supportExt": {"101": "1"}}) is True
    assert is_doorbell_camera({"device_category": "IPC", "supportExt": {}}) is False


# ---------------------------------------------------------------------------
# Token store & config flow tests
# ---------------------------------------------------------------------------


async def test_token_store_migrates_persists_from_worker_and_removes(hass) -> None:
    entry = _cloud_entry(with_channel99_token=True)
    entry.add_to_hass(hass)

    store = TokenStore(hass, entry)
    loaded = await store.async_load_or_migrate()
    assert loaded[CONF_SESSION_ID] == "sid-c99"
    assert has_push_login(loaded) is True
    # Full token was moved out of entry.data into private storage.
    assert CONF_TOKEN not in entry.data

    # Synchronous persistence from a worker thread writes through to storage.
    updated = {**loaded, "push_state": {"device_id": "deadbeef", "phase": "authenticated"}}
    await hass.async_add_executor_job(store.save_from_worker, updated)
    reloaded = await TokenStore(hass, entry).async_load()
    assert reloaded is not None
    assert reloaded["push_state"]["device_id"] == "deadbeef"

    # Calling save_from_worker directly on the HA loop is rejected.
    with pytest.raises(RuntimeError):
        store.save_from_worker(updated)

    await store.async_close()
    with pytest.raises(OSError):
        await hass.async_add_executor_job(store.save_from_worker, updated)

    await store.async_remove()
    assert await TokenStore(hass, entry).async_load() is None


def test_validate_and_create_auth_uses_enable_channel99_and_closes_session() -> None:
    fake_client = MagicMock()
    fake_client.enable_channel99.return_value = copy.deepcopy(CHANNEL99_TOKEN)

    with patch(
        "custom_components.ezviz_rtsp.config_flow.EzvizClient",
        return_value=fake_client,
    ) as client_cls:
        result = _validate_and_create_auth(
            {
                "username": "owner@example.com",
                "password": "secret",
                "url": "apiieu.ezvizlife.com",
                CONF_FEATURE_CODE: FEATURE_CODE,
            },
            "012345",
        )

    client_cls.assert_called_once_with(
        "owner@example.com",
        "secret",
        "apiieu.ezvizlife.com",
        25,
        feature_code=FEATURE_CODE,
    )
    fake_client.enable_channel99.assert_called_once_with(sms_code="012345")
    fake_client.close_session.assert_called_once()
    assert result[CONF_TOKEN]["push_profile"] == ANDROID_PROFILE.name


async def test_config_flow_preserves_feature_code_across_mfa(hass) -> None:
    flow = EzvizConfigFlow()
    flow.hass = hass
    flow.context = {"source": "user"}

    seen_feature_codes: list[str] = []

    def _fake_validate(data: dict[str, Any], sms_code=None) -> dict[str, Any]:
        fc = data.get(CONF_FEATURE_CODE)
        assert isinstance(fc, str) and len(fc) == 32
        seen_feature_codes.append(fc)
        if sms_code is None:
            raise EzvizAuthVerificationCode("MFA required")
        return {
            CONF_SESSION_ID: "sid",
            CONF_RFSESSION_ID: "rf",
            CONF_URL: "apiieu.ezvizlife.com",
            CONF_TYPE: ATTR_TYPE_CLOUD,
            CONF_TOKEN: {**CHANNEL99_TOKEN, CONF_FEATURE_CODE: fc},
        }

    with patch(
        "custom_components.ezviz_rtsp.config_flow._validate_and_create_auth",
        side_effect=_fake_validate,
    ):
        step1 = await flow.async_step_user(
            {
                "username": "owner@example.com",
                "password": "secret",
                "url": "apiieu.ezvizlife.com",
            }
        )
        assert step1["type"] == "form"
        assert step1["step_id"] == "mfa"

        step2 = await flow.async_step_mfa({"mfa_code": "123456"})
        assert step2["type"] == "create_entry"

    assert len(seen_feature_codes) == 2
    assert seen_feature_codes[0] == seen_feature_codes[1]


# ---------------------------------------------------------------------------
# End-to-end Home Assistant integration tests
# ---------------------------------------------------------------------------


async def test_legacy_entry_keeps_polling_and_requests_reauth(hass) -> None:
    entry = _cloud_entry(with_channel99_token=False)
    entry.add_to_hass(hass)

    with patch.object(entry, "async_start_reauth") as start_reauth:
        await _setup_entry(hass, entry)

    assert len(_FakePushClient.instances) == 1
    assert _FakePushClient.instances[0].mqtt is None
    start_reauth.assert_called_once_with(hass)

    assert await hass.config_entries.async_unload(entry.entry_id)


async def test_channel99_push_delivers_instant_doorbell_and_motion_events(hass) -> None:
    entry = _cloud_entry(with_channel99_token=True)
    entry.add_to_hass(hass)
    await _setup_entry(hass, entry)

    client = _FakePushClient.instances[0]
    assert client.feature_code == FEATURE_CODE
    assert client.on_token_updated is not None
    assert client.mqtt is not None
    assert client.mqtt.connect_calls == 1

    # DP2C (CatEye) gets both alarm and doorbell event entities; IPC gets only alarm.
    ent_reg = er.async_get(hass)
    dp2c_doorbell_id = ent_reg.async_get_entity_id("event", DOMAIN, "DP2C1_doorbell")
    dp2c_alarm_id = ent_reg.async_get_entity_id("event", DOMAIN, "DP2C1_alarm")
    ipc_alarm_id = ent_reg.async_get_entity_id("event", DOMAIN, "IPC1_alarm")
    ipc_doorbell_id = ent_reg.async_get_entity_id("event", DOMAIN, "IPC1_doorbell")
    assert dp2c_doorbell_id is not None
    assert dp2c_alarm_id is not None
    assert ipc_alarm_id is not None
    assert ipc_doorbell_id is None

    doorbell_state = hass.states.get(dp2c_doorbell_id)
    assert doorbell_state is not None
    assert doorbell_state.attributes["device_class"] == EventDeviceClass.DOORBELL

    bus_events = []
    hass.bus.async_listen(EVENT_PUSH, lambda ev: bus_events.append(ev.data))

    # Deliver a DP2C doorbell ring from a separate thread (just like paho/channel-99).
    ring_payload = {
        "alert": "Doorbell ring",
        "soundType": 2701,
        "sound": "doorbell_ring",
        "ext": {
            "channel_type": 14,
            "device_serial": "DP2C1",
            "calling_id": "call-1",
            "calling_status": 1,
            "time": "2026-12-23 11:50:00",
            "image": "https://img.example/dp2c_ring1.jpg",
        },
    }
    thread = Thread(target=client.mqtt.on_message_callback, args=(ring_payload,))
    thread.start()
    thread.join()
    await hass.async_block_till_done()

    # 1) HA bus event fired with resolved HA device_id.
    dev_reg = dr.async_get(hass)
    dp2c_device = dev_reg.async_get_device_by_identifier(
        (DOMAIN, "DP2C1"), entry.entry_id
    )
    assert dp2c_device is not None
    assert len(bus_events) == 1
    assert bus_events[0]["device_id"] == dp2c_device.id
    assert bus_events[0]["soundType"] == 2701

    # 2) Coordinator merged alarm code & picture immediately, without triggering Motion.
    code_entity_id = ent_reg.async_get_entity_id(
        "sensor", DOMAIN, "DP2C1_Front Door.last_alarm_type_code"
    )
    motion_entity_id = ent_reg.async_get_entity_id(
        "binary_sensor", DOMAIN, "DP2C1_Front Door.Motion_Trigger"
    )
    assert code_entity_id is not None
    assert motion_entity_id is not None
    assert hass.states.get(code_entity_id).state == "2701"
    assert hass.states.get(motion_entity_id).state == "off"
    assert entry.runtime_data.data["DP2C1"]["last_alarm_pic"] == "https://img.example/dp2c_ring1.jpg"

    # 3) Both doorbell and alarm event entities triggered with event_type="ring".
    first_ring_state = hass.states.get(dp2c_doorbell_id)
    assert first_ring_state.attributes[ATTR_EVENT_TYPE] == "ring"
    assert first_ring_state.attributes["code"] == "2701"
    assert hass.states.get(dp2c_alarm_id).attributes[ATTR_EVENT_TYPE] == "ring"

    # 4) Duplicate delivery with the same calling_id does not re-trigger the entity.
    first_ts = first_ring_state.state
    await asyncio.sleep(0.01)
    client.mqtt.on_message_callback(ring_payload)
    await hass.async_block_till_done()
    assert hass.states.get(dp2c_doorbell_id).state == first_ts

    # 5) A second ring with a new calling_id updates the EventEntity timestamp even
    # though last_alarm_type_code stays "2701".
    ring_payload_2 = copy.deepcopy(ring_payload)
    ring_payload_2["ext"]["calling_id"] = "call-2"
    await asyncio.sleep(0.01)
    client.mqtt.on_message_callback(ring_payload_2)
    await hass.async_block_till_done()
    assert hass.states.get(dp2c_doorbell_id).state != first_ts

    # 6) Motion push on regular camera sets Motion_Trigger and fires alarm event.
    client.mqtt.on_message_callback(
        {
            "alert": "Motion detected",
            "ext": {
                "channel_type": 1,
                "device_serial": "IPC1",
                "alert_type_code": 10002,
                "time": "2026-12-23 11:51:00",
                "image": "https://img.example/ipc_motion.jpg",
                "msgId": "ipc-m1",
            },
        }
    )
    await hass.async_block_till_done()

    ipc_motion_id = ent_reg.async_get_entity_id(
        "binary_sensor", DOMAIN, "IPC1_Backyard.Motion_Trigger"
    )
    assert hass.states.get(ipc_motion_id).state == "on"
    assert hass.states.get(ipc_alarm_id).attributes[ATTR_EVENT_TYPE] == "alarm"

    # 7) devStatus switch/defence updates merge into coordinator & switches immediately
    #    without firing ezviz_rtsp_push_event.
    before_count = len(bus_events)
    light_switch_id = ent_reg.async_get_entity_id(
        "switch", DOMAIN, "IPC1_Backyard.LIGHT"
    )
    assert light_switch_id is not None
    assert hass.states.get(light_switch_id).state == "off"

    client.mqtt.on_message_callback(
        {
            "ext": {
                "x-type": "devStatus",
                "deviceSerial": "IPC1",
                "localIndex": "0",
                "key": "switch_3",
                "value": True,
            }
        }
    )
    client.mqtt.on_message_callback(
        {
            "ext": {
                "x-type": "devStatus",
                "deviceSerial": "IPC1",
                "localIndex": "0",
                "key": "defence_setting",
                "value": {"status": 0},
            }
        }
    )
    await hass.async_block_till_done()
    assert len(bus_events) == before_count
    assert hass.states.get(light_switch_id).state == "on"
    assert entry.runtime_data.data["IPC1"]["alarm_notify"] is False

    # 7a) v3 lock_status devStatus emits ezviz_rtsp_push_event with normalized codes.
    client.mqtt.on_message_callback(
        {
            "ext": {
                "x-type": "devStatus",
                "version": "v3",
                "deviceSerial": "DP2C1",
                "localIndex": "0",
                "key": "lock_status",
                "value": {"door": 0, "lock": 1},
            }
        }
    )
    await hass.async_block_till_done()
    assert len(bus_events) == before_count + 1
    assert bus_events[-1]["device_id"] == dp2c_device.id
    assert bus_events[-1]["lock_status"] == {"channel": 0, "door": 0, "lock": 1}

    # 7b) Leave message (family 2) triggers leave_message event without clobbering
    #     last_alarm_pic or Motion_Trigger.
    prev_dp2c_pic = entry.runtime_data.data["DP2C1"]["last_alarm_pic"]
    client.mqtt.on_message_callback(
        {
            "alert": "Visitor left a message",
            "ext": {
                "channel_type": "2",
                "device_serial": "DP2C1",
                "channel_no": 1,
                "leave_event_code": 1001,
                "leave_id": "leave-7",
                "leave_length": 12,
                "time": "2026-12-26 12:10:00",
            },
        }
    )
    await hass.async_block_till_done()
    assert hass.states.get(dp2c_alarm_id).attributes[ATTR_EVENT_TYPE] == "leave_message"
    assert hass.states.get(dp2c_alarm_id).attributes["leave_length"] == 12
    assert hass.states.get(motion_entity_id).state == "off"
    assert entry.runtime_data.data["DP2C1"]["last_alarm_pic"] == prev_dp2c_pic

    # 7c) Device update (family 3) and system message (family 4) fire ezviz_rtsp_push_event
    #     with resolved device_id without triggering alarm/motion.
    bus_before_fam34 = len(bus_events)
    client.mqtt.on_message_callback(
        {
            "ext": {
                "channel_type": "3",
                "device_serial": "IPC1",
                "device_event_code": 2001,
                "time": "2026-12-26 12:11:00",
            }
        }
    )
    client.mqtt.on_message_callback(
        {
            "ext": {
                "channel_type": "4",
                "device_serial": "IPC1",
                "system_event_code": 3001,
            }
        }
    )
    await hass.async_block_till_done()
    assert len(bus_events) == bus_before_fam34 + 2
    assert bus_events[-2]["ext"]["device_event_code"] == 2001
    assert bus_events[-1]["ext"]["system_event_code"] == 3001

    # 7d) Conflicting envelope/ext device serials are dropped without updating state.
    bus_before_conflict = len(bus_events)
    client.mqtt.on_message_callback(
        {
            "deviceSerial": "DP2C1",
            "alert": "Motion detected",
            "ext": {
                "channel_type": 1,
                "device_serial": "IPC1",
                "alert_type_code": 10002,
                "image": "https://img.example/wrong_cam.jpg",
                "msgId": "conflict-bus",
            },
        }
    )
    await hass.async_block_till_done()
    assert len(bus_events) == bus_before_conflict
    assert entry.runtime_data.data["IPC1"]["last_alarm_pic"] == "https://img.example/ipc_motion.jpg"

    # 8) Unload cleanly stops MQTT and closes the HTTP session.
    assert await hass.config_entries.async_unload(entry.entry_id)
    assert client.mqtt.stop_calls == 1
    assert client.closed is True


@pytest.mark.parametrize(
    "message",
    [
        "Channel-99 session expired; reauthentication required",
        "Channel-99 session rejected after refresh; reauthentication required",
    ],
)
async def test_fatal_auth_push_error_triggers_reauth_without_breaking_setup(
    hass, message: str
) -> None:
    _FakePushClient.connect_error = EzvizPushFatalError(message)
    entry = _cloud_entry(with_channel99_token=True)
    entry.add_to_hass(hass)

    with patch.object(entry, "async_start_reauth") as start_reauth:
        await _setup_entry(hass, entry)

    start_reauth.assert_called_once_with(hass)
    # Coordinator remains healthy despite push stopping.
    assert entry.runtime_data.last_update_success is True
    assert isinstance(entry.runtime_data.push_manager, EzvizPushManager)

    assert await hass.config_entries.async_unload(entry.entry_id)


async def test_fresh_channel99_skips_immediate_refresh_but_reload_refreshes(hass) -> None:
    entry = _cloud_entry(with_channel99_token=True)
    entry.add_to_hass(hass)
    await _setup_entry(hass, entry)

    # Right after fresh login/reauth, enable_channel99() already fetched a valid
    # session and service_urls, so setup skips a redundant refresh call.
    first_client = _FakePushClient.instances[0]
    assert first_client.login_calls == 0

    # On a subsequent restart/reload (loaded from TokenStore), login() runs.
    assert await hass.config_entries.async_unload(entry.entry_id)
    await _setup_entry(hass, entry)
    second_client = _FakePushClient.instances[1]
    assert second_client.login_calls == 1

    assert await hass.config_entries.async_unload(entry.entry_id)


async def test_initial_registration_rejection_retries_once_when_push_state_empty(
    hass, caplog: pytest.LogCaptureFixture
) -> None:
    entry = _cloud_entry(with_channel99_token=True)
    entry.add_to_hass(hass)

    with (
        patch("custom_components.ezviz_rtsp.push.PUSH_HEALTH_SECONDS", 0.01),
        patch("custom_components.ezviz_rtsp.push.PUSH_REGISTRATION_RETRY_SECONDS", 0.01),
    ):
        await _setup_entry(hass, entry)
        client = _FakePushClient.instances[0]
        first_mqtt = client.mqtt_clients[0]
        first_mqtt.health_error = EzvizPushFatalError("Channel-99 registration rejected")

        # Wait for health check to observe the rejection and perform the single retry.
        for _ in range(50):
            if len(client.mqtt_clients) >= 2 and client.mqtt_clients[1].connect_calls == 1:
                break
            await asyncio.sleep(0.01)

        assert len(client.mqtt_clients) == 2
        assert first_mqtt.stop_calls == 1
        assert client.mqtt_clients[1].connect_calls == 1
        assert "Channel-99 registration rejected" in caplog.text

        # A second rejection does NOT loop forever; it stops and logs the message.
        second_mqtt = client.mqtt_clients[1]
        second_mqtt.health_error = EzvizPushFatalError("Channel-99 registration rejected")
        for _ in range(50):
            if second_mqtt.stop_calls >= 1:
                break
            await asyncio.sleep(0.01)

        assert second_mqtt.stop_calls == 1
        assert len(client.mqtt_clients) == 2
        assert "EZVIZ push stopped (EzvizPushFatalError: Channel-99 registration rejected)" in caplog.text

        assert await hass.config_entries.async_unload(entry.entry_id)


async def test_reauth_prefers_handoff_api_url_from_token_store(hass) -> None:
    entry = _cloud_entry(with_channel99_token=False)
    entry.add_to_hass(hass)

    # Simulate a token refresh handoff that persisted a new regional api_url.
    await TokenStore(hass, entry).async_save(
        {**CHANNEL99_TOKEN, "api_url": "apiisgp.ezvizlife.com"}
    )

    flow = EzvizConfigFlow()
    flow.hass = hass
    flow.handler = DOMAIN
    flow.context = {"source": "reauth", "entry_id": entry.entry_id}

    seen_urls: list[str] = []

    def _fake_validate(data: dict[str, Any], sms_code=None) -> dict[str, Any]:
        seen_urls.append(data[CONF_URL])
        return {
            CONF_SESSION_ID: "sid-new",
            CONF_RFSESSION_ID: "rf-new",
            CONF_URL: data[CONF_URL],
            CONF_TYPE: ATTR_TYPE_CLOUD,
            CONF_TOKEN: {**CHANNEL99_TOKEN, "api_url": data[CONF_URL]},
        }

    with (
        patch(
            "custom_components.ezviz_rtsp.config_flow._validate_and_create_auth",
            side_effect=_fake_validate,
        ),
        patch.object(hass.config_entries, "async_reload", return_value=True),
    ):
        result = await flow.async_step_reauth_confirm(
            {"username": "owner@example.com", "password": "secret"}
        )

    assert result["type"] == "abort"
    assert result["reason"] == "reauth_successful"
    assert seen_urls == ["apiisgp.ezvizlife.com"]
