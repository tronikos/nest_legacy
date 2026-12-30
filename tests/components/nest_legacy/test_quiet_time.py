"""Test the Quiet Time action and native doorbell settings."""

from datetime import UTC, datetime
from typing import Any
from unittest.mock import AsyncMock, MagicMock, patch

from custom_components.nest_legacy.const import DOMAIN
from custom_components.nest_legacy.pynest.client import NestClient
from custom_components.nest_legacy.pynest.models import NestDoorbell
from custom_components.nest_legacy.pynest.parser import NestParser
from custom_components.nest_legacy.pynest.protobuf_gen.nest.trait.product import (
    camera_pb2,
    doorbell_pb2,
)
import pytest

from homeassistant.const import ATTR_ENTITY_ID, Platform
from homeassistant.core import HomeAssistant
from homeassistant.exceptions import ServiceValidationError

from .const import CAMERA_KEY

from pytest_homeassistant.common import MockConfigEntry

DOORBELL = "camera.front_door_front_door_doorbell"
NOW = datetime(2026, 1, 1, tzinfo=UTC)


@pytest.fixture
def platforms() -> list[Platform]:
    """Load the camera and end-time sensor."""
    return [Platform.CAMERA, Platform.SENSOR]


@pytest.fixture
def quiet_doorbell(observe_data: dict[str, dict[str, Any]]) -> None:
    """Advertise Quiet Time on the protobuf camera."""
    traits = observe_data[CAMERA_KEY]
    chime = doorbell_pb2.DoorbellIndoorChimeSettingsTrait(chimeEnabled=True)
    quiet = camera_pb2.QuietTimeSettingsTrait()
    quiet.quietTimeEnds.FromSeconds(int(NOW.timestamp()))
    for value in (chime, quiet):
        traits[value.DESCRIPTOR.full_name] = value


@pytest.mark.usefixtures("quiet_doorbell")
@pytest.mark.parametrize("minutes", [0, 30, 60, 90, 120, 180])
async def test_set_quiet_time(
    hass: HomeAssistant,
    init_integration: MockConfigEntry,
    mock_nest_client: AsyncMock,
    minutes: int,
) -> None:
    """Send only a native expiry; cancelling never toggles the chime."""
    entity = next(
        state
        for state in hass.states.async_all("camera")
        if state.entity_id != DOORBELL
    )
    with patch("custom_components.nest_legacy.camera.dt_util.utcnow", return_value=NOW):
        await hass.services.async_call(
            DOMAIN,
            "set_quiet_time",
            {ATTR_ENTITY_ID: entity.entity_id, "duration": {"minutes": minutes}},
            blocking=True,
        )
    device, data = mock_nest_client.async_set_device_data.call_args.args
    assert device.quiet_time_ends == int(NOW.timestamp())
    assert data == {
        "quiet_time_ends": int(NOW.timestamp()) + minutes * 60 if minutes else 0
    }
    assert [
        s.state
        for s in hass.states.async_all("sensor")
        if "quiet_time_ends" in s.entity_id
    ] == [NOW.isoformat()]


@pytest.mark.usefixtures("quiet_doorbell")
async def test_reject_quiet_time(
    hass: HomeAssistant,
    init_integration: MockConfigEntry,
    mock_nest_client: AsyncMock,
) -> None:
    """Reject an unsupported device and an unsupported duration before sending."""
    for entity in hass.states.async_all("camera"):
        with pytest.raises(ServiceValidationError):
            await hass.services.async_call(
                DOMAIN,
                "set_quiet_time",
                {
                    ATTR_ENTITY_ID: entity.entity_id,
                    "duration": {"minutes": 30 if entity.entity_id == DOORBELL else 1},
                },
                blocking=True,
            )
    mock_nest_client.async_set_device_data.assert_not_awaited()


@pytest.mark.parametrize("expires", [0, 1800000000])
async def test_quiet_time_message(expires: int) -> None:
    """Build the exact trait update, preserving the observed state."""
    client = NestClient(session=MagicMock(), enable_protobuf_camera=True)
    device = NestDoorbell(
        object_key=CAMERA_KEY,
        name="Door",
        serial_number="test",
        location="Front",
        model="Doorbell",
        is_protobuf=True,
        quiet_time_ends=99,
    )
    observed = camera_pb2.QuietTimeSettingsTrait()
    observed.quietTimeEnds.FromSeconds(99)
    with patch.object(client, "_async_update_trait_state") as update:
        await client.async_set_device_data(
            device,
            {"quiet_time_ends": expires},
            {observed.DESCRIPTOR.full_name: observed},
        )
    req = update.call_args.args[0]
    assert req.traitRequest.resourceId == CAMERA_KEY
    assert req.traitRequest.traitLabel == "quiet_time_settings"
    actual = camera_pb2.QuietTimeSettingsTrait()
    assert req.state.Unpack(actual)
    assert actual.HasField("quietTimeEnds") is bool(expires)
    assert actual.quietTimeEnds.seconds == expires
    assert observed.quietTimeEnds.seconds == 99


@pytest.mark.parametrize("expires", [0, 1800000000])
async def test_quiet_time_legacy(app_launch_data: dict[str, Any], expires: int) -> None:
    """Read an inactive legacy timer and send a decimal expiry, not a boolean."""
    key = "quartz.18B430CCCCCC0002"
    app_launch_data[key]["properties"]["doorbell.quiet_time.enabled_until"] = "0"
    devices = NestParser().parse_all(app_launch_data).devices
    device = next(item for item in devices if item.object_key == key)
    assert isinstance(device, NestDoorbell)
    assert device.quiet_time_ends == 0
    session = MagicMock()
    response = session.post.return_value.__aenter__.return_value
    response.json = AsyncMock(return_value={"status": 0})
    client = NestClient(session=session)
    with patch.object(client, "_get_camera_headers", return_value={}):
        await client.async_set_device_data(device, {"quiet_time_ends": expires})
    assert session.post.call_args.kwargs["data"] == {
        "uuid": "18B430CCCCCC0002",
        "doorbell.quiet_time.enabled_until": str(expires),
    }
