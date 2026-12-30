"""Tests for the Nest Legacy select platform."""

import asyncio
from copy import deepcopy
from typing import Any
from unittest.mock import AsyncMock

from custom_components.nest_legacy.pynest.protobuf_gen.nest.trait import (
    hvac_pb2 as nest_hvac_pb2,
)
from custom_components.nest_legacy.pynest.protobuf_gen.weave.trait import (
    description_pb2 as weave_description_pb2,
)
import pytest
from syrupy.assertion import SnapshotAssertion

from homeassistant.components.select import (
    ATTR_OPTION,
    DOMAIN as SELECT_DOMAIN,
    SERVICE_SELECT_OPTION,
)
from homeassistant.const import ATTR_ENTITY_ID, STATE_UNAVAILABLE, Platform
from homeassistant.core import HomeAssistant
from homeassistant.exceptions import HomeAssistantError, ServiceValidationError
from homeassistant.helpers import entity_registry as er

from . import setup_integration
from .const import TEMP_SENSOR_KEY, TEMP_SENSOR_SERIAL, THERMOSTAT_KEY, dual_fuel_trait

from pytest_homeassistant.common import MockConfigEntry, snapshot_platform

BRIGHTNESS_ENTITY = "select.hallway_hallway_protect_night_light_brightness"
HOME_AWAY_ENTITY = "select.test_home"
OVERRIDE_ENTITY = "select.hallway_hallway_upstairs_dual_fuel_breakpoint_override"
SENSOR_ENTITY = "select.hallway_hallway_upstairs_active_temperature_sensor"
_RCS = nest_hvac_pb2.RemoteComfortSensingSettingsTrait
_RCS_KEY = _RCS.DESCRIPTOR.full_name
_TRAIT_KEY = nest_hvac_pb2.EquipmentSettingsTrait.DESCRIPTOR.full_name


@pytest.fixture
def platforms() -> list[Platform]:
    """Set up only this platform."""
    return [Platform.SELECT]


@pytest.mark.usefixtures("entity_registry_enabled_by_default")
async def test_entities(
    hass: HomeAssistant,
    init_integration: MockConfigEntry,
    entity_registry: er.EntityRegistry,
    snapshot: SnapshotAssertion,
) -> None:
    """All select entities are created as expected."""
    await snapshot_platform(hass, entity_registry, snapshot, init_integration.entry_id)


async def test_night_light_brightness(
    hass: HomeAssistant,
    init_integration: MockConfigEntry,
    mock_nest_client: AsyncMock,
) -> None:
    """The Protect pathlight brightness maps onto the numeric API levels."""
    state = hass.states.get(BRIGHTNESS_ENTITY)
    assert state is not None
    assert state.state == "medium"
    assert state.attributes["options"] == ["low", "medium", "high"]

    await hass.services.async_call(
        SELECT_DOMAIN,
        SERVICE_SELECT_OPTION,
        {ATTR_ENTITY_ID: BRIGHTNESS_ENTITY, ATTR_OPTION: "high"},
        blocking=True,
    )

    _, data = mock_nest_client.async_set_device_data.call_args[0]
    assert data == {"night_light_brightness": 3}


async def test_home_away_mode(
    hass: HomeAssistant,
    init_integration: MockConfigEntry,
    mock_nest_client: AsyncMock,
) -> None:
    """The structure exposes the home/away modes the app offers."""
    state = hass.states.get(HOME_AWAY_ENTITY)
    assert state is not None
    assert state.state == "home"

    await hass.services.async_call(
        SELECT_DOMAIN,
        SERVICE_SELECT_OPTION,
        {ATTR_ENTITY_ID: HOME_AWAY_ENTITY, ATTR_OPTION: "away"},
        blocking=True,
    )

    _, data = mock_nest_client.async_set_device_data.call_args[0]
    assert data == {"mode": "away"}


@pytest.mark.parametrize(
    ("override", "expected"),
    [
        ("DUAL_FUEL_OVERRIDE_NONE", "none"),
        ("DUAL_FUEL_OVERRIDE_ALWAYS_ALT", "always_alternate_heat"),
        ("DUAL_FUEL_OVERRIDE_ALWAYS_PRIMARY", "never_alternate_heat"),
    ],
)
async def test_dual_fuel_override_state(
    hass: HomeAssistant,
    mock_config_entry: MockConfigEntry,
    mock_nest_client: AsyncMock,
    observe_data: dict[str, dict[str, Any]],
    override: str,
    expected: str,
) -> None:
    """Every override the thermostat can report has a matching option."""
    observe_data[THERMOSTAT_KEY][_TRAIT_KEY] = dual_fuel_trait(
        override=getattr(
            nest_hvac_pb2.EquipmentSettingsTrait.DualFuelOverride, override
        )
    )
    await setup_integration(hass, mock_config_entry)

    state = hass.states.get(OVERRIDE_ENTITY)
    assert state is not None
    assert state.state == expected


async def test_select_dual_fuel_override(
    hass: HomeAssistant,
    init_integration: MockConfigEntry,
    mock_nest_client: AsyncMock,
) -> None:
    """Choosing an override sends the option straight through; see issue #60."""
    await hass.services.async_call(
        SELECT_DOMAIN,
        SERVICE_SELECT_OPTION,
        {ATTR_ENTITY_ID: OVERRIDE_ENTITY, ATTR_OPTION: "always_alternate_heat"},
        blocking=True,
    )

    _, data = mock_nest_client.async_set_device_data.call_args[0]
    assert data == {"dual_fuel_breakpoint_override": "always_alternate_heat"}


async def _select_sensor(hass: HomeAssistant, option: str) -> None:
    """Select the temperature source through the Home Assistant service."""
    await hass.services.async_call(
        SELECT_DOMAIN,
        SERVICE_SELECT_OPTION,
        {ATTR_ENTITY_ID: SENSOR_ENTITY, ATTR_OPTION: option},
        blocking=True,
    )


async def test_active_temperature_sensor(
    hass: HomeAssistant,
    init_integration: MockConfigEntry,
    mock_nest_client: AsyncMock,
    observe_data: dict[str, dict[str, Any]],
    observe_results: asyncio.Queue[Any],
) -> None:
    """Commands target the remote sensor but only Nest updates change the selection."""
    state = hass.states.get(SENSOR_ENTITY)
    assert state.state == "internal"
    assert state.attributes["options"] == ["internal", "Study Sensor"]
    await _select_sensor(hass, "internal")
    mock_nest_client.async_set_device_data.assert_not_awaited()

    await _select_sensor(hass, "Study Sensor")
    call = mock_nest_client.async_set_device_data.call_args
    sensor, data = call.args
    assert sensor.object_key == TEMP_SENSOR_KEY
    assert data == {"is_active_sensor": True}
    assert (
        call.kwargs["current_traits"][_RCS_KEY]
        == observe_data[THERMOSTAT_KEY][_RCS_KEY]
    )
    assert hass.states.get(SENSOR_ENTITY).state == "internal"

    rcs = deepcopy(observe_data[THERMOSTAT_KEY][_RCS_KEY])
    rcs.activeRcsSelection.rcsSourceType = (
        _RCS.RcsSourceType.RCS_SOURCE_TYPE_SINGLE_SENSOR
    )
    rcs.activeRcsSelection.activeRcsSensor.resourceId = TEMP_SENSOR_KEY
    observe_results.put_nowait({THERMOSTAT_KEY: {_RCS_KEY: rcs}})
    await hass.async_block_till_done()
    assert hass.states.get(SENSOR_ENTITY).state == "Study Sensor"

    await _select_sensor(hass, "internal")
    sensor, data = mock_nest_client.async_set_device_data.call_args.args
    assert sensor.object_key == TEMP_SENSOR_KEY
    assert data == {"is_active_sensor": False}
    assert hass.states.get(SENSOR_ENTITY).state == "Study Sensor"

    rcs = deepcopy(rcs)
    rcs.activeRcsSelection.rcsSourceType = _RCS.RcsSourceType.RCS_SOURCE_TYPE_BACKPLATE
    rcs.activeRcsSelection.ClearField("activeRcsSensor")
    observe_results.put_nowait({THERMOSTAT_KEY: {_RCS_KEY: rcs}})
    await hass.async_block_till_done()
    assert hass.states.get(SENSOR_ENTITY).state == "internal"


async def test_duplicate_sensor_names(
    hass: HomeAssistant,
    mock_config_entry: MockConfigEntry,
    mock_nest_client: AsyncMock,
    observe_data: dict[str, dict[str, Any]],
) -> None:
    """Same-named sensors remain distinct and switching remotes takes one command."""
    other = "DEVICE_0000000000000007"
    traits = observe_data[other] = deepcopy(observe_data[TEMP_SENSOR_KEY])
    traits[
        weave_description_pb2.DeviceIdentityTrait.DESCRIPTOR.full_name
    ].serialNumber = "18B430DDDDDD0006"
    rcs = observe_data[THERMOSTAT_KEY][_RCS_KEY]
    rcs.associatedRcsSensors.add().deviceId.resourceId = other
    rcs.activeRcsSelection.rcsSourceType = (
        _RCS.RcsSourceType.RCS_SOURCE_TYPE_SINGLE_SENSOR
    )
    rcs.activeRcsSelection.activeRcsSensor.resourceId = TEMP_SENSOR_KEY
    await setup_integration(hass, mock_config_entry)
    state = hass.states.get(SENSOR_ENTITY)
    assert state.state == "Study Sensor"
    assert state.attributes["options"] == ["internal", "Study Sensor", "Study Sensor_2"]
    await _select_sensor(hass, "Study Sensor_2")
    mock_nest_client.async_set_device_data.assert_awaited_once()
    sensor, data = mock_nest_client.async_set_device_data.call_args.args
    assert sensor.object_key == other
    assert data == {"is_active_sensor": True}


async def test_invalid_or_failed_sensor_selection(
    hass: HomeAssistant,
    init_integration: MockConfigEntry,
    mock_nest_client: AsyncMock,
) -> None:
    """Reject unpaired sensors and surface failed commands without changing state."""
    with pytest.raises(ServiceValidationError):
        await _select_sensor(hass, "Other room")
    mock_nest_client.async_set_device_data.assert_not_awaited()
    mock_nest_client.async_set_device_data.side_effect = TimeoutError
    with pytest.raises(HomeAssistantError):
        await _select_sensor(hass, "Study Sensor")
    assert hass.states.get(SENSOR_ENTITY).state == "internal"


@pytest.mark.parametrize(
    "source",
    [
        _RCS.RcsSourceType.RCS_SOURCE_TYPE_UNSPECIFIED,
        _RCS.RcsSourceType.RCS_SOURCE_TYPE_MULTI_SENSOR,
        _RCS.RcsSourceType.RCS_SOURCE_TYPE_SINGLE_SENSOR,
    ],
)
async def test_unresolved_sensor_selection(
    hass: HomeAssistant,
    mock_config_entry: MockConfigEntry,
    mock_nest_client: AsyncMock,
    observe_data: dict[str, dict[str, Any]],
    source: int,
) -> None:
    """Missing, grouped or unrecognized sensor IDs must not imply the backplate."""
    rcs = observe_data[THERMOSTAT_KEY][_RCS_KEY]
    rcs.activeRcsSelection.rcsSourceType = source
    await setup_integration(hass, mock_config_entry)
    assert hass.states.get(SENSOR_ENTITY).state == STATE_UNAVAILABLE


async def test_no_paired_sensors(
    hass: HomeAssistant,
    mock_config_entry: MockConfigEntry,
    mock_nest_client: AsyncMock,
    observe_data: dict[str, dict[str, Any]],
) -> None:
    """A standalone thermostat gets no sensor select."""
    del observe_data[THERMOSTAT_KEY][_RCS_KEY]
    await setup_integration(hass, mock_config_entry)
    assert hass.states.get(SENSOR_ENTITY) is None


@pytest.mark.parametrize(
    ("active", "expected"),
    [
        (None, STATE_UNAVAILABLE),
        ([], "internal"),
        ([f"kryptonite.{TEMP_SENSOR_SERIAL}"], "Study Sensor"),
        ([f"kryptonite.{TEMP_SENSOR_SERIAL}", "kryptonite.other"], STATE_UNAVAILABLE),
    ],
)
async def test_rest_temperature_source(
    hass: HomeAssistant,
    mock_config_entry: MockConfigEntry,
    mock_nest_client: AsyncMock,
    app_launch_data: dict[str, Any],
    observe_data: dict[str, dict[str, Any]],
    active: list[str] | None,
    expected: str,
) -> None:
    """A REST thermostat may control a protobuf sensor without any dual fuel traits."""
    del observe_data[THERMOSTAT_KEY]
    serial = "15AA00AA00AA0AAA"
    app_launch_data[f"device.{serial}"] = {
        "serial_number": serial,
        "where_id": "where-hallway",
        "description": "Upstairs",
    }
    app_launch_data[f"shared.{serial}"] = {
        "current_temperature": 20.0,
        "can_heat": True,
    }
    app_launch_data[f"track.{serial}"] = {"online": True}
    settings = {"associated_rcs_sensors": [f"kryptonite.{TEMP_SENSOR_SERIAL}"]}
    if active is not None:
        settings["active_rcs_sensors"] = active
    app_launch_data[f"rcs_settings.{serial}"] = settings
    await setup_integration(hass, mock_config_entry)
    assert hass.states.get(SENSOR_ENTITY).state == expected
    if expected != STATE_UNAVAILABLE:
        await _select_sensor(hass, "internal" if active else "Study Sensor")
        call = mock_nest_client.async_set_device_data.call_args
        sensor, data = call.args
        assert sensor.associated_thermostat_object_key == f"device.{serial}"
        assert data == {"is_active_sensor": not active}
        assert call.kwargs == {"current_traits": None}
