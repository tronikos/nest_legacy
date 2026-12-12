"""Tests for the Nest Legacy event platform."""

from typing import Any

from custom_components.nest_legacy.events import NEST_LEGACY_EVENT
import pytest
from syrupy.assertion import SnapshotAssertion

from homeassistant.components.event import ATTR_EVENT_TYPE, DoorbellEventType
from homeassistant.const import STATE_UNKNOWN, Platform
from homeassistant.core import HomeAssistant
from homeassistant.helpers import entity_registry as er

from pytest_homeassistant.common import MockConfigEntry, snapshot_platform

CHIME_ENTITY = "event.front_door_front_door_doorbell_chime"
MOTION_ENTITY = "event.front_door_front_door_doorbell_motion"
CAMERA_SERIAL = "18B430CCCCCC0002"


@pytest.fixture
def platforms() -> list[Platform]:
    """Set up only this platform."""
    return [Platform.EVENT]


@pytest.mark.usefixtures("entity_registry_enabled_by_default")
async def test_entities(
    hass: HomeAssistant,
    init_integration: MockConfigEntry,
    entity_registry: er.EntityRegistry,
    snapshot: SnapshotAssertion,
) -> None:
    """All event entities are created as expected."""
    await snapshot_platform(hass, entity_registry, snapshot, init_integration.entry_id)


def _fire(hass: HomeAssistant, types: list[str], **extra: Any) -> None:
    """Fire the bus event the coordinator publishes for a camera event."""
    hass.bus.async_fire(
        NEST_LEGACY_EVENT,
        {
            "serial_number": CAMERA_SERIAL,
            "nest_event": {"id": "event-1", "types": types, **extra},
        },
    )


async def test_doorbell_press_uses_the_standard_ring_type(
    hass: HomeAssistant, init_integration: MockConfigEntry
) -> None:
    """A doorbell press is reported as the standard ring event type."""
    assert hass.states.get(CHIME_ENTITY).state == STATE_UNKNOWN

    _fire(hass, ["doorbell"])
    await hass.async_block_till_done()

    state = hass.states.get(CHIME_ENTITY)
    assert state is not None
    assert state.attributes[ATTR_EVENT_TYPE] == DoorbellEventType.RING
    assert state.attributes["nest_event_id"] == "event-1"


async def test_most_specific_type_wins(
    hass: HomeAssistant, init_integration: MockConfigEntry
) -> None:
    """An event carrying several types is reported as the richest one."""
    _fire(hass, ["motion", "person", "face"], face_name="Someone")
    await hass.async_block_till_done()

    state = hass.states.get(MOTION_ENTITY)
    assert state is not None
    assert state.attributes[ATTR_EVENT_TYPE] == "camera_face"
    assert state.attributes["all_event_types"] == ["motion", "person", "face"]
    assert state.attributes["face_name"] == "Someone"


async def test_events_for_other_devices_are_ignored(
    hass: HomeAssistant, init_integration: MockConfigEntry
) -> None:
    """An event for a different camera does not update this entity."""
    hass.bus.async_fire(
        NEST_LEGACY_EVENT,
        {
            "serial_number": "some-other-camera",
            "nest_event": {"id": "event-2", "types": ["doorbell"]},
        },
    )
    await hass.async_block_till_done()

    assert hass.states.get(CHIME_ENTITY).state == STATE_UNKNOWN


async def test_unrelated_event_types_are_ignored(
    hass: HomeAssistant, init_integration: MockConfigEntry
) -> None:
    """A motion event does not ring the chime entity."""
    _fire(hass, ["motion"])
    await hass.async_block_till_done()

    assert hass.states.get(CHIME_ENTITY).state == STATE_UNKNOWN
    assert hass.states.get(MOTION_ENTITY).state != STATE_UNKNOWN


@pytest.mark.parametrize(
    "types",
    [["sound"], ["sound", "person-talking"], ["sound", "dog-barking"]],
)
async def test_sound_events(
    hass: HomeAssistant, init_integration: MockConfigEntry, types: list[str]
) -> None:
    """Sounds are reported under the names the REST cuepoint API uses."""
    _fire(hass, types)
    await hass.async_block_till_done()

    state = hass.states.get(MOTION_ENTITY)
    assert state is not None
    assert state.attributes[ATTR_EVENT_TYPE] == "camera_sound"


@pytest.mark.parametrize(
    ("types", "expected"),
    [
        (["motion", "animal"], "camera_animal"),
        (["motion", "animal", "animal-dog"], "camera_animal"),
        (["motion", "animal", "animal-cat"], "camera_animal"),
        (["motion", "person", "animal"], "camera_person"),
    ],
)
async def test_animal_events(
    hass: HomeAssistant,
    init_integration: MockConfigEntry,
    types: list[str],
    expected: str,
) -> None:
    """An animal sighting is reported unless a person was also seen."""
    _fire(hass, types)
    await hass.async_block_till_done()

    state = hass.states.get(MOTION_ENTITY)
    assert state is not None
    assert state.attributes[ATTR_EVENT_TYPE] == expected


@pytest.mark.parametrize(
    ("types", "expected"),
    [
        (["motion", "vehicle"], "camera_vehicle"),
        (["motion", "person", "vehicle"], "camera_person"),
        (["motion", "person", "package-delivered"], "camera_package_delivered"),
        (["motion", "face", "package-retrieved"], "camera_package_retrieved"),
    ],
)
async def test_vehicle_and_package_events(
    hass: HomeAssistant,
    init_integration: MockConfigEntry,
    types: list[str],
    expected: str,
) -> None:
    """A package event wins over the person carrying it, a vehicle does not."""
    _fire(hass, types)
    await hass.async_block_till_done()

    state = hass.states.get(MOTION_ENTITY)
    assert state is not None
    assert state.attributes[ATTR_EVENT_TYPE] == expected


async def test_event_exposes_window_attributes(
    hass: HomeAssistant, init_integration: MockConfigEntry
) -> None:
    """Window metadata and face details are exposed on the event entity."""
    _fire(
        hass,
        ["face"],
        window_id="1630600866",
        window_start_time=1790000000.5,
        window_end_time=1790000036.8,
        face_id="5280",
        face_name="Jason",
    )
    await hass.async_block_till_done()

    state = hass.states.get(MOTION_ENTITY)
    assert state is not None
    assert state.attributes[ATTR_EVENT_TYPE] == "camera_face"
    assert state.attributes["window_id"] == "1630600866"
    assert state.attributes["window_start_time"] == 1790000000.5
    assert state.attributes["window_end_time"] == 1790000036.8
    assert state.attributes["face_id"] == "5280"
    assert state.attributes["face_name"] == "Jason"


async def test_event_upgrade_from_person_to_face_does_not_double_ring_chime(
    hass: HomeAssistant, init_integration: MockConfigEntry
) -> None:
    """Upgrading an event to face fires motion again without re-triggering chime."""
    chime_states: list[str] = []
    motion_types: list[str | None] = []

    def _record(event: Any) -> None:
        entity_id = event.data["entity_id"]
        new_state = event.data["new_state"]
        if entity_id == CHIME_ENTITY:
            chime_states.append(new_state.state)
        elif entity_id == MOTION_ENTITY:
            motion_types.append(new_state.attributes.get(ATTR_EVENT_TYPE))

    hass.bus.async_listen("state_changed", _record)

    _fire(hass, ["doorbell", "person"])
    await hass.async_block_till_done()

    # Same event ID upgraded to face with identity.
    _fire(hass, ["doorbell", "face"], face_id="5280", face_name="Jason")
    await hass.async_block_till_done()

    # Duplicate delivery with identical face details is ignored.
    _fire(hass, ["doorbell", "face"], face_id="5280", face_name="Jason")
    await hass.async_block_till_done()

    assert len(chime_states) == 1
    assert motion_types == ["camera_person", "camera_face"]
    state = hass.states.get(MOTION_ENTITY)
    assert state is not None
    assert state.attributes["face_id"] == "5280"
    assert state.attributes["face_name"] == "Jason"


async def test_event_enriches_face_identity_on_same_face_event(
    hass: HomeAssistant, init_integration: MockConfigEntry
) -> None:
    """A face event that initially lacked face_name re-triggers once the name arrives."""
    seen_names: list[str | None] = []

    def _record(event: Any) -> None:
        if event.data["entity_id"] == MOTION_ENTITY:
            seen_names.append(event.data["new_state"].attributes.get("face_name"))

    hass.bus.async_listen("state_changed", _record)

    _fire(hass, ["face"], face_id="5280")
    await hass.async_block_till_done()
    _fire(hass, ["face"], face_id="5280", face_name="Jason")
    await hass.async_block_till_done()

    assert seen_names == [None, "Jason"]
