"""Tests for the command paths of the pynest client."""

import asyncio
from http import HTTPStatus
import time
from typing import Any
from unittest.mock import AsyncMock, patch

from custom_components.nest_legacy.pynest import client as client_module
from custom_components.nest_legacy.pynest.client import NestClient
from custom_components.nest_legacy.pynest.enums import ThermostatHvacMode
from custom_components.nest_legacy.pynest.exceptions import (
    AuthenticationFailedException,
    NonRetryablePynestException,
    NotAuthenticatedException,
    PynestException,
)
from custom_components.nest_legacy.pynest.models import (
    NestCamera,
    NestHeatLink,
    NestLock,
    NestProtect,
    NestTempSensor,
    NestThermostat,
)
from custom_components.nest_legacy.pynest.protobuf_gen.nest.trait import (
    history_pb2 as nest_history_pb2,
    hvac_pb2 as nest_hvac_pb2,
)
from custom_components.nest_legacy.pynest.protobuf_gen.nestlabs.gateway import v1_pb2
from google.protobuf import any_pb2
from google.protobuf.message import Message
import pytest

from homeassistant.core import HomeAssistant
from homeassistant.helpers.aiohttp_client import async_get_clientsession

from ..const import TEMP_SENSOR_KEY, THERMOSTAT_KEY
from .test_client import SESSION_RESPONSE, SESSION_URL

from pytest_homeassistant.test_util.aiohttp import AiohttpClientMocker

PUT_URL = "https://transport.example.com/v6/put"
SEND_COMMAND_URL = (
    "https://grpc-web.production.nest.com/nestlabs.gateway.v1.ResourceApi/SendCommand"
)
BATCH_UPDATE_URL = (
    "https://grpc-web.production.nest.com"
    "/nestlabs.gateway.v1.TraitBatchApi/BatchUpdateState"
)

_RCS = nest_hvac_pb2.RemoteComfortSensingSettingsTrait
_SET_POINT_TYPE = nest_hvac_pb2.SetPointScheduleSettingsTrait.SetPointType


@pytest.fixture(autouse=True)
def no_retry_delay() -> Any:
    """Run the client's retry loops without waiting."""
    with patch("custom_components.nest_legacy.pynest.client.asyncio.sleep"):
        yield


@pytest.fixture
async def client(
    hass: HomeAssistant, aioclient_mock: AiohttpClientMocker
) -> NestClient:
    """Return an authenticated client."""
    aioclient_mock.get(SESSION_URL, json=SESSION_RESPONSE)
    client = NestClient(async_get_clientsession(hass))
    await client._async_get_session("test-token")
    return client


def _thermostat(*, is_eco_mode: bool = False) -> NestThermostat:
    """Return a protobuf thermostat heating to 20 C."""
    return NestThermostat(
        object_key=THERMOSTAT_KEY,
        serial_number="18B430DDDDDD0002",
        name="Thermostat",
        hvac_mode=ThermostatHvacMode.HEAT,
        target_temperature=20.0,
        is_eco_mode=is_eco_mode,
        is_protobuf=True,
    )


def _temp_sensor() -> NestTempSensor:
    """Return a protobuf temperature sensor associated with the thermostat."""
    return NestTempSensor(
        object_key=TEMP_SENSOR_KEY,
        serial_number="18B430DDDDDD0005",
        name="Sensor",
        associated_thermostat_object_key=THERMOSTAT_KEY,
        is_protobuf=True,
    )


def _heat_link() -> NestHeatLink:
    """Return the Heat Link driven by the thermostat."""
    return NestHeatLink(
        object_key="heatlink.18B430DDDDDD0006",
        serial_number="18B430DDDDDD0006",
        name="Heat Link",
        associated_thermostat_object_key=THERMOSTAT_KEY,
        is_protobuf=True,
    )


def _protect() -> NestProtect:
    """Return a REST Protect."""
    return NestProtect(
        object_key="topaz.09AA00AA00AA0AA1",
        serial_number="09AA00AA00AA0AA1",
        name="Protect",
    )


def _protobuf_lock() -> NestLock:
    """Return a protobuf lock."""
    return NestLock(
        object_key="DEVICE_0000000000000002",
        serial_number="18B430DDDDDD0001",
        name="Lock",
        is_protobuf=True,
    )


def _protobuf_camera() -> NestCamera:
    """Return a protobuf camera."""
    return NestCamera(
        object_key="DEVICE_0000000000000003",
        serial_number="18B430DDDDDD0002",
        name="Camera",
        location="Living Room",
        is_protobuf=True,
        nexus_api_http_server_url="https://camera.example.com",
    )


async def test_camera_snapshot_uses_the_url_the_upload_publishes(
    client: NestClient,
) -> None:
    """The snapshot reads the URL the camera publishes for this upload.

    upload_live_image is asynchronous: the device keeps the previous image URL
    until the trait stream carries the new one, so the snapshot has to wait for
    that update instead of reading the URL it already had.
    """
    camera = _protobuf_camera()

    async def send(device, command):
        client._publish_live_image_url(device.object_key, "https://cam/new")

    fetch = AsyncMock(return_value=b"frame")
    with (
        patch.object(client, "_async_send_command", new=AsyncMock(side_effect=send)),
        patch.object(client, "_async_fetch_camera_snapshot", new=fetch),
    ):
        assert await client.async_get_camera_snapshot(camera) == b"frame"

    fetch.assert_awaited_once_with(
        "https://cam/new", log_level=client_module.logging.DEBUG
    )


async def test_camera_snapshot_uses_the_last_known_url_when_nothing_arrives(
    client: NestClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A camera that does not publish a URL in time is read from the last one."""
    monkeypatch.setattr(client_module, "_SNAPSHOT_URL_TIMEOUT", 0.05)
    camera = _protobuf_camera()
    client._live_image_urls[camera.object_key] = "https://cam/previous"

    fetch = AsyncMock(return_value=b"frame")
    with (
        patch.object(client, "_async_send_command", new=AsyncMock(return_value=None)),
        patch.object(client, "_async_fetch_camera_snapshot", new=fetch),
    ):
        assert await client.async_get_camera_snapshot(camera) == b"frame"

    fetch.assert_awaited_once_with(
        "https://cam/previous", log_level=client_module.logging.DEBUG
    )


async def test_camera_snapshot_retries_with_a_new_upload_on_400(
    client: NestClient,
) -> None:
    """A failed download asks the camera for a fresh upload and tries again."""
    camera = _protobuf_camera()
    published = []

    async def send(device, command):
        published.append(f"https://cam/{len(published) + 1}")
        client._publish_live_image_url(device.object_key, published[-1])

    fetch = AsyncMock(side_effect=[None, b"frame"])
    with (
        patch.object(client, "_async_send_command", new=AsyncMock(side_effect=send)),
        patch.object(client, "_async_fetch_camera_snapshot", new=fetch),
    ):
        assert await client.async_get_camera_snapshot(camera) == b"frame"

    assert [call.args[0] for call in fetch.await_args_list] == [
        "https://cam/1",
        "https://cam/2",
    ]


async def test_a_joiner_does_not_send_a_second_upload(
    client: NestClient,
) -> None:
    """A caller that joins an existing waiter leaves the upload alone.

    A second upload_live_image invalidates the URL the first caller is about to
    read, so only the caller that created the waiter asks the camera.
    """
    device = _protobuf_camera()
    waiter = asyncio.Event()
    waiter.set()  # a first call is already waiting, and its answer arrived
    client._live_image_waiters[device.object_key] = waiter
    send = AsyncMock()
    fetch = AsyncMock(return_value=b"frame")

    with (
        patch.object(client, "_async_send_command", new=send),
        patch.object(client, "_async_fetch_camera_snapshot", new=fetch),
    ):
        assert await client.async_get_camera_snapshot(device) == b"frame"

    send.assert_not_awaited()


async def test_protobuf_snapshot_failures_warn_only_at_the_end(
    client: NestClient,
    aioclient_mock: AiohttpClientMocker,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """A retrying snapshot does not log a warning per attempt.

    The download is the real one (a 400 from the mock), so this exercises the
    level the protobuf path passes to it.
    """
    url = "https://nexus.example.com/snapshot"
    aioclient_mock.get(url, status=HTTPStatus.BAD_REQUEST)
    monkeypatch.setattr(client_module, "_SNAPSHOT_URL_TIMEOUT", 0.05)

    async def send(device: NestCamera, command: Any) -> None:
        client._publish_live_image_url(device.object_key, url)

    with (
        patch.object(client, "_async_send_command", new=AsyncMock(side_effect=send)),
        caplog.at_level("DEBUG", logger="custom_components.nest_legacy.pynest.client"),
    ):
        assert (
            await client._async_get_protobuf_camera_snapshot(_protobuf_camera()) is None
        )

    answered = [r for r in caplog.records if "Camera snapshot answered" in r.message]
    assert len(answered) == client_module._SNAPSHOT_ATTEMPTS
    assert {r.levelname for r in answered} == {"DEBUG"}
    assert caplog.text.count("giving up for this request") == 1


async def test_a_joiner_leaving_first_does_not_strand_the_owner(
    client: NestClient,
) -> None:
    """A cancelled joiner must not pop the waiter the owner is still using."""
    device = _protobuf_camera()
    sent = asyncio.Event()

    async def send(dev: NestCamera, command: Any) -> None:
        sent.set()
        await asyncio.sleep(0.05)
        client._publish_live_image_url(dev.object_key, "https://cam/new")

    fetch = AsyncMock(return_value=b"frame")
    with (
        patch.object(client, "_async_send_command", new=AsyncMock(side_effect=send)),
        patch.object(client, "_async_fetch_camera_snapshot", new=fetch),
    ):
        owner = asyncio.create_task(client.async_get_camera_snapshot(device))
        await sent.wait()
        joiner = asyncio.create_task(client.async_get_camera_snapshot(device))
        await asyncio.sleep(0)
        joiner.cancel()
        with pytest.raises(asyncio.CancelledError):
            await joiner

        assert await owner == b"frame"

    # One upload for the pair: the joiner reused the owner's waiter.
    assert client._live_image_waiters == {}


async def test_a_failed_upload_wakes_the_joiners(
    client: NestClient,
) -> None:
    """When the command fails, whoever shares the waiter is released at once."""
    device = _protobuf_camera()
    captured: dict[str, asyncio.Event] = {}

    async def send(dev: NestCamera, command: Any) -> None:
        # A second caller joins while the command is in flight.
        captured["event"] = client._live_image_waiters[dev.object_key]
        raise PynestException("boom")

    with patch.object(client, "_async_send_command", new=AsyncMock(side_effect=send)):
        assert await client.async_get_camera_snapshot(device) is None

    assert captured["event"].is_set()
    assert device.object_key not in client._live_image_waiters


def test_the_snapshot_budget_fits_the_camera_timeout() -> None:
    """Three attempts must finish inside Home Assistant's 10 s image timeout."""
    budget = (
        client_module._SNAPSHOT_ATTEMPTS * client_module._SNAPSHOT_URL_TIMEOUT
        + (client_module._SNAPSHOT_ATTEMPTS - 1) * client_module._SNAPSHOT_RETRY_DELAY
    )
    assert budget < 10


async def test_camera_snapshot_gives_up_after_the_last_attempt(
    client: NestClient, caplog: pytest.LogCaptureFixture
) -> None:
    """Three failed downloads end the request with one warning."""

    async def send(device, command):
        client._publish_live_image_url(device.object_key, "https://cam/new")

    fetch = AsyncMock(return_value=None)
    with (
        patch.object(client, "_async_send_command", new=AsyncMock(side_effect=send)),
        patch.object(client, "_async_fetch_camera_snapshot", new=fetch),
    ):
        assert await client.async_get_camera_snapshot(_protobuf_camera()) is None

    assert fetch.await_count == client_module._SNAPSHOT_ATTEMPTS
    assert caplog.text.count("giving up for this request") == 1


async def test_camera_snapshot_downloads_the_image(
    client: NestClient, aioclient_mock: AiohttpClientMocker
) -> None:
    """The URL is downloaded with the camera headers."""
    camera = _protobuf_camera()

    async def send(device, command):
        client._publish_live_image_url(
            device.object_key, "https://camera.example.com/snapshot"
        )

    aioclient_mock.get("https://camera.example.com/snapshot", content=b"frame")
    aioclient_mock.mock_calls.clear()

    with patch.object(client, "_async_send_command", new=AsyncMock(side_effect=send)):
        assert await client.async_get_camera_snapshot(camera) == b"frame"

    gets = [call for call in aioclient_mock.mock_calls if call[0] == "GET"]
    assert len(gets) == 1


def _mock_trait_updates(aioclient_mock: AiohttpClientMocker) -> None:
    """Accept every trait update."""
    aioclient_mock.post(
        BATCH_UPDATE_URL,
        content=v1_pb2.BatchUpdateStateResponse().SerializeToString(),
    )


def _trait_updates(
    aioclient_mock: AiohttpClientMocker,
) -> list[v1_pb2.TraitUpdateStateRequest]:
    """Return every trait update sent, in order."""
    return [
        update
        for _, url, data, _ in aioclient_mock.mock_calls
        if str(url) == BATCH_UPDATE_URL
        for update in v1_pb2.BatchUpdateStateRequest.FromString(
            data
        ).batchUpdateStateRequest
    ]


def _unpack[T: Message](state: any_pb2.Any, trait_class: type[T]) -> T:
    """Return the trait packed into a trait update."""
    trait = trait_class()
    assert state.Unpack(trait)
    return trait


async def test_thermostat_setpoint_and_lock(
    client: NestClient, aioclient_mock: AiohttpClientMocker
) -> None:
    """Each thermostat setting is written to its own trait on the thermostat."""
    _mock_trait_updates(aioclient_mock)

    await client.async_set_device_data(
        _thermostat(), {"target_temperature": 21.5, "temperature_lock": True}
    )

    target_update, lock_update = _trait_updates(aioclient_mock)
    assert target_update.traitRequest.resourceId == THERMOSTAT_KEY
    assert target_update.traitRequest.traitLabel == "target_temperature_settings"
    target = _unpack(target_update.state, nest_hvac_pb2.TargetTemperatureSettingsTrait)
    assert target.targetTemperature.setpointType == _SET_POINT_TYPE.SET_POINT_TYPE_HEAT
    assert target.targetTemperature.heatingTarget.value == 21.5
    assert lock_update.traitRequest.resourceId == THERMOSTAT_KEY
    assert lock_update.traitRequest.traitLabel == "temperature_lock_settings"
    assert _unpack(
        lock_update.state, nest_hvac_pb2.TemperatureLockSettingsTrait
    ).enabled


async def test_hvac_mode_sets_the_setpoint_type(
    client: NestClient, aioclient_mock: AiohttpClientMocker
) -> None:
    """The HVAC mode is the setpoint type of the target temperature."""
    _mock_trait_updates(aioclient_mock)

    await client.async_set_device_data(_thermostat(), {"hvac_mode": "range"})

    (update,) = _trait_updates(aioclient_mock)
    target = _unpack(update.state, nest_hvac_pb2.TargetTemperatureSettingsTrait)
    assert target.enabled.value
    assert target.targetTemperature.setpointType == _SET_POINT_TYPE.SET_POINT_TYPE_RANGE


async def test_exit_eco_is_sent_before_the_setpoint(
    client: NestClient, aioclient_mock: AiohttpClientMocker
) -> None:
    """Eco is left before the new setpoint is applied; see issue #33."""
    _mock_trait_updates(aioclient_mock)

    await client.async_set_device_data(
        _thermostat(is_eco_mode=True), {"exit_eco": True, "target_temperature": 21.0}
    )

    eco_update, target_update = _trait_updates(aioclient_mock)
    assert eco_update.traitRequest.traitLabel == "eco_mode_state"
    assert (
        _unpack(eco_update.state, nest_hvac_pb2.EcoModeStateTrait).ecoMode
        == nest_hvac_pb2.EcoModeStateTrait.EcoMode.ECO_MODE_INACTIVE
    )
    assert target_update.traitRequest.traitLabel == "target_temperature_settings"
    target = _unpack(target_update.state, nest_hvac_pb2.TargetTemperatureSettingsTrait)
    assert target.targetTemperature.heatingTarget.value == 21.0


async def test_off_protobuf_thermostat_hvac_mode_and_setpoint(
    client: NestClient, aioclient_mock: AiohttpClientMocker
) -> None:
    """Turning an OFF protobuf thermostat on with a setpoint updates target, not Eco."""
    _mock_trait_updates(aioclient_mock)
    off_thermostat = NestThermostat(
        object_key=THERMOSTAT_KEY,
        serial_number="18B430DDDDDD0002",
        name="Thermostat",
        hvac_mode=ThermostatHvacMode.OFF,
        target_temperature=19.0,
        is_eco_mode=False,
        is_protobuf=True,
    )
    eco = nest_hvac_pb2.EcoModeSettingsTrait()
    eco.ecoTemperatureHeat.enabled = True
    eco.ecoTemperatureHeat.value.value = 14.0
    eco.ecoTemperatureCool.enabled = True
    eco.ecoTemperatureCool.value.value = 28.0
    existing_target = nest_hvac_pb2.TargetTemperatureSettingsTrait()
    existing_target.enabled.value = False
    existing_target.targetTemperature.setpointType = _SET_POINT_TYPE.SET_POINT_TYPE_HEAT
    existing_target.targetTemperature.heatingTarget.value = 19.0
    existing_target.targetTemperature.coolingTarget.value = 26.0

    await client.async_set_device_data(
        off_thermostat,
        {"hvac_mode": "heat", "target_temperature": 22.22222222222222},
        current_traits={
            nest_hvac_pb2.EcoModeSettingsTrait.DESCRIPTOR.full_name: eco,
            nest_hvac_pb2.TargetTemperatureSettingsTrait.DESCRIPTOR.full_name: (
                existing_target
            ),
        },
    )

    (update,) = _trait_updates(aioclient_mock)
    assert update.traitRequest.traitLabel == "target_temperature_settings"
    target = _unpack(update.state, nest_hvac_pb2.TargetTemperatureSettingsTrait)
    assert target.enabled.value is True
    assert target.targetTemperature.setpointType == _SET_POINT_TYPE.SET_POINT_TYPE_HEAT
    assert target.targetTemperature.heatingTarget.value == pytest.approx(
        22.22222222222222
    )
    assert target.targetTemperature.coolingTarget.value == pytest.approx(26.0)


async def test_protobuf_thermostat_off_with_temperature_preserves_eco_and_targets(
    client: NestClient, aioclient_mock: AiohttpClientMocker
) -> None:
    """Turning a protobuf thermostat OFF alongside a temperature leaves Eco and targets intact."""
    _mock_trait_updates(aioclient_mock)
    eco = nest_hvac_pb2.EcoModeSettingsTrait()
    eco.ecoTemperatureHeat.enabled = True
    eco.ecoTemperatureHeat.value.value = 14.0
    existing_target = nest_hvac_pb2.TargetTemperatureSettingsTrait()
    existing_target.enabled.value = True
    existing_target.targetTemperature.setpointType = _SET_POINT_TYPE.SET_POINT_TYPE_HEAT
    existing_target.targetTemperature.heatingTarget.value = 19.0

    await client.async_set_device_data(
        _thermostat(),
        {"hvac_mode": "off", "target_temperature": 22.0},
        current_traits={
            nest_hvac_pb2.EcoModeSettingsTrait.DESCRIPTOR.full_name: eco,
            nest_hvac_pb2.TargetTemperatureSettingsTrait.DESCRIPTOR.full_name: (
                existing_target
            ),
        },
    )

    (update,) = _trait_updates(aioclient_mock)
    assert update.traitRequest.traitLabel == "target_temperature_settings"
    target = _unpack(update.state, nest_hvac_pb2.TargetTemperatureSettingsTrait)
    assert target.enabled.value is False
    assert target.targetTemperature.heatingTarget.value == pytest.approx(19.0)


async def test_activating_a_sensor_keeps_the_other_rcs_settings(
    client: NestClient, aioclient_mock: AiohttpClientMocker
) -> None:
    """The sensor is selected on the thermostat without losing its other settings."""
    _mock_trait_updates(aioclient_mock)
    rcs = _RCS(rcsControlMode=_RCS.RcsControlMode.RCS_CONTROL_MODE_SCHEDULE)
    rcs.associatedRcsSensors.add().deviceId.resourceId = TEMP_SENSOR_KEY
    rcs.activeRcsSelection.rcsSourceType = _RCS.RcsSourceType.RCS_SOURCE_TYPE_BACKPLATE

    await client.async_set_device_data(
        _temp_sensor(),
        {"is_active_sensor": True},
        current_traits={_RCS.DESCRIPTOR.full_name: rcs},
    )

    (update,) = _trait_updates(aioclient_mock)
    assert update.traitRequest.resourceId == THERMOSTAT_KEY
    assert update.traitRequest.traitLabel == "remote_comfort_sensing_settings"
    sent = _unpack(update.state, _RCS)
    assert (
        sent.activeRcsSelection.rcsSourceType
        == _RCS.RcsSourceType.RCS_SOURCE_TYPE_SINGLE_SENSOR
    )
    assert sent.activeRcsSelection.activeRcsSensor.resourceId == TEMP_SENSOR_KEY
    assert sent.rcsControlMode == _RCS.RcsControlMode.RCS_CONTROL_MODE_SCHEDULE
    assert [s.deviceId.resourceId for s in sent.associatedRcsSensors] == [
        TEMP_SENSOR_KEY
    ]


async def test_restoring_the_internal_sensor(
    client: NestClient, aioclient_mock: AiohttpClientMocker
) -> None:
    """Restore the backplate without changing the cached remote selection."""
    _mock_trait_updates(aioclient_mock)
    rcs = _RCS()
    rcs.associatedRcsSensors.add().deviceId.resourceId = TEMP_SENSOR_KEY
    rcs.activeRcsSelection.rcsSourceType = (
        _RCS.RcsSourceType.RCS_SOURCE_TYPE_SINGLE_SENSOR
    )
    rcs.activeRcsSelection.activeRcsSensor.resourceId = TEMP_SENSOR_KEY
    await client.async_set_device_data(
        _temp_sensor(),
        {"is_active_sensor": False},
        current_traits={_RCS.DESCRIPTOR.full_name: rcs},
    )
    (update,) = _trait_updates(aioclient_mock)
    assert update.traitRequest.resourceId == THERMOSTAT_KEY
    sent = _unpack(update.state, _RCS)
    assert (
        sent.activeRcsSelection.rcsSourceType
        == _RCS.RcsSourceType.RCS_SOURCE_TYPE_BACKPLATE
    )
    assert not sent.activeRcsSelection.HasField("activeRcsSensor")
    assert sent.associatedRcsSensors == rcs.associatedRcsSensors
    assert rcs.activeRcsSelection.activeRcsSensor.resourceId == TEMP_SENSOR_KEY


async def test_deactivating_an_inactive_sensor_sends_nothing(
    client: NestClient, aioclient_mock: AiohttpClientMocker
) -> None:
    """Turning off a sensor the thermostat isn't using changes nothing."""
    _mock_trait_updates(aioclient_mock)
    rcs = _RCS()
    rcs.activeRcsSelection.rcsSourceType = _RCS.RcsSourceType.RCS_SOURCE_TYPE_BACKPLATE

    await client.async_set_device_data(
        _temp_sensor(),
        {"is_active_sensor": False},
        current_traits={_RCS.DESCRIPTOR.full_name: rcs},
    )

    assert not _trait_updates(aioclient_mock)


async def test_heat_link_boost(
    client: NestClient, aioclient_mock: AiohttpClientMocker
) -> None:
    """A boost sets the hot water settings on the thermostat it hangs off."""
    _mock_trait_updates(aioclient_mock)

    await client.async_set_device_data(
        _heat_link(),
        {
            "hot_water_mode": "schedule",
            "hot_water_boost": True,
            "hot_water_boost_duration": 3600,
        },
    )

    (update,) = _trait_updates(aioclient_mock)
    assert update.traitRequest.resourceId == THERMOSTAT_KEY
    assert update.traitRequest.traitLabel == "hot_water_settings"
    settings = _unpack(update.state, nest_hvac_pb2.HotWaterSettingsTrait)
    assert (
        settings.mode
        == nest_hvac_pb2.HotWaterSettingsTrait.HotWaterMode.HOT_WATER_MODE_SCHEDULE
    )
    assert settings.boostTimerEnd.seconds == pytest.approx(time.time() + 3600, abs=5)


async def test_rest_thermostat_write(
    client: NestClient, aioclient_mock: AiohttpClientMocker
) -> None:
    """A REST thermostat splits updates between shared and device buckets."""
    aioclient_mock.post(PUT_URL, json={})
    thermostat = NestThermostat(
        object_key="device.09AA00AA00AA0AAA",
        serial_number="09AA00AA00AA0AAA",
        name="Thermostat",
        hvac_mode=ThermostatHvacMode.HEAT,
        target_temperature=20.0,
        is_protobuf=False,
    )

    await client.async_set_device_data(
        thermostat,
        {
            "exit_eco": True,
            "hvac_mode": "heat",
            "target_temperature": 21.5,
            "temperature_lock": True,
        },
    )

    objects = aioclient_mock.mock_calls[-1][2]["objects"]
    assert objects == [
        {
            "object_key": "shared.09AA00AA00AA0AAA",
            "op": "MERGE",
            "value": {
                "target_change_pending": True,
                "target_temperature_type": "heat",
                "target_temperature": 21.5,
            },
        },
        {
            "object_key": "device.09AA00AA00AA0AAA",
            "op": "MERGE",
            "value": {
                "eco": {"mode": "schedule"},
                "temperature_lock": True,
            },
        },
    ]


async def test_rest_heat_link_boost(
    client: NestClient, aioclient_mock: AiohttpClientMocker
) -> None:
    """A REST Heat Link writes boost settings to its thermostat's device bucket."""
    aioclient_mock.post(PUT_URL, json={})
    heat_link = NestHeatLink(
        object_key="heatlink.09AA00AA00AA0HL1",
        serial_number="09AA00AA00AA0HL1",
        name="Heat Link",
        associated_thermostat_object_key="device.09AA00AA00AA0AAA",
        is_protobuf=False,
    )

    await client.async_set_device_data(
        heat_link,
        {
            "hot_water_mode": "schedule",
            "hot_water_boost": True,
            "hot_water_boost_duration": 1800,
        },
    )

    objects = aioclient_mock.mock_calls[-1][2]["objects"]
    assert len(objects) == 1
    assert objects[0]["object_key"] == "device.09AA00AA00AA0AAA"
    assert objects[0]["op"] == "MERGE"
    assert objects[0]["value"]["hot_water_active"] is True
    assert objects[0]["value"]["hot_water_boost_time_to_end"] == pytest.approx(
        time.time() + 1800, abs=5
    )
    assert "hot_water_mode" not in objects[0]["value"]


@pytest.mark.parametrize(
    ("object_key", "is_protobuf", "active", "expected_value"),
    [
        (
            "kryptonite.18B430CCCCCC0001",
            False,
            True,
            {
                "active_rcs_sensors": ["kryptonite.18B430CCCCCC0001"],
                "rcs_control_setting": "OVERRIDE",
            },
        ),
        (
            "kryptonite.18B430CCCCCC0001",
            False,
            False,
            {
                "active_rcs_sensors": [],
                "rcs_control_setting": "OFF",
            },
        ),
        (
            "DEVICE_0000000000000007",
            True,
            True,
            {
                "active_rcs_sensors": ["kryptonite.18B430CCCCCC0001"],
                "rcs_control_setting": "OVERRIDE",
            },
        ),
    ],
)
async def test_rest_temp_sensor_active(
    client: NestClient,
    aioclient_mock: AiohttpClientMocker,
    object_key: str,
    is_protobuf: bool,
    active: bool,
    expected_value: dict[str, Any],
) -> None:
    """A sensor paired with a REST thermostat updates rcs_settings via REST; see issue #103."""
    aioclient_mock.post(PUT_URL, json={})
    sensor = NestTempSensor(
        object_key=object_key,
        serial_number="18B430CCCCCC0001",
        name="Sensor",
        associated_thermostat_object_key="device.09AA00AA00AA0AAA",
        is_protobuf=is_protobuf,
    )

    await client.async_set_device_data(sensor, {"is_active_sensor": active})

    objects = aioclient_mock.mock_calls[-1][2]["objects"]
    assert objects == [
        {
            "object_key": "rcs_settings.09AA00AA00AA0AAA",
            "op": "MERGE",
            "value": expected_value,
        }
    ]


async def test_generic_device_write(
    client: NestClient, aioclient_mock: AiohttpClientMocker
) -> None:
    """A Protect setting is merged into its own bucket."""
    aioclient_mock.post(PUT_URL, json={})

    await client.async_set_device_data(_protect(), {"night_light_enable": True})

    objects = aioclient_mock.mock_calls[-1][2]["objects"]
    assert objects == [
        {
            "object_key": "topaz.09AA00AA00AA0AA1",
            "op": "MERGE",
            "value": {"night_light_enable": True},
        }
    ]


@pytest.mark.parametrize("status", [HTTPStatus.UNAUTHORIZED, HTTPStatus.FORBIDDEN])
async def test_write_reports_an_expired_session(
    client: NestClient, aioclient_mock: AiohttpClientMocker, status: int
) -> None:
    """A rejected write asks the caller to reauthenticate and retry."""
    aioclient_mock.post(PUT_URL, status=status, text="nope")

    with pytest.raises(NotAuthenticatedException):
        await client.async_set_device_data(_protect(), {"night_light_enable": True})

    assert len(aioclient_mock.mock_calls) == 2


async def test_write_does_not_retry_a_bad_request(
    client: NestClient, aioclient_mock: AiohttpClientMocker
) -> None:
    """A rejected payload is not worth sending again."""
    aioclient_mock.post(PUT_URL, status=HTTPStatus.BAD_REQUEST, text="nope")

    with pytest.raises(PynestException, match="BAD_REQUEST"):
        await client.async_set_device_data(_protect(), {"night_light_enable": True})

    assert len(aioclient_mock.mock_calls) == 2


async def test_write_retries_a_server_error(
    client: NestClient, aioclient_mock: AiohttpClientMocker
) -> None:
    """A 5xx is retried a few times before giving up."""
    aioclient_mock.post(PUT_URL, status=HTTPStatus.SERVICE_UNAVAILABLE, text="down")

    with pytest.raises(PynestException):
        await client.async_set_device_data(_protect(), {"night_light_enable": True})

    # One session call plus three attempts.
    assert len(aioclient_mock.mock_calls) == 4


def _command_response(code: int = 0, message: str = "") -> bytes:
    """Return a serialized SendCommandResponse carrying the given status."""
    response = v1_pb2.SendCommandResponse()
    response.status.code = code
    response.status.message = message
    return response.SerializeToString()


async def test_protobuf_command(
    client: NestClient, aioclient_mock: AiohttpClientMocker
) -> None:
    """A successful protobuf command is sent once."""
    aioclient_mock.post(SEND_COMMAND_URL, content=_command_response())

    await client.async_set_device_data(_protobuf_lock(), {"bolt_locked": True})

    assert len(aioclient_mock.mock_calls) == 2


@pytest.mark.parametrize(
    ("code", "message", "expected"),
    [
        # INVALID_ARGUMENT, the failure behind issue #33.
        (3, "nope", NonRetryablePynestException),
        (5, "nope", NonRetryablePynestException),
        (7, "nope", NonRetryablePynestException),
        # PERMISSION_DENIED for a stale session, the failure behind issue #81.
        (7, "authentication failed", AuthenticationFailedException),
        (9, "nope", NonRetryablePynestException),
        (16, "nope", NotAuthenticatedException),
    ],
)
async def test_protobuf_command_is_not_retried_when_it_cannot_succeed(
    client: NestClient,
    aioclient_mock: AiohttpClientMocker,
    code: int,
    message: str,
    expected: type[Exception],
) -> None:
    """A rejected command fails immediately rather than being hammered."""
    aioclient_mock.post(SEND_COMMAND_URL, content=_command_response(code, message))

    with pytest.raises(expected):
        await client.async_set_device_data(_protobuf_lock(), {"bolt_locked": True})

    assert len(aioclient_mock.mock_calls) == 2


async def test_protobuf_command_retries_a_transient_status(
    client: NestClient, aioclient_mock: AiohttpClientMocker
) -> None:
    """An UNAVAILABLE command is retried before it is reported."""
    aioclient_mock.post(SEND_COMMAND_URL, content=_command_response(14, "unavailable"))

    with pytest.raises(PynestException):
        await client.async_set_device_data(_protobuf_lock(), {"bolt_locked": True})

    assert len(aioclient_mock.mock_calls) == 4


@pytest.mark.parametrize("status", [HTTPStatus.UNAUTHORIZED, HTTPStatus.FORBIDDEN])
async def test_protobuf_command_reports_an_expired_session(
    client: NestClient, aioclient_mock: AiohttpClientMocker, status: int
) -> None:
    """A rejected protobuf command asks the caller to reauthenticate."""
    aioclient_mock.post(SEND_COMMAND_URL, status=status, text="nope")

    with pytest.raises(NotAuthenticatedException):
        await client.async_set_device_data(_protobuf_lock(), {"bolt_locked": True})


async def test_protobuf_camera_events_raise_an_authentication_error(
    client: NestClient, aioclient_mock: AiohttpClientMocker
) -> None:
    """The client raises and keeps no state: the caller owns the policy.

    See the review on #93: the poll loop refreshes and retries, the media source
    does neither, so a failure counted here would decide for both. The camera is
    raised every time, with no counter and no pause.
    """
    aioclient_mock.post(
        SEND_COMMAND_URL, content=_command_response(7, "authentication failed")
    )
    camera = _protobuf_camera()

    with pytest.raises(AuthenticationFailedException):
        await client.async_get_camera_events(camera)

    # Still no memory of the previous failure: the same answer, raised again.
    with pytest.raises(AuthenticationFailedException):
        await client.async_get_camera_events(camera)

    assert len(aioclient_mock.mock_calls) == 3


async def test_protobuf_camera_events_raise_a_plain_permission_denial(
    client: NestClient, aioclient_mock: AiohttpClientMocker
) -> None:
    """A denial that is not about authentication is raised, not swallowed."""
    aioclient_mock.post(
        SEND_COMMAND_URL,
        content=_command_response(7, "The caller does not have permission"),
    )

    with pytest.raises(NonRetryablePynestException):
        await client.async_get_camera_events(_protobuf_camera())


async def test_protobuf_camera_events_survive_an_expired_session(
    client: NestClient,
) -> None:
    """A poll that succeeds in between does not change what a failure does.

    The camera session token is short-lived, so the event poll runs into an
    expired session regularly; recovering from it is the caller's job (refresh
    and retry). See issue #81.
    """
    expired = AuthenticationFailedException(
        "Command failed with code 7: authentication failed"
    )
    response = v1_pb2.SendCommandResponse()
    response.ParseFromString(_camera_history_response(_EventType.EVENT_MOTION))
    camera = _protobuf_camera()

    with patch.object(
        client,
        "_async_send_command",
        new=AsyncMock(side_effect=[expired, response, expired]),
    ):
        with pytest.raises(AuthenticationFailedException):
            await client.async_get_camera_events(camera)

        events = await client.async_get_camera_events(camera)

        with pytest.raises(AuthenticationFailedException):
            await client.async_get_camera_events(camera)

    assert [event["types"] for event in events] == [["motion"]]


async def test_protobuf_camera_events_raise_a_transient_error(
    client: NestClient, aioclient_mock: AiohttpClientMocker
) -> None:
    """An UNAVAILABLE answer is retried inside the command and then raised."""
    aioclient_mock.post(SEND_COMMAND_URL, content=_command_response(14, "unavailable"))

    with pytest.raises(PynestException):
        await client.async_get_camera_events(_protobuf_camera())

    # One session call plus the three attempts _async_send_command makes.
    assert len(aioclient_mock.mock_calls) == 4


_EventType = nest_history_pb2.CameraObservationHistoryTrait.CameraObservationHistoryResponse.CameraEventTimeWindow.EventType


def _camera_history_response(*event_types: int) -> bytes:
    """Return a serialized camera history answer with one event of these types."""
    history = nest_history_pb2.CameraObservationHistoryTrait.CameraObservationHistoryResponse()
    window = history.cameraEventWindow.add()
    event = window.cameraEvent.add(eventId="event-1")
    event.eventType.extend(event_types)
    event.startTime.seconds = 1790000000
    event.endTime.seconds = 1790000010
    response = v1_pb2.SendCommandResponse()
    operation = response.sendCommandResponse.add().traitOperations.add()
    operation.event.event.Pack(history, type_url_prefix="type.nestlabs.com/")
    return response.SerializeToString()


async def test_protobuf_camera_events_use_the_rest_type_names(
    client: NestClient, aioclient_mock: AiohttpClientMocker
) -> None:
    """Protobuf event types are named like the REST cuepoint API names them."""
    aioclient_mock.post(
        SEND_COMMAND_URL,
        content=_camera_history_response(
            _EventType.EVENT_MOTION,
            _EventType.EVENT_PERSON_TALKING,
            _EventType.EVENT_DOG_BARKING,
            _EventType.EVENT_UNFAMILIAR_FACE,
            _EventType.EVENT_PACKAGE_DELIVERED,
            _EventType.EVENT_ANIMAL_DOG,
        ),
    )
    events = await client.async_get_camera_events(_protobuf_camera())

    assert [event["types"] for event in events] == [
        [
            "motion",
            "person-talking",
            "dog-barking",
            "unfamiliar-face",
            "package-delivered",
            "animal-dog",
        ]
    ]


async def test_protobuf_camera_events_parse_multiple_windows_and_familiar_faces(
    client: NestClient, aioclient_mock: AiohttpClientMocker
) -> None:
    """Multiple event windows retain their own metadata and per-event familiar faces."""
    history = nest_history_pb2.CameraObservationHistoryTrait.CameraObservationHistoryResponse()

    win1 = history.cameraEventWindow.add(uuid="win-1")
    win1.startTime.seconds = 1790000000
    win1.startTime.nanos = 500_000_000
    win1.endTime.seconds = 1790000030
    # Window-level familiarFace must not bleed onto non-face events in the window.
    win1.familiarFace.faceId = "5280"
    win1.familiarFace.faceName = "Jason "

    ev_face = win1.cameraEvent.add(eventId="ev-face")
    ev_face.eventType.append(_EventType.EVENT_FACE)
    ev_face.startTime.seconds = 1790000002
    ev_face.endTime.seconds = 1790000025
    ev_face.familiarFace.faceId = "5280"
    ev_face.familiarFace.faceName = "Jason "

    ev_motion = win1.cameraEvent.add(eventId="ev-motion")
    ev_motion.eventType.append(_EventType.EVENT_MOTION)
    ev_motion.startTime.seconds = 1790000020
    ev_motion.endTime.seconds = 1790000028

    win2 = history.cameraEventWindow.add(uuid="win-2")
    win2.startTime.seconds = 1790001000
    win2.endTime.seconds = 1790001012
    ev_unfamiliar = win2.cameraEvent.add(eventId="ev-unfamiliar")
    ev_unfamiliar.eventType.append(_EventType.EVENT_UNFAMILIAR_FACE)
    ev_unfamiliar.startTime.seconds = 1790001002
    ev_unfamiliar.endTime.seconds = 1790001010
    ev_unfamiliar.familiarFace.faceId = "1761"

    response = v1_pb2.SendCommandResponse()
    op = response.sendCommandResponse.add().traitOperations.add()
    op.event.event.Pack(history, type_url_prefix="type.nestlabs.com/")
    aioclient_mock.post(SEND_COMMAND_URL, content=response.SerializeToString())

    events = await client.async_get_camera_events(_protobuf_camera())

    assert [e["id"] for e in events] == ["ev-unfamiliar", "ev-motion", "ev-face"]
    unfamiliar, motion, face = events
    assert unfamiliar["window_id"] == "win-2"
    assert unfamiliar["window_start_time"] == pytest.approx(1790001000.0)
    assert unfamiliar["window_end_time"] == pytest.approx(1790001012.0)
    assert unfamiliar["face_id"] == "1761"
    assert "face_name" not in unfamiliar

    assert motion["window_id"] == "win-1"
    assert motion["window_start_time"] == pytest.approx(1790000000.5)
    assert motion["window_end_time"] == pytest.approx(1790000030.0)
    assert "face_id" not in motion
    assert "face_name" not in motion

    assert face["window_id"] == "win-1"
    assert face["window_start_time"] == pytest.approx(1790000000.5)
    assert face["window_end_time"] == pytest.approx(1790000030.0)
    assert face["face_id"] == "5280"
    assert face["face_name"] == "Jason"


async def test_protobuf_camera_events_filter_by_types(
    client: NestClient, aioclient_mock: AiohttpClientMocker
) -> None:
    """Filtering protobuf camera events by type narrows results without dropping cache."""
    history = nest_history_pb2.CameraObservationHistoryTrait.CameraObservationHistoryResponse()
    win = history.cameraEventWindow.add(uuid="win-1")
    ev1 = win.cameraEvent.add(eventId="ev-1")
    ev1.eventType.append(_EventType.EVENT_MOTION)
    ev1.startTime.seconds = 1790000000
    ev1.endTime.seconds = 1790000005
    ev2 = win.cameraEvent.add(eventId="ev-2")
    ev2.eventType.append(_EventType.EVENT_FACE)
    ev2.startTime.seconds = 1790000010
    ev2.endTime.seconds = 1790000020

    response = v1_pb2.SendCommandResponse()
    op = response.sendCommandResponse.add().traitOperations.add()
    op.event.event.Pack(history, type_url_prefix="type.nestlabs.com/")
    aioclient_mock.post(SEND_COMMAND_URL, content=response.SerializeToString())

    camera = _protobuf_camera()
    events = await client.async_get_camera_events(camera, types=["face"])

    assert [e["id"] for e in events] == ["ev-2"]
    # Both events were remembered for media lookup before filtering.
    assert set(client._protobuf_camera_events[camera.object_key]) == {"ev-1", "ev-2"}
