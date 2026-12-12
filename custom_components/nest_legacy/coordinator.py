"""Data update coordinator for the Nest Legacy integration."""

import asyncio
from collections import OrderedDict
import logging
import random
import time
from typing import Any, NamedTuple, override

from aiohttp import ClientError
from google.protobuf.json_format import MessageToDict

from homeassistant.config_entries import ConfigEntry
from homeassistant.const import CONF_ACCESS_TOKEN
from homeassistant.core import HomeAssistant, callback
from homeassistant.exceptions import ConfigEntryAuthFailed, HomeAssistantError
from homeassistant.helpers import device_registry as dr
from homeassistant.helpers.aiohttp_client import async_create_clientsession
from homeassistant.helpers.update_coordinator import DataUpdateCoordinator, UpdateFailed

from .const import (
    CONF_ACCOUNT_TYPE,
    CONF_COOKIES,
    CONF_ENABLE_PROTOBUF_CAMERA,
    CONF_ENABLE_PROTOBUF_PROTECT,
    CONF_ENABLE_PROTOBUF_STRUCTURE,
    CONF_EVENT_POLL_INTERVAL,
    CONF_FIELD_TEST,
    CONF_ISSUE_TOKEN,
    DEFAULT_EVENT_POLL_INTERVAL,
    DOMAIN,
)
from .events import NEST_LEGACY_EVENT, activity_event_rank
from .pynest.client import NestClient
from .pynest.exceptions import (
    BadCredentialsException,
    EmptyResponseException,
    NonRetryablePynestException,
    NotAuthenticatedException,
    PynestException,
)
from .pynest.models import NestCamera, NestDevice, NestHeatLink, NestTempSensor
from .pynest.parser import NestParser
from .pynest.proto_pool import POOL
from .pynest.protobuf_gen.nest.trait import guest_pb2 as nest_guest_pb2

_LOGGER = logging.getLogger(__name__)

MAX_EVENT_AGE_SECONDS = 60
_MAX_PROCESSED_EVENTS = 1000
MAX_BACKOFF_SECONDS = 60
INITIAL_BACKOFF_SECONDS = 0.1
# A camera whose event channel keeps failing after a forced refresh is paused
# instead of being dropped for good: Nest answered code 7 for hours and the
# same camera started working again two days later, so the wait doubles up to
# the cap and a camera that never recovers costs one request an hour.
EVENT_PAUSE_INITIAL_SECONDS = 10 * 60
EVENT_PAUSE_MAX_SECONDS = 60 * 60


type NestConfigEntry = ConfigEntry[NestCoordinator]


class _SeenCameraEvent(NamedTuple):
    """Best classification already published for one camera event ID."""

    has_doorbell: bool
    activity_rank: int
    face_id: str | None
    face_name: str | None


def _get_device_serial(device_entry: dr.DeviceEntry) -> str | None:
    """Return the Nest serial number from a device entry's identifiers."""
    return next(
        (id_val for domain, id_val in device_entry.identifiers if domain == DOMAIN),
        None,
    )


class NestCoordinator(DataUpdateCoordinator[dict[str, NestDevice]]):
    """Manages fetching and processing Nest data."""

    config_entry: NestConfigEntry
    client: NestClient
    parser: NestParser

    def __init__(self, hass: HomeAssistant, entry: NestConfigEntry) -> None:
        """Initialize the coordinator."""
        super().__init__(
            hass,
            _LOGGER,
            name=DOMAIN,
            update_interval=None,  # This coordinator is push-based (except for events)
            config_entry=entry,
        )
        self.client = NestClient(
            async_create_clientsession(hass),
            field_test=entry.data.get(CONF_FIELD_TEST, False),
            enable_protobuf_structure=entry.options.get(
                CONF_ENABLE_PROTOBUF_STRUCTURE, False
            ),
            enable_protobuf_protect=entry.options.get(
                CONF_ENABLE_PROTOBUF_PROTECT, False
            ),
            enable_protobuf_camera=entry.options.get(
                CONF_ENABLE_PROTOBUF_CAMERA,
                entry.data.get(CONF_ACCOUNT_TYPE) == "google",
            ),
        )
        self.parser = NestParser()
        self._subscribe_task: asyncio.Task | None = None
        self._observe_task: asyncio.Task | None = None
        self._poll_task: asyncio.Task | None = None
        self._raw_data: dict[str, Any] = {}
        self._processed_events: OrderedDict[tuple[str, str], _SeenCameraEvent] = (
            OrderedDict()
        )
        # Cameras whose event poll already warned, so a persistent failure logs
        # once instead of on every cycle.
        self._event_poll_warned: set[str] = set()
        self._last_event_poll_success_time: float | None = None
        # Cameras whose event channel is paused, and how many times in a row.
        self._event_poll_paused_until: dict[str, float] = {}
        self._event_poll_backoff: dict[str, int] = {}
        self.first_protobuf_update_received = asyncio.Event()
        self._auth_lock = asyncio.Lock()
        self.subscriber_healthy = True
        self.observer_healthy = True
        self._subscriber_unavailable_logged = False
        self._observer_unavailable_logged = False

    def _update_coordinator_availability(self) -> None:
        """Update the coordinator's update success status based on connection states."""
        sub_active = (
            self._subscribe_task is not None and not self._subscribe_task.done()
        )
        obs_active = (
            self._observe_task is not None
            and not self._observe_task.done()
            and any(device.is_protobuf for device in self.data.values())
        )

        any_stream_active = sub_active or obs_active
        all_active_streams_down = True

        if sub_active and self.subscriber_healthy:
            all_active_streams_down = False
        if obs_active and self.observer_healthy:
            all_active_streams_down = False

        if any_stream_active and all_active_streams_down:
            if self.last_update_success:
                self.async_set_update_error(
                    UpdateFailed("All Nest connection streams are offline")
                )
        elif not self.last_update_success:
            # Restores global availability and triggers all listeners
            self.async_set_updated_data(self.data)
        else:
            # Global availability hasn't changed, but individual stream health might have.
            # Force entities to re-evaluate their granular availability.
            self.async_update_listeners()

    def get_raw_data_for_diagnostics(self) -> dict[str, Any]:
        """Return raw data, useful for diagnostics."""
        return self._raw_data

    async def async_reauthenticate(
        self, force: bool = False, rejected_token: str | None = None
    ) -> None:
        """(Re-)authenticate with the Nest API.

        rejected_token is the Google access token a request was refused with.
        When it is given and another request has renewed the token meanwhile,
        nothing is done, so requests refused together renew it once.
        """
        async with self._auth_lock:
            if (
                rejected_token is not None
                and self.client.google_access_token != rejected_token
            ):
                return
            if not force and not self.client.is_expired():
                return
            data = self.config_entry.data
            account_type = data.get(CONF_ACCOUNT_TYPE)
            if account_type == "google":
                try:
                    await self.client.async_authenticate_with_google_credentials(
                        data[CONF_ISSUE_TOKEN], data[CONF_COOKIES]
                    )
                finally:
                    self._async_save_google_cookies()
            elif account_type == "nest":
                await self.client.async_authenticate_with_nest_token(
                    data[CONF_ACCESS_TOKEN]
                )
            else:
                raise HomeAssistantError(
                    translation_domain=DOMAIN,
                    translation_key="unsupported_account_type",
                    translation_placeholders={"account_type": str(account_type)},
                )

    @callback
    def _async_save_google_cookies(self) -> None:
        """Save the cookies Google rotated so a restart doesn't reuse old ones."""
        cookies = self.client.google_cookies
        if not cookies or cookies == self.config_entry.data.get(CONF_COOKIES):
            return
        _LOGGER.debug("Saving the cookies Google rotated")
        self.hass.config_entries.async_update_entry(
            self.config_entry,
            data={**self.config_entry.data, CONF_COOKIES: cookies},
        )

    async def async_initialize(self) -> None:
        """Initialize the connection and fetch initial data."""
        try:
            await self.async_reauthenticate()
            self._raw_data = await self.client.async_get_first_data()
            parsed_data = self.parser.parse_all(self._raw_data)
            self.data = {
                **{device.serial_number: device for device in parsed_data.devices},
            }

            # Fetch detailed properties for any cameras found in the initial data
            camera_property_tasks = [
                self._async_update_camera_properties(device)
                for device in self.data.values()
                if isinstance(device, NestCamera)
            ]
            if camera_property_tasks:
                await asyncio.gather(*camera_property_tasks)
                # Re-parse data after fetching additional properties
                parsed_data = self.parser.parse_all(self._raw_data)
                self.data = {
                    **{device.serial_number: device for device in parsed_data.devices},
                }

        except BadCredentialsException as err:
            raise ConfigEntryAuthFailed from err
        except (ClientError, TimeoutError, PynestException) as err:
            raise UpdateFailed(f"Error communicating with API: {err}") from err

    async def async_set_device_data(
        self, device: NestDevice, data: dict[str, Any]
    ) -> None:
        """Set device data and handle exceptions."""
        # For Protobuf devices, we need to pass the current raw traits to the client
        # to ensure we don't overwrite existing fields with defaults.
        current_traits = None
        if device.is_protobuf:
            resource_id = device.object_key
            # HeatLinks and Temp Sensors are controlled via their associated thermostat resource
            if (
                isinstance(device, (NestHeatLink, NestTempSensor))
                and device.associated_thermostat_object_key
            ):
                resource_id = device.associated_thermostat_object_key

            if resource_id.startswith(("DEVICE_", "STRUCTURE_")):
                current_traits = self._raw_data.get(resource_id)

        try:
            await self.client.async_set_device_data(
                device, data, current_traits=current_traits
            )
        except NotAuthenticatedException:
            _LOGGER.debug(
                "Token expired during command. Re-authenticating and retrying"
            )
            try:
                await self.async_reauthenticate(force=True)
                await self.client.async_set_device_data(
                    device, data, current_traits=current_traits
                )
            except (ClientError, TimeoutError, PynestException) as err:
                raise HomeAssistantError(
                    translation_domain=DOMAIN,
                    translation_key="command_retry_failed",
                ) from err
        except (ClientError, TimeoutError, PynestException) as err:
            _LOGGER.error(
                "Error setting data for Nest device %s %s (%s) with payload %s: %r",
                device.location,
                device.name,
                device.serial_number,
                data,
                err,
            )
            raise HomeAssistantError(
                translation_domain=DOMAIN,
                translation_key="set_data_failed",
                translation_placeholders={"device_name": device.name},
            ) from err

    async def async_send_client_command(
        self,
        method_name: str,
        *args: Any,
        **kwargs: Any,
    ) -> Any:
        """Call a client method with auth retry handling."""
        method = getattr(self.client, method_name)
        try:
            return await method(*args, **kwargs)
        except NotAuthenticatedException:
            _LOGGER.debug(
                "Token expired during %s. Re-authenticating and retrying",
                method_name,
            )
            try:
                await self.async_reauthenticate(force=True)
                return await method(*args, **kwargs)
            except (ClientError, TimeoutError, PynestException) as err:
                raise HomeAssistantError(
                    translation_domain=DOMAIN,
                    translation_key="command_retry_failed",
                ) from err
        except (ClientError, TimeoutError, PynestException) as err:
            _LOGGER.error("Error calling %s: %r", method_name, err)
            raise HomeAssistantError(
                translation_domain=DOMAIN,
                translation_key="command_failed",
                translation_placeholders={"method_name": method_name},
            ) from err

    def get_guests(self) -> dict[str, list[dict[str, Any]]]:
        """Return guests from the raw protobuf data, keyed by structure ID."""
        result: dict[str, list[dict[str, Any]]] = {}
        for resource_id, traits in self._raw_data.items():
            if not isinstance(traits, dict):
                continue
            guests_trait = traits.get(nest_guest_pb2.GuestsTrait.DESCRIPTOR.full_name)
            if guests_trait is None:
                continue
            guests_dict = MessageToDict(guests_trait, descriptor_pool=POOL)
            if "guests" in guests_dict:
                result[resource_id] = guests_dict["guests"]
        return result

    def async_start_subscriber(self) -> None:
        """Start the background task to listen for updates."""
        if self._subscribe_task is None:
            self._subscribe_task = self.config_entry.async_create_background_task(
                self.hass, self._async_subscribe_for_updates(), "nest-subscribe-rest"
            )
            self._observe_task = self.config_entry.async_create_background_task(
                self.hass, self._async_observe_for_updates(), "nest-observe-protobuf"
            )
            # An interval of 0 disables camera event polling.
            if self.config_entry.options.get(
                CONF_EVENT_POLL_INTERVAL, DEFAULT_EVENT_POLL_INTERVAL
            ):
                self._poll_task = self.config_entry.async_create_background_task(
                    self.hass, self._async_poll_camera_events(), "nest-poll-events"
                )
            else:
                _LOGGER.debug("Camera event polling is disabled, not starting it")

    def async_stop_subscriber(self) -> None:
        """Stop the background task."""
        if self._subscribe_task:
            self._subscribe_task.cancel()
            self._subscribe_task = None
        if self._observe_task:
            self._observe_task.cancel()
            self._observe_task = None
        if self._poll_task:
            self._poll_task.cancel()
            self._poll_task = None

    def _debug_log_diff(
        self, key: str, old_val: dict[Any, Any], new_val: dict[Any, Any]
    ) -> None:
        """Log the differences between two dictionaries for debugging."""
        if not _LOGGER.isEnabledFor(logging.DEBUG):
            return
        _LOGGER.debug("Received update with changes for %s:", key)
        old_keys = set(old_val.keys())
        new_keys = set(new_val.keys())
        for k in sorted(new_keys - old_keys):
            _LOGGER.debug("  + %s: %s", k, new_val[k])
        for k in sorted(old_keys - new_keys):
            _LOGGER.debug("  - %s: %s", k, old_val[k])
        for k in sorted(old_keys & new_keys):
            if old_val[k] != new_val[k]:
                _LOGGER.debug("  ~ %s: %s -> %s", k, old_val[k], new_val[k])

    async def _async_subscribe_for_updates(self) -> None:  # noqa: C901
        """Listen for data updates from the Nest API."""
        failures = 0
        force_reauth = False
        while True:
            try:
                if self.client.is_expired() or force_reauth or failures >= 3:
                    _LOGGER.debug("Re-authenticating Nest session")
                    await self.async_reauthenticate(force_reauth or failures >= 3)
                    force_reauth = False  # Reset on success

                updates = await self.client.async_subscribe_for_updates()
                failures = 0  # Reset on success

                if not self.subscriber_healthy:
                    self.subscriber_healthy = True
                    self._update_coordinator_availability()

                if self._subscriber_unavailable_logged:
                    _LOGGER.info("Nest JSON stream connection restored")
                    self._subscriber_unavailable_logged = False

                if not updates:
                    continue

                camera_property_tasks = []
                for key, value in updates.items():
                    old_value = self._raw_data.get(key)
                    if old_value == value:
                        _LOGGER.debug("Received update with no changes for %s", key)
                        continue
                    if (
                        old_value
                        and isinstance(old_value, dict)
                        and isinstance(value, dict)
                    ):
                        self._debug_log_diff(key, old_value, value)
                    else:
                        _LOGGER.debug("Received update for %s: %s", key, value)
                    self._raw_data[key] = value

                    # If this is a camera, also fetch its detailed properties
                    if (serial := value.get("serial_number")) and isinstance(
                        serial, str
                    ):
                        device = self.data.get(serial)
                        if isinstance(device, NestCamera):
                            camera_property_tasks.append(
                                self._async_update_camera_properties(device)
                            )

                if camera_property_tasks:
                    await asyncio.gather(*camera_property_tasks)

                parsed_data = self.parser.parse_all(self._raw_data)
                new_devices = {
                    device.serial_number: device for device in parsed_data.devices
                }

                # Clean up stale devices
                device_registry = dr.async_get(self.hass)
                current_devices = dr.async_entries_for_config_entry(
                    device_registry, self.config_entry.entry_id
                )
                for device_entry in current_devices:
                    # Identifier is a tuple (DOMAIN, serial_number)
                    serial_number = _get_device_serial(device_entry)
                    if serial_number is not None and serial_number not in new_devices:
                        _LOGGER.debug("Removing stale device %s", serial_number)
                        device_registry.async_update_device(
                            device_id=device_entry.id,
                            remove_config_entry_id=self.config_entry.entry_id,
                        )

                # If a new device was discovered during the update, reload the integration
                if self.first_protobuf_update_received.is_set() and set(
                    new_devices.keys()
                ) - set(self.data.keys()):
                    _LOGGER.info("New Nest device discovered. Reloading integration")
                    self.hass.async_create_task(
                        self.hass.config_entries.async_reload(
                            self.config_entry.entry_id
                        )
                    )
                    return

                self.data = new_devices
                self.async_set_updated_data(self.data)

            except NotAuthenticatedException:
                _LOGGER.debug("Subscriber not authenticated. Re-authenticating")
                force_reauth = True
                failures += 1
                if failures >= 3 and self.subscriber_healthy:
                    self.subscriber_healthy = False
                    self._update_coordinator_availability()
                await asyncio.sleep(
                    min(MAX_BACKOFF_SECONDS, INITIAL_BACKOFF_SECONDS * (2**failures))
                )
                continue
            except BadCredentialsException:
                _LOGGER.error("Bad credentials, re-authentication required")
                if self.subscriber_healthy:
                    self.subscriber_healthy = False
                    self._update_coordinator_availability()
                self.config_entry.async_start_reauth(self.hass)
                self.async_stop_subscriber()
                return
            except TimeoutError, EmptyResponseException:
                _LOGGER.debug("Subscriber connection timeout (expected). Reconnecting")
                failures = 0
                if not self.subscriber_healthy:
                    self.subscriber_healthy = True
                    self._update_coordinator_availability()
                continue
            except Exception as err:  # noqa: BLE001
                delay = min(
                    MAX_BACKOFF_SECONDS,
                    INITIAL_BACKOFF_SECONDS * (2**failures),
                )
                failures += 1
                if failures >= 3 and self.subscriber_healthy:
                    self.subscriber_healthy = False
                    self._update_coordinator_availability()

                if isinstance(err, (ClientError, PynestException)):
                    if not self._subscriber_unavailable_logged:
                        _LOGGER.info(
                            "Subscriber connection error: %r. Retrying in %ds",
                            err,
                            delay,
                        )
                        self._subscriber_unavailable_logged = True
                    else:
                        _LOGGER.debug(
                            "Subscriber connection error: %r. Retrying in %ds",
                            err,
                            delay,
                        )
                elif not self._subscriber_unavailable_logged:
                    _LOGGER.info(
                        "Unknown exception in subscriber. Retrying in %ds", delay
                    )
                    self._subscriber_unavailable_logged = True
                else:
                    _LOGGER.debug(
                        "Unknown exception in subscriber: %r. Retrying in %ds",
                        err,
                        delay,
                    )
                await asyncio.sleep(delay)
                continue

    async def _async_observe_for_updates(self) -> None:  # noqa: C901
        """Listen for protobuf data updates from the Nest API."""
        failures = 0
        force_reauth = False
        while True:
            try:
                if self.client.is_expired() or force_reauth or failures >= 3:
                    _LOGGER.debug("Re-authenticating Nest session for observe")
                    await self.async_reauthenticate(force_reauth or failures >= 3)
                    force_reauth = False  # Reset on success

                async for updates in self.client.async_observe_for_updates():
                    if not updates:
                        continue

                    # Only real data proves the session works: the connection
                    # marker arrives before Nest can reject the session in-band.
                    failures = 0

                    if not self.observer_healthy:
                        self.observer_healthy = True
                        self._update_coordinator_availability()

                    if self._observer_unavailable_logged:
                        _LOGGER.info("Nest Protobuf stream connection restored")
                        self._observer_unavailable_logged = False

                    # Deep merge protobuf updates into raw_data
                    for resource_id, traits in updates.items():
                        if resource_id not in self._raw_data:
                            self._raw_data[resource_id] = {}
                        for trait_label, trait_data in traits.items():
                            if _LOGGER.isEnabledFor(logging.DEBUG):
                                old_trait_data = self._raw_data[resource_id].get(
                                    trait_label
                                )
                                if old_trait_data != trait_data:
                                    _LOGGER.debug(
                                        "Protobuf change for %s/%s: %s -> %s",
                                        resource_id,
                                        trait_label,
                                        old_trait_data,
                                        trait_data,
                                    )
                            self._raw_data[resource_id][trait_label] = trait_data

                    parsed_data = self.parser.parse_all(self._raw_data)
                    new_devices = {
                        device.serial_number: device for device in parsed_data.devices
                    }

                    # Clean up stale devices
                    device_registry = dr.async_get(self.hass)
                    current_devices = dr.async_entries_for_config_entry(
                        device_registry, self.config_entry.entry_id
                    )
                    for device_entry in current_devices:
                        serial_number = _get_device_serial(device_entry)
                        if (
                            serial_number is not None
                            and serial_number not in new_devices
                        ):
                            _LOGGER.debug(
                                "Removing stale device %s via observer", serial_number
                            )
                            device_registry.async_update_device(
                                device_id=device_entry.id,
                                remove_config_entry_id=self.config_entry.entry_id,
                            )

                    if self.first_protobuf_update_received.is_set() and set(
                        new_devices.keys()
                    ) - set(self.data.keys()):
                        _LOGGER.info(
                            "New Nest device discovered via Protobuf. Reloading integration"
                        )
                        self.hass.async_create_task(
                            self.hass.config_entries.async_reload(
                                self.config_entry.entry_id
                            )
                        )
                        return

                    self.data = new_devices
                    self.async_set_updated_data(self.data)

                    # On first update, signal readiness and decide if we need to continue observing.
                    if not self.first_protobuf_update_received.is_set():
                        _LOGGER.debug("Received first protobuf update")
                        self.first_protobuf_update_received.set()

                        # If no protobuf-enabled devices were discovered, stop observing.
                        if not any(device.is_protobuf for device in self.data.values()):
                            _LOGGER.debug(
                                "No protobuf-enabled devices found in initial data; stopping observer task"
                            )
                            return  # Exit the while loop and terminate the task.

            except NotAuthenticatedException:
                _LOGGER.debug("Observer not authenticated. Re-authenticating")
                force_reauth = True
                failures += 1
                if failures >= 3 and self.observer_healthy:
                    self.observer_healthy = False
                    self._update_coordinator_availability()
                await asyncio.sleep(
                    min(MAX_BACKOFF_SECONDS, INITIAL_BACKOFF_SECONDS * (2**failures))
                )
                continue
            except BadCredentialsException:
                _LOGGER.error(
                    "Bad credentials for observer, re-authentication required"
                )
                if self.observer_healthy:
                    self.observer_healthy = False
                    self._update_coordinator_availability()
                self.config_entry.async_start_reauth(self.hass)
                self.async_stop_subscriber()
                return
            except Exception as err:  # noqa: BLE001
                delay = min(
                    MAX_BACKOFF_SECONDS,
                    INITIAL_BACKOFF_SECONDS * (2**failures),
                )
                failures += 1
                if failures >= 3 and self.observer_healthy:
                    self.observer_healthy = False
                    self._update_coordinator_availability()

                if isinstance(err, (ClientError, TimeoutError, PynestException)):
                    if not self._observer_unavailable_logged:
                        _LOGGER.info(
                            "Observer connection error: %r. Retrying in %ds", err, delay
                        )
                        self._observer_unavailable_logged = True
                    else:
                        _LOGGER.debug(
                            "Observer connection error: %r. Retrying in %ds", err, delay
                        )
                elif not self._observer_unavailable_logged:
                    _LOGGER.info(
                        "Unknown exception in observer. Retrying in %ds", delay
                    )
                    self._observer_unavailable_logged = True
                else:
                    _LOGGER.debug(
                        "Unknown exception in observer: %r. Retrying in %ds",
                        err,
                        delay,
                    )
                await asyncio.sleep(delay)
                continue

    def _cameras_to_poll(self) -> list[NestCamera]:
        """Return the cameras whose events should be polled.

        A camera is polled only if it is online, streaming, and its device is
        not disabled in the device registry. Disabling a device is how a user
        says they do not want it, and it disables every entity that could show
        an event, so polling it would only spend API calls on nothing.

        Evaluated on every poll, so enabling or disabling a camera takes effect
        on the next cycle without a reload.
        """
        disabled = self._disabled_device_serials()
        return [
            device
            for device in self.data.values()
            if isinstance(device, NestCamera)
            and device.online
            and device.streaming_enabled
            and device.serial_number not in disabled
        ]

    def _disabled_device_serials(self) -> set[str]:
        """Return the serial numbers of this entry's disabled devices."""
        device_registry = dr.async_get(self.hass)
        return {
            identifier[1]
            for device_entry in dr.async_entries_for_config_entry(
                device_registry, self.config_entry.entry_id
            )
            if device_entry.disabled
            for identifier in device_entry.identifiers
            if identifier[0] == DOMAIN
        }

    async def _async_poll_camera_events(self) -> None:
        """Poll the camera cuepoint API for events."""
        failures = 0
        while True:
            poll_interval = self.config_entry.options.get(
                CONF_EVENT_POLL_INTERVAL, DEFAULT_EVENT_POLL_INTERVAL
            )
            if not poll_interval:
                # Normally the entry is reloaded when the option changes, so the
                # task is never created. Stop rather than spin if it changes
                # under us, since a 0 interval would sleep for 0 every loop.
                _LOGGER.debug("Camera event polling is disabled, stopping it")
                return
            loop_start = time.time()

            try:
                # Determine the start time for the event query
                last_success = self._last_event_poll_success_time or (
                    time.time() - MAX_EVENT_AGE_SECONDS
                )
                # Use last success time with a buffer, but don't look back more than 60s
                start_time = max(
                    last_success - poll_interval,
                    time.time() - MAX_EVENT_AGE_SECONDS,
                )

                # Poll every camera once; the session is refreshed at most once
                # per cycle if any of them reports an expired session. The window
                # only moves when the whole cycle covered its cameras.
                if await self._async_poll_cameras_once(start_time, poll_interval):
                    self._last_event_poll_success_time = time.time()
                    failures = 0  # Reset on success
            except Exception as err:
                delay = min(
                    MAX_BACKOFF_SECONDS,
                    INITIAL_BACKOFF_SECONDS * (2**failures),
                )
                failures += 1
                if isinstance(err, TimeoutError):
                    _LOGGER.debug(
                        "Error polling for events: %r. Retrying in %ds", err, delay
                    )
                elif isinstance(err, (ClientError, PynestException)):
                    _LOGGER.warning(
                        "Error polling for events: %r. Retrying in %ds", err, delay
                    )
                else:
                    _LOGGER.exception(
                        "Unknown error polling for events. Retrying in %ds", delay
                    )
                await asyncio.sleep(delay)
                continue

            # Calculate remaining sleep time to eliminate drift
            elapsed = time.time() - loop_start
            sleep_time = max(0.0, poll_interval - elapsed)
            await asyncio.sleep(sleep_time)

    async def _async_poll_cameras_once(
        self, start_time: float, poll_interval: float
    ) -> bool:
        """Poll every camera once, refreshing the session at most once.

        A stale session makes every camera answer an authentication error. The
        refresh happens here, once for the whole cycle, rather than once per
        camera: with several cameras a per-camera refresh would serialise N
        Google logins behind _auth_lock on every poll.

        Returns True only when the cycle covered its cameras, so the caller knows
        whether the event window may advance.
        """
        now = time.monotonic()
        devices = [
            device
            for device in self._cameras_to_poll()
            if self._event_poll_paused_until.get(device.object_key, 0.0) <= now
        ]
        if not devices:
            return True
        if self.client.is_expired():
            # The REST path answers 401/403 with an empty list instead of
            # raising, so nothing downstream would notice a stale session while
            # the subscriber sits in its 600 s long poll. Refreshing here also
            # saves N doomed protobuf commands.
            try:
                await self.async_reauthenticate()
            except BadCredentialsException as err:
                _LOGGER.warning(
                    "Nest rejected the stored credentials, starting reauthentication: %r",
                    err,
                )
                self.config_entry.async_start_reauth(self.hass)
                self._stop_streams_for_reauth()
                return False
        results = await asyncio.gather(
            *(
                self._async_process_events_for_device(device, start_time, poll_interval)
                for device in devices
            ),
            return_exceptions=True,
        )
        expired: list[NestCamera] = []
        unexpected: Exception | None = None
        for device, result in zip(devices, results, strict=True):
            if isinstance(result, NotAuthenticatedException):
                # AuthenticationFailedException subclasses this, and a plain
                # 401/403 (or gRPC code 16) means the same thing: refresh once.
                expired.append(device)
            elif isinstance(result, Exception):
                _LOGGER.debug("Camera event poll failed: %r", result)
                unexpected = unexpected or result
        if expired and not await self._async_reauthenticate_and_retry(
            expired, start_time, poll_interval
        ):
            # The session could not be refreshed: this cycle did not cover the
            # cameras, so the caller must not move the event window past it.
            return False
        if unexpected is not None:
            # Let the poll loop see it: it logs the traceback, backs off and keeps
            # the event window where it was. Swallowing it here meant the window
            # advanced over events nobody parsed.
            raise unexpected
        return True

    async def _async_reauthenticate_and_retry(
        self, devices: list[NestCamera], start_time: float, poll_interval: float
    ) -> bool:
        """Refresh the session once and retry the cameras whose poll expired.

        Returns False when the credentials were rejected and reauthentication
        was started. A transient refresh failure is raised instead, so the
        caller keeps its event window where it was.
        """
        try:
            await self.async_reauthenticate(force=True)
        except BadCredentialsException as err:
            # A revoked cookie or token cannot be fixed by signing in again: ask
            # the user to reauthenticate instead of hitting Google every cycle.
            # Stopping the poll task is what actually ends the loop; returning on
            # its own left it polling every camera every 5s.
            _LOGGER.warning(
                "Nest rejected the stored credentials, starting reauthentication: %r",
                err,
            )
            self.config_entry.async_start_reauth(self.hass)
            self._stop_streams_for_reauth()
            return False
        results = await asyncio.gather(
            *(
                self._async_process_events_for_device(device, start_time, poll_interval)
                for device in devices
            ),
            return_exceptions=True,
        )
        unexpected: Exception | None = None
        for device, result in zip(devices, results, strict=True):
            if isinstance(result, NotAuthenticatedException):
                # A fresh session did not help. That is not proof the camera is
                # gone for good, so pause it and try again later.
                self._pause_camera_events(device, result)
            elif isinstance(result, Exception):
                _LOGGER.debug("Camera event poll failed after a refresh: %r", result)
                unexpected = unexpected or result
        if unexpected is not None:
            raise unexpected
        return True

    def _stop_streams_for_reauth(self) -> None:
        """Stop both streams and mark the entities unavailable until reauth.

        ``async_stop_subscriber`` cancels the tasks, so the availability has to
        be recalculated while they still count as active; otherwise the next
        recalculation finds no stream running and reports the coordinator as
        healthy again, leaving stale data on screen.
        """
        self.subscriber_healthy = False
        self.observer_healthy = False
        self._update_coordinator_availability()
        self.async_stop_subscriber()

    def _pause_camera_events(self, device: NestCamera, err: Exception) -> None:
        """Stop polling one camera's events for a while, doubling the wait each time."""
        level = self._event_poll_backoff.get(device.object_key, 0) + 1
        self._event_poll_backoff[device.object_key] = level
        delay = min(
            EVENT_PAUSE_INITIAL_SECONDS * 2 ** (level - 1),
            EVENT_PAUSE_MAX_SECONDS,
        )
        self._event_poll_paused_until[device.object_key] = time.monotonic() + delay
        # An account that can never read camera_observation_history (#61) pauses
        # this camera forever, so only the first pause is news: at WARNING every
        # step this would log once an hour, indefinitely.
        log = _LOGGER.warning if level == 1 else _LOGGER.debug
        log(
            "Camera events for %s %s are failing (%r), paused for %d min",
            device.location,
            device.name,
            err,
            max(1, int(delay // 60)),
        )

    async def _async_process_events_for_device(
        self, device: NestCamera, start_time: float, poll_interval: float
    ) -> None:
        """Fetch and process events for a single camera."""
        # Add jitter to spread out API calls
        jitter_limit = max(0, poll_interval - 1)
        if jitter_limit > 0:
            await asyncio.sleep(random.uniform(0, jitter_limit))

        try:
            events = await self.client.async_get_camera_events(
                device, start_time=int(start_time)
            )
        except NotAuthenticatedException:
            # An expired session is not specific to this camera: let the poll
            # cycle refresh the session once and retry every camera that hit it.
            # AuthenticationFailedException is one of these, but a plain 401 or
            # gRPC code 16 is the same story.
            raise
        except NonRetryablePynestException as err:
            # A denial that is not about authentication will not fix itself in a
            # second, so pause the camera instead of asking on every cycle.
            self._pause_camera_events(device, err)
            return
        except (ClientError, TimeoutError, PynestException) as err:
            if device.object_key in self._event_poll_warned:
                _LOGGER.debug(
                    "Error fetching events for camera %s %s: %r",
                    device.location,
                    device.name,
                    err,
                )
            else:
                self._event_poll_warned.add(device.object_key)
                _LOGGER.warning(
                    "Error fetching events for camera %s %s: %r",
                    device.location,
                    device.name,
                    err,
                )
            return
        self._event_poll_warned.discard(device.object_key)
        # The camera answered: forget any pause so a later failure starts the
        # backoff from scratch.
        self._event_poll_backoff.pop(device.object_key, None)
        self._event_poll_paused_until.pop(device.object_key, None)
        if not events:
            return

        # Sort by start_time so we process oldest to newest
        events = sorted(events, key=lambda ev: ev.get("start_time", 0))

        for event in events:
            event_id = event.get("id")
            if not event_id:
                continue

            event_types = event.get("types", ())
            has_doorbell = "doorbell" in event_types
            rank = activity_event_rank(event_types)
            face_id = event.get("face_id") or None
            face_name = event.get("face_name") or None

            event_key = (device.serial_number, event_id)
            previous = self._processed_events.get(event_key)
            if previous is not None:
                # Re-fire an already-seen detection only when Google upgrades
                # it to a higher-priority type (e.g. person -> face) or fills
                # in familiar face identity, never just for end_time growth.
                upgraded = (
                    (has_doorbell and not previous.has_doorbell)
                    or rank < previous.activity_rank
                    or (previous.face_id is None and face_id is not None)
                    or (previous.face_name is None and face_name is not None)
                )
                if not upgraded:
                    continue
                self._processed_events.move_to_end(event_key)
                self._processed_events[event_key] = _SeenCameraEvent(
                    has_doorbell=previous.has_doorbell or has_doorbell,
                    activity_rank=min(previous.activity_rank, rank),
                    face_id=face_id or previous.face_id,
                    face_name=face_name or previous.face_name,
                )
            else:
                self._processed_events[event_key] = _SeenCameraEvent(
                    has_doorbell=has_doorbell,
                    activity_rank=rank,
                    face_id=face_id,
                    face_name=face_name,
                )
                while len(self._processed_events) > _MAX_PROCESSED_EVENTS:
                    self._processed_events.popitem(last=False)

            _LOGGER.debug(
                "New event for %s %s: %s", device.location, device.name, event
            )

            self.hass.bus.async_fire(
                NEST_LEGACY_EVENT,
                {
                    "serial_number": device.serial_number,
                    "nest_event": event,
                },
            )

            # CRITICAL: Prevent distinct historical events from firing in the exact
            # same millisecond, which causes HA to drop them as duplicates.
            await asyncio.sleep(0.001)

    async def _async_update_camera_properties(self, device: NestCamera) -> None:
        """Update the detailed properties for a single camera."""
        try:
            properties = await self.client.async_get_camera_properties(device)
            if not properties:
                return
            # Merge properties into the main device bucket
            device_bucket = self._raw_data.get(device.object_key, {})
            if "properties" not in device_bucket:
                device_bucket["properties"] = {}
            device_bucket["properties"].update(properties)
        except (ClientError, TimeoutError, PynestException) as err:
            _LOGGER.warning(
                "Error fetching properties for camera %s %s: %r",
                device.location,
                device.name,
                err,
            )

    @override
    async def _async_update_data(self) -> dict[str, NestDevice]:
        """Update data via the coordinator.

        This method is not used for polling but can be triggered manually.
        For Nest, updates are push-based via the subscriber.
        """
        return self.data
