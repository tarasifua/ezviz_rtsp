"""Config flow for EZVIZ."""

import functools
import logging
import secrets
from collections.abc import Mapping
from typing import TYPE_CHECKING, Any, override

import probatio
from homeassistant.config_entries import (
    ConfigEntry,
    ConfigFlow,
    ConfigFlowResult,
    OptionsFlowWithReload,
)
from homeassistant.const import (
    CONF_CUSTOMIZE,
    CONF_IP_ADDRESS,
    CONF_PASSWORD,
    CONF_TIMEOUT,
    CONF_TYPE,
    CONF_URL,
    CONF_USERNAME,
)
from homeassistant.core import callback
from homeassistant.helpers.selector import (
    BooleanSelector,
    NumberSelector,
    NumberSelectorConfig,
    NumberSelectorMode,
    SelectOptionDict,
    SelectSelector,
    SelectSelectorConfig,
    SelectSelectorMode,
    TextSelector,
    TextSelectorConfig,
    TextSelectorType,
)

from .const import (
    ATTR_SERIAL,
    ATTR_TYPE_CAMERA,
    ATTR_TYPE_CLOUD,
    CONF_AUTO_SNAPSHOT,
    CONF_CODE,
    CONF_CODES,
    CONF_FEATURE_CODE,
    CONF_FFMPEG_ARGUMENTS,
    CONF_LINGER,
    CONF_MAX_SESSION,
    CONF_MFA,
    CONF_RECORDINGS_KEEP_DAYS,
    CONF_RFSESSION_ID,
    CONF_SERIAL,
    CONF_SESSION_ID,
    CONF_SNAPSHOT_INTERVAL,
    CONF_STREAM_ENABLED,
    CONF_STREAM_TOKEN,
    CONF_TOKEN,
    CONF_TRANSCODE,
    DEFAULT_AUTO_SNAPSHOT,
    DEFAULT_CAMERA_USERNAME,
    DEFAULT_FFMPEG_ARGUMENTS,
    DEFAULT_RECORDINGS_KEEP_DAYS,
    DEFAULT_SNAPSHOT_INTERVAL,
    DEFAULT_TIMEOUT,
    DOMAIN,
    EU_URL,
    RUSSIA_URL,
)
from .coordinator import EzvizConfigEntry
from .live import LINGER, MAX_SESSION, uses_cloud_stream
from .pyezvizapi.client import EzvizClient
from .pyezvizapi.exceptions import (
    AuthTestResultFailed,
    DeviceException,
    EzvizAuthVerificationCode,
    HTTPError,
    InvalidHost,
    InvalidURL,
    PyEzvizError,
)
from .pyezvizapi.test_cam_rtsp import TestRTSPAuth
from .tokens import TokenStore, legacy_token_from_entry

# A form-only field: it is not stored, it just asks for a new token on save.
CONF_ROTATE_TOKEN = "rotate_token"
# A form-only field: asks the EZVIZ cloud for the camera's encryption key
# (with a two-step verification prompt when the account requires one).
CONF_FETCH_KEY = "fetch_key"

_LOGGER = logging.getLogger(__name__)
DEFAULT_OPTIONS = {
    CONF_FFMPEG_ARGUMENTS: DEFAULT_FFMPEG_ARGUMENTS,
    CONF_TIMEOUT: DEFAULT_TIMEOUT,
}


def _validate_and_create_auth(
    data: dict, sms_code: str | int | None = None
) -> dict[str, Any]:
    """Try to login to EZVIZ cloud account with channel-99 push and return token.

    ``sms_code`` is the verification code EZVIZ sent when the account has
    two-step verification on; ``None`` on the first attempt.
    """
    feature_code = data.get(CONF_FEATURE_CODE) or secrets.token_hex(16)
    ezviz_client = EzvizClient(
        data[CONF_USERNAME],
        data[CONF_PASSWORD],
        data[CONF_URL],
        data.get(CONF_TIMEOUT, DEFAULT_TIMEOUT),
        feature_code=feature_code,
    )

    try:
        ezviz_token = ezviz_client.enable_channel99(sms_code=sms_code)
    finally:
        ezviz_client.close_session()

    return {
        CONF_SESSION_ID: ezviz_token[CONF_SESSION_ID],
        CONF_RFSESSION_ID: ezviz_token[CONF_RFSESSION_ID],
        CONF_URL: ezviz_token["api_url"],
        CONF_TYPE: ATTR_TYPE_CLOUD,
        CONF_TOKEN: dict(ezviz_token),
    }


def _test_camera_rtsp_creds(data: dict) -> None:
    """Try DESCRIBE on RTSP camera with credentials."""

    test_rtsp = TestRTSPAuth(
        data[CONF_IP_ADDRESS], data[CONF_USERNAME], data[CONF_PASSWORD]
    )

    test_rtsp.main()


class EzvizConfigFlow(ConfigFlow, domain=DOMAIN):
    """Handle a config flow for EZVIZ."""

    VERSION = 1

    ip_address: str
    username: str | None
    password: str | None
    unique_id: str
    # The sign-in waiting for the MFA code EZVIZ sent, if any.
    _mfa_data: dict[str, Any] | None = None
    _mfa_action: str = "create"

    async def _validate_and_create_camera_rtsp(self, data: dict) -> ConfigFlowResult:
        """Try DESCRIBE on RTSP camera with credentials."""
        cloud_entry = await self._async_cloud_entry()
        if cloud_entry is None:
            return self.async_abort(reason="ezviz_cloud_account_missing")

        coordinator = getattr(cloud_entry, "runtime_data", None)
        if coordinator is not None and hasattr(coordinator, "ezviz_client"):
            live_client = coordinator.ezviz_client

            def _wake_and_test() -> None:
                live_client.get_detection_sensibility(data[ATTR_SERIAL])
                _test_camera_rtsp_creds(data)

            await self.hass.async_add_executor_job(_wake_and_test)
        else:
            saved_token = await TokenStore(self.hass, cloud_entry).async_load()
            ezviz_token = saved_token or legacy_token_from_entry(cloud_entry)
            if ezviz_token.get(CONF_SESSION_ID) is None:
                return self.async_abort(reason="ezviz_cloud_account_missing")

            ezviz_timeout = cloud_entry.options.get(CONF_TIMEOUT, DEFAULT_TIMEOUT)
            ezviz_client = EzvizClient(
                token=ezviz_token,
                timeout=ezviz_timeout,
                feature_code=ezviz_token.get(CONF_FEATURE_CODE),
            )

            def _login_wake_and_test() -> None:
                try:
                    ezviz_client.login()
                    ezviz_client.get_detection_sensibility(data[ATTR_SERIAL])
                    _test_camera_rtsp_creds(data)
                finally:
                    ezviz_client.close_session()

            await self.hass.async_add_executor_job(_login_wake_and_test)

        return self.async_create_entry(
            title=data[ATTR_SERIAL],
            data={
                CONF_USERNAME: data[CONF_USERNAME],
                CONF_PASSWORD: data[CONF_PASSWORD],
                CONF_TYPE: ATTR_TYPE_CAMERA,
            },
            options=DEFAULT_OPTIONS,
        )

    @staticmethod
    @callback
    @override
    def async_get_options_flow(
        config_entry: EzvizConfigEntry,
    ) -> EzvizOptionsFlowHandler:
        """Get the options flow for this handler."""
        return EzvizOptionsFlowHandler()

    @override
    async def async_step_user(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Handle a flow initiated by the user."""

        # Check if EZVIZ cloud account is present in entry config,
        # abort if already configured.
        for item in self._async_current_entries():
            if item.data.get(CONF_TYPE) == ATTR_TYPE_CLOUD:
                return self.async_abort(reason="already_configured_account")

        errors = {}
        auth_data = {}

        if user_input is not None:
            await self.async_set_unique_id(user_input[CONF_USERNAME])
            self._abort_if_unique_id_configured()

            if user_input[CONF_URL] == CONF_CUSTOMIZE:
                self.username = user_input[CONF_USERNAME]
                self.password = user_input[CONF_PASSWORD]
                return await self.async_step_user_custom_url()

            login_input = {**user_input, CONF_FEATURE_CODE: secrets.token_hex(16)}
            try:
                auth_data = await self.hass.async_add_executor_job(
                    _validate_and_create_auth, login_input
                )

            except InvalidURL:
                errors["base"] = "invalid_host"

            except InvalidHost:
                errors["base"] = "cannot_connect"

            except EzvizAuthVerificationCode:
                self._mfa_data = login_input
                self._mfa_action = "create"
                return await self.async_step_mfa()

            except PyEzvizError:
                errors["base"] = "invalid_auth"

            except Exception:
                _LOGGER.exception("Unexpected exception")
                return self.async_abort(reason="unknown")

            else:
                return self.async_create_entry(
                    title=login_input[CONF_USERNAME],
                    data=auth_data,
                    options=DEFAULT_OPTIONS,
                )

        data_schema = probatio.Schema(
            {
                probatio.Required(CONF_USERNAME): str,
                probatio.Required(CONF_PASSWORD): str,
                probatio.Required(CONF_URL, default=EU_URL): probatio.In(
                    [EU_URL, RUSSIA_URL, CONF_CUSTOMIZE]
                ),
            }
        )

        return self.async_show_form(
            step_id="user", data_schema=data_schema, errors=errors
        )

    async def async_step_user_custom_url(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Handle a flow initiated by the user for custom region url."""
        errors = {}
        auth_data = {}

        if user_input is not None:
            login_input = {
                **user_input,
                CONF_USERNAME: self.username,
                CONF_PASSWORD: self.password,
                CONF_FEATURE_CODE: secrets.token_hex(16),
            }

            try:
                auth_data = await self.hass.async_add_executor_job(
                    _validate_and_create_auth, login_input
                )

            except InvalidURL:
                errors["base"] = "invalid_host"

            except InvalidHost:
                errors["base"] = "cannot_connect"

            except EzvizAuthVerificationCode:
                self._mfa_data = login_input
                self._mfa_action = "create"
                return await self.async_step_mfa()

            except PyEzvizError:
                errors["base"] = "invalid_auth"

            except Exception:
                _LOGGER.exception("Unexpected exception")
                return self.async_abort(reason="unknown")

            else:
                return self.async_create_entry(
                    title=login_input[CONF_USERNAME],
                    data=auth_data,
                    options=DEFAULT_OPTIONS,
                )

        data_schema_custom_url = probatio.Schema(
            {
                probatio.Required(CONF_URL, default=EU_URL): str,
            }
        )

        return self.async_show_form(
            step_id="user_custom_url", data_schema=data_schema_custom_url, errors=errors
        )

    @override
    async def async_step_integration_discovery(
        self, discovery_info: dict[str, Any]
    ) -> ConfigFlowResult:
        """Handle a flow for discovered camera without rtsp config entry."""

        await self.async_set_unique_id(discovery_info[ATTR_SERIAL])
        self._abort_if_unique_id_configured()

        if TYPE_CHECKING:
            # A unique ID is passed in via the discovery info
            assert self.unique_id is not None
        self.context["title_placeholders"] = {ATTR_SERIAL: self.unique_id}
        self.ip_address = discovery_info[CONF_IP_ADDRESS]

        return await self.async_step_confirm()

    async def async_step_confirm(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Confirm and create entry from discovery step."""
        errors = {}

        if user_input is not None:
            user_input[ATTR_SERIAL] = self.unique_id
            user_input[CONF_IP_ADDRESS] = self.ip_address
            try:
                return await self._validate_and_create_camera_rtsp(user_input)

            except InvalidHost, InvalidURL:
                errors["base"] = "invalid_host"

            except (
                EzvizAuthVerificationCode,
                PyEzvizError,
                AuthTestResultFailed,
            ):
                errors["base"] = "invalid_auth"

            except Exception:
                _LOGGER.exception("Unexpected exception")
                return self.async_abort(reason="unknown")

        discovered_camera_schema = probatio.Schema(
            {
                probatio.Required(CONF_USERNAME, default=DEFAULT_CAMERA_USERNAME): str,
                probatio.Required(CONF_PASSWORD): str,
            }
        )

        return self.async_show_form(
            step_id="confirm",
            data_schema=discovered_camera_schema,
            errors=errors,
            description_placeholders={
                ATTR_SERIAL: self.unique_id,
                CONF_IP_ADDRESS: self.ip_address,
            },
        )

    async def _async_cloud_entry(self) -> ConfigEntry | None:
        """The configured cloud account entry, if any."""
        for item in self._async_current_entries():
            if item.data.get(CONF_TYPE) == ATTR_TYPE_CLOUD:
                return item
        return None

    async def async_step_mfa(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Ask for the code EZVIZ sent by e-mail or SMS to finish signing in."""
        if self._mfa_data is None:
            return self.async_abort(reason="unknown")

        errors: dict[str, str] = {}
        if user_input is not None:
            code = str(user_input.get(CONF_MFA, "")).strip()
            if not code or not code.isascii() or not code.isdigit():
                errors["base"] = "invalid_mfa"
            else:
                try:
                    auth_data = await self.hass.async_add_executor_job(
                        _validate_and_create_auth, self._mfa_data, code
                    )
                except EzvizAuthVerificationCode:
                    errors["base"] = "invalid_mfa"
                except PyEzvizError:
                    errors["base"] = "invalid_auth"
                except Exception:
                    _LOGGER.exception("Unexpected exception")
                    return self.async_abort(reason="unknown")
                else:
                    action, data = self._mfa_action, self._mfa_data
                    self._mfa_data = None
                    if action == "reauth":
                        if (entry := await self._async_cloud_entry()) is None:
                            return self.async_abort(reason="ezviz_cloud_account_missing")
                        return self.async_update_reload_and_abort(entry, data=auth_data)
                    return self.async_create_entry(
                        title=data[CONF_USERNAME], data=auth_data, options=DEFAULT_OPTIONS
                    )

        return self.async_show_form(
            step_id="mfa",
            data_schema=probatio.Schema({probatio.Required(CONF_MFA): str}),
            description_placeholders={"username": self._mfa_data.get(CONF_USERNAME, "")},
            errors=errors,
        )

    async def async_step_reauth(
        self, entry_data: Mapping[str, Any]
    ) -> ConfigFlowResult:
        """Handle a flow for reauthentication with password."""

        return await self.async_step_reauth_confirm()

    async def async_step_reauth_confirm(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Handle a Confirm flow for reauthentication with password."""
        auth_data = {}
        errors = {}
        entry = None

        for item in self._async_current_entries():
            if item.data.get(CONF_TYPE) == ATTR_TYPE_CLOUD:
                self.context["title_placeholders"] = {ATTR_SERIAL: item.title}
                entry = await self.async_set_unique_id(item.title)

        if not entry:
            return self.async_abort(reason="ezviz_cloud_account_missing")

        if user_input is not None:
            # Prefer a newer regional api_url persisted by token refresh handoff.
            saved_token = await TokenStore(self.hass, entry).async_load()
            reauth_url = (
                saved_token.get("api_url")
                if isinstance(saved_token, Mapping) and saved_token.get("api_url")
                else entry.data[CONF_URL]
            )
            login_input = {
                **user_input,
                CONF_URL: reauth_url,
                CONF_FEATURE_CODE: secrets.token_hex(16),
            }

            try:
                auth_data = await self.hass.async_add_executor_job(
                    _validate_and_create_auth, login_input
                )

            except InvalidHost, InvalidURL:
                errors["base"] = "invalid_host"

            except EzvizAuthVerificationCode:
                self._mfa_data = login_input
                self._mfa_action = "reauth"
                return await self.async_step_mfa()

            except PyEzvizError, AuthTestResultFailed:
                errors["base"] = "invalid_auth"

            except Exception:
                _LOGGER.exception("Unexpected exception")
                return self.async_abort(reason="unknown")

            else:
                return self.async_update_reload_and_abort(
                    entry,
                    data=auth_data,
                )

        data_schema = probatio.Schema(
            {
                probatio.Required(CONF_USERNAME, default=entry.title): probatio.In(
                    [entry.title]
                ),
                probatio.Required(CONF_PASSWORD): str,
            }
        )

        return self.async_show_form(
            step_id="reauth_confirm",
            data_schema=data_schema,
            errors=errors,
        )


class EzvizOptionsFlowHandler(OptionsFlowWithReload):
    """Handle EZVIZ client options."""

    _key_serial: str | None = None
    _key_camera_name: str = ""

    async def async_step_init(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Show the options menu; each part saves on its own."""
        return self.async_show_menu(
            step_id="init",
            menu_options=[
                "general",
                "stream",
                "release",
                "snapshots",
                "recordings",
                "stream_address",
                "video",
                "codes",
            ],
        )

    async def async_step_general(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Request timeout and ffmpeg arguments."""
        if user_input is not None:
            return self.async_create_entry(
                title="", data={**self.config_entry.options, **user_input}
            )

        options = probatio.Schema(
            {
                probatio.Optional(
                    CONF_TIMEOUT,
                    default=self.config_entry.options.get(
                        CONF_TIMEOUT, DEFAULT_TIMEOUT
                    ),
                ): int,
                probatio.Optional(
                    CONF_FFMPEG_ARGUMENTS,
                    default=self.config_entry.options.get(
                        CONF_FFMPEG_ARGUMENTS, DEFAULT_FFMPEG_ARGUMENTS
                    ),
                ): str,
            }
        )

        return self.async_show_form(step_id="general", data_schema=options)

    async def async_step_codes(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Set or fetch the encryption key of a cloud camera, for encrypted video.

        Only cameras with video encryption turned on need one; the key decrypts
        the cloud live stream inside Home Assistant and never reaches a browser.
        """
        options = self.config_entry.options
        codes: dict[str, str] = dict(options.get(CONF_CODES, {}))
        errors: dict[str, str] = {}

        if user_input is not None:
            serial = user_input[CONF_SERIAL]
            if user_input.get(CONF_FETCH_KEY):
                client = getattr(
                    getattr(self.config_entry, "runtime_data", None),
                    "ezviz_client",
                    None,
                )
                if client is None:
                    errors["base"] = "cannot_connect"
                else:
                    try:
                        key = await self.hass.async_add_executor_job(
                            client.get_cam_key, serial
                        )
                    except EzvizAuthVerificationCode:
                        self._key_serial = serial
                        self._key_camera_name = self._camera_label(serial)
                        return await self.async_step_codes_mfa()
                    except DeviceException:
                        errors["base"] = "camera_unreachable"
                    except HTTPError:
                        errors["base"] = "cannot_connect"
                    except PyEzvizError as err:
                        _LOGGER.warning(
                            "Could not fetch encryption key for %s: %s", serial, err
                        )
                        errors["base"] = "key_fetch_failed"
                    else:
                        if isinstance(key, str) and key.strip():
                            codes[serial] = key.strip()
                            return self.async_create_entry(
                                title="", data={**options, CONF_CODES: codes}
                            )
                        errors["base"] = "key_fetch_failed"
            else:
                code = user_input.get(CONF_CODE, "").strip()
                if code:
                    codes[serial] = code
                else:
                    codes.pop(serial, None)
                return self.async_create_entry(
                    title="", data={**options, CONF_CODES: codes}
                )

        cameras = self._async_cloud_cameras()
        if not cameras:
            return self.async_abort(reason="no_cameras")
        device_options = [
            SelectOptionDict(
                value=serial,
                label=f"{name} ({serial})" + (" ✓" if serial in codes else ""),
            )
            for serial, name in cameras
        ]
        return self.async_show_form(
            step_id="codes",
            data_schema=probatio.Schema(
                {
                    probatio.Required(
                        CONF_SERIAL,
                        default=(user_input or {}).get(
                            CONF_SERIAL, device_options[0]["value"]
                        ),
                    ): SelectSelector(
                        SelectSelectorConfig(
                            options=device_options, mode=SelectSelectorMode.DROPDOWN
                        )
                    ),
                    probatio.Optional(CONF_CODE): TextSelector(
                        TextSelectorConfig(type=TextSelectorType.PASSWORD)
                    ),
                    probatio.Optional(
                        CONF_FETCH_KEY,
                        default=bool((user_input or {}).get(CONF_FETCH_KEY, False)),
                    ): BooleanSelector(),
                }
            ),
            errors=errors,
        )

    async def async_step_codes_mfa(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Finish fetching a camera's encryption key with the 2FA code from EZVIZ."""
        if self._key_serial is None:
            return self.async_abort(reason="unknown")

        serial = self._key_serial
        errors: dict[str, str] = {}
        if user_input is not None:
            mfa_code = str(user_input.get(CONF_MFA, "")).strip()
            client = getattr(
                getattr(self.config_entry, "runtime_data", None),
                "ezviz_client",
                None,
            )
            if not mfa_code:
                errors["base"] = "invalid_mfa"
            elif client is None:
                errors["base"] = "cannot_connect"
            else:
                try:
                    key = await self.hass.async_add_executor_job(
                        functools.partial(client.get_cam_key, serial, smscode=mfa_code)
                    )
                except EzvizAuthVerificationCode:
                    errors["base"] = "invalid_mfa"
                except DeviceException:
                    errors["base"] = "camera_unreachable"
                except HTTPError:
                    errors["base"] = "cannot_connect"
                except PyEzvizError as err:
                    _LOGGER.warning(
                        "Could not fetch encryption key for %s with 2FA code: %s",
                        serial,
                        err,
                    )
                    errors["base"] = "invalid_mfa"
                else:
                    if isinstance(key, str) and key.strip():
                        options = self.config_entry.options
                        codes: dict[str, str] = dict(options.get(CONF_CODES, {}))
                        codes[serial] = key.strip()
                        self._key_serial = None
                        self._key_camera_name = ""
                        return self.async_create_entry(
                            title="", data={**options, CONF_CODES: codes}
                        )
                    errors["base"] = "key_fetch_failed"

        return self.async_show_form(
            step_id="codes_mfa",
            data_schema=probatio.Schema({probatio.Required(CONF_MFA): str}),
            description_placeholders={"camera": self._key_camera_name or serial},
            errors=errors,
        )

    def _camera_label(self, serial: str) -> str:
        """Human-readable label for a camera serial in form descriptions."""
        data = getattr(getattr(self.config_entry, "runtime_data", None), "data", None) or {}
        name = data.get(serial, {}).get("name")
        return f"{name} ({serial})" if name else serial

    def _async_cloud_cameras(self) -> list[tuple[str, str]]:
        """The cloud-streamed cameras of the account, as (serial, name)."""
        data = getattr(getattr(self.config_entry, "runtime_data", None), "data", None) or {}
        return [
            (serial, value.get("name") or serial)
            for serial, value in data.items()
            if uses_cloud_stream(self.hass, serial)
        ]

    async def async_step_stream(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Cap how long one battery-camera live stream may run.

        The stream is stopped after this many seconds even if something is still
        watching, so a battery camera can never be left streaming. ``0`` removes
        the cap.
        """
        options = self.config_entry.options
        if user_input is not None:
            return self.async_create_entry(
                title="",
                data={
                    **options,
                    CONF_MAX_SESSION: int(user_input[CONF_MAX_SESSION]),
                },
            )
        return self.async_show_form(
            step_id="stream",
            data_schema=probatio.Schema(
                {
                    probatio.Optional(
                        CONF_MAX_SESSION,
                        default=options.get(CONF_MAX_SESSION, MAX_SESSION),
                    ): NumberSelector(
                        NumberSelectorConfig(
                            min=0,
                            max=3600,
                            step=30,
                            mode=NumberSelectorMode.BOX,
                            unit_of_measurement="s",
                        )
                    )
                }
            ),
        )

    async def async_step_release(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """How long to hold the stream open after the last viewer leaves.

        Holding it briefly means a quick re-play does not wake a battery camera
        again; ``0`` closes the camera at once.
        """
        options = self.config_entry.options
        if user_input is not None:
            return self.async_create_entry(
                title="",
                data={
                    **options,
                    CONF_LINGER: int(user_input[CONF_LINGER]),
                },
            )
        return self.async_show_form(
            step_id="release",
            data_schema=probatio.Schema(
                {
                    probatio.Optional(
                        CONF_LINGER,
                        default=options.get(CONF_LINGER, LINGER),
                    ): NumberSelector(
                        NumberSelectorConfig(
                            min=0,
                            max=300,
                            step=1,
                            mode=NumberSelectorMode.BOX,
                            unit_of_measurement="s",
                        )
                    )
                }
            ),
        )

    async def async_step_snapshots(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Automatic snapshots: whether the snapshot card may take a picture when
        it comes into view, and how often per camera at most.

        Explicit capture_picture calls (a button, a script) are not affected.
        """
        options = self.config_entry.options
        if user_input is not None:
            return self.async_create_entry(
                title="",
                data={
                    **options,
                    CONF_AUTO_SNAPSHOT: bool(user_input[CONF_AUTO_SNAPSHOT]),
                    CONF_SNAPSHOT_INTERVAL: int(user_input[CONF_SNAPSHOT_INTERVAL]),
                },
            )
        return self.async_show_form(
            step_id="snapshots",
            data_schema=probatio.Schema(
                {
                    probatio.Optional(
                        CONF_AUTO_SNAPSHOT,
                        default=options.get(CONF_AUTO_SNAPSHOT, DEFAULT_AUTO_SNAPSHOT),
                    ): BooleanSelector(),
                    probatio.Optional(
                        CONF_SNAPSHOT_INTERVAL,
                        default=options.get(
                            CONF_SNAPSHOT_INTERVAL, DEFAULT_SNAPSHOT_INTERVAL
                        ),
                    ): NumberSelector(
                        NumberSelectorConfig(
                            min=0,
                            max=86400,
                            step=30,
                            mode=NumberSelectorMode.BOX,
                            unit_of_measurement="s",
                        )
                    ),
                }
            ),
        )

    async def async_step_stream_address(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Show the token-guarded addresses other apps can read, and let the
        token be replaced.

        go2rtc, Frigate and friends read each cloud camera from these addresses.
        Reading one wakes the camera, so they are meant to be opened briefly.
        """
        options = self.config_entry.options
        if user_input is not None:
            data = dict(options)
            data[CONF_STREAM_ENABLED] = bool(user_input.get(CONF_STREAM_ENABLED, False))
            if user_input.get(CONF_ROTATE_TOKEN):
                data[CONF_STREAM_TOKEN] = secrets.token_urlsafe(24)
            return self.async_create_entry(title="", data=data)

        cameras = self._async_cloud_cameras()
        if not cameras:
            return self.async_abort(reason="no_cameras")
        token = options.get(CONF_STREAM_TOKEN) or ""
        enabled = bool(options.get(CONF_STREAM_ENABLED, False))
        base = (
            self.hass.config.internal_url
            or self.hass.config.external_url
            or "http://homeassistant:8123"
        ).rstrip("/")
        lines: list[str] = []
        for serial, name in cameras:
            lines.append(f"{name} ({serial})")
            lines.append(f"{base}/api/{DOMAIN}/live/{serial}?token={token}")
            lines.append(f"{base}/api/{DOMAIN}/mjpeg/{serial}?token={token}")
            lines.append("")
        return self.async_show_form(
            step_id="stream_address",
            data_schema=probatio.Schema(
                {
                    probatio.Optional(
                        CONF_STREAM_ENABLED, default=enabled
                    ): BooleanSelector(),
                    probatio.Optional(
                        CONF_ROTATE_TOKEN, default=False
                    ): BooleanSelector(),
                }
            ),
            description_placeholders={"addresses": "\n".join(lines).strip()},
        )

    async def async_step_video(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Re-encode the cloud live stream to H.264 for browsers without HEVC."""
        options = self.config_entry.options
        if user_input is not None:
            return self.async_create_entry(
                title="",
                data={**options, CONF_TRANSCODE: bool(user_input[CONF_TRANSCODE])},
            )
        return self.async_show_form(
            step_id="video",
            data_schema=probatio.Schema(
                {
                    probatio.Optional(
                        CONF_TRANSCODE, default=options.get(CONF_TRANSCODE, True)
                    ): BooleanSelector()
                }
            ),
        )

    async def async_step_recordings(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """How long this account's downloaded recordings are kept under media.

        A recording the card plays is saved as an MP4 in ``media/ezviz_rtsp``; this
        is how many days the clips of **this account's** cameras stay before they
        are swept (each account has its own setting). ``0`` keeps them until they
        are removed by hand.
        """
        options = self.config_entry.options
        if user_input is not None:
            return self.async_create_entry(
                title="",
                data={
                    **options,
                    CONF_RECORDINGS_KEEP_DAYS: int(user_input[CONF_RECORDINGS_KEEP_DAYS]),
                },
            )
        return self.async_show_form(
            step_id="recordings",
            data_schema=probatio.Schema(
                {
                    probatio.Optional(
                        CONF_RECORDINGS_KEEP_DAYS,
                        default=options.get(
                            CONF_RECORDINGS_KEEP_DAYS, DEFAULT_RECORDINGS_KEEP_DAYS
                        ),
                    ): NumberSelector(
                        NumberSelectorConfig(
                            min=0,
                            max=365,
                            step=1,
                            mode=NumberSelectorMode.BOX,
                            unit_of_measurement="d",
                        )
                    )
                }
            ),
        )
