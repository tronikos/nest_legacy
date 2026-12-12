"""Event platform for Nest Legacy."""

from collections import OrderedDict
from dataclasses import dataclass
from typing import override

from homeassistant.components.event import (
    DoorbellEventType,
    EventDeviceClass,
    EventEntity,
    EventEntityDescription,
)
from homeassistant.core import Event, HomeAssistant, callback
from homeassistant.helpers.entity_platform import AddConfigEntryEntitiesCallback

from .const import LOGGER
from .coordinator import NestConfigEntry, NestCoordinator
from .entity import NestEntity
from .events import (
    EVENT_TYPE_CAMERA_ANIMAL,
    EVENT_TYPE_CAMERA_FACE,
    EVENT_TYPE_CAMERA_MOTION,
    EVENT_TYPE_CAMERA_PACKAGE_DELIVERED,
    EVENT_TYPE_CAMERA_PACKAGE_RETRIEVED,
    EVENT_TYPE_CAMERA_PERSON,
    EVENT_TYPE_CAMERA_SOUND,
    EVENT_TYPE_CAMERA_VEHICLE,
    EVENT_TYPE_DOORBELL_CHIME,
    NEST_EVENT_TYPE_PRIORITY,
    NEST_LEGACY_EVENT,
)
from .pynest.models import NestCamera, NestDevice, NestDoorbell

PARALLEL_UPDATES = 0

# Maps Nest event types, as the REST cuepoint API names them (the client gives
# protobuf events the same names), to Home Assistant event types
_NEST_EVENT_TYPE_MAP = {
    "motion": EVENT_TYPE_CAMERA_MOTION,
    "person": EVENT_TYPE_CAMERA_PERSON,
    "sound": EVENT_TYPE_CAMERA_SOUND,
    "person-talking": EVENT_TYPE_CAMERA_SOUND,  # Grouped with sound
    "dog-barking": EVENT_TYPE_CAMERA_SOUND,
    "face": EVENT_TYPE_CAMERA_FACE,
    "unfamiliar-face": EVENT_TYPE_CAMERA_FACE,
    "animal": EVENT_TYPE_CAMERA_ANIMAL,
    "animal-dog": EVENT_TYPE_CAMERA_ANIMAL,
    "animal-cat": EVENT_TYPE_CAMERA_ANIMAL,
    "vehicle": EVENT_TYPE_CAMERA_VEHICLE,
    "package-delivered": EVENT_TYPE_CAMERA_PACKAGE_DELIVERED,
    "package-retrieved": EVENT_TYPE_CAMERA_PACKAGE_RETRIEVED,
    "doorbell": EVENT_TYPE_DOORBELL_CHIME,
}


_MAX_SEEN_EVENTS = 1000


@dataclass(frozen=True, kw_only=True)
class NestEventEntityDescription(EventEntityDescription):
    """Entity description for Nest event entities."""

    event_filter: list[str]
    """A list of Nest API event types that this entity will handle."""
    device_types: tuple[type[NestDevice], ...]
    """The device types this entity is for."""


_DESCRIPTIONS: tuple[NestEventEntityDescription, ...] = (
    NestEventEntityDescription(
        key="chime",
        translation_key="chime",
        device_class=EventDeviceClass.DOORBELL,
        event_types=[DoorbellEventType.RING],
        event_filter=["doorbell"],
        device_types=(NestDoorbell,),
    ),
    NestEventEntityDescription(
        key="motion",
        translation_key="motion",
        device_class=EventDeviceClass.MOTION,
        event_types=[
            EVENT_TYPE_CAMERA_MOTION,
            EVENT_TYPE_CAMERA_PERSON,
            EVENT_TYPE_CAMERA_SOUND,
            EVENT_TYPE_CAMERA_FACE,
            EVENT_TYPE_CAMERA_ANIMAL,
            EVENT_TYPE_CAMERA_VEHICLE,
            EVENT_TYPE_CAMERA_PACKAGE_DELIVERED,
            EVENT_TYPE_CAMERA_PACKAGE_RETRIEVED,
        ],
        event_filter=[
            "motion",
            "person",
            "sound",
            "face",
            "person-talking",
            "dog-barking",
            "unfamiliar-face",
            "animal",
            "animal-dog",
            "animal-cat",
            "vehicle",
            "package-delivered",
            "package-retrieved",
        ],
        device_types=(NestCamera,),
    ),
)


async def async_setup_entry(
    hass: HomeAssistant,
    entry: NestConfigEntry,
    async_add_entities: AddConfigEntryEntitiesCallback,
) -> None:
    """Set up the event platform from a config entry."""
    coordinator = entry.runtime_data
    entities: list[NestEventEntity] = []

    for device in coordinator.data.values():
        for description in _DESCRIPTIONS:
            if not isinstance(device, description.device_types):
                continue
            entities.append(NestEventEntity(coordinator, device, description))

    async_add_entities(entities)


class NestEventEntity(NestEntity[NestDevice], EventEntity):
    """Representation of a Nest event entity."""

    entity_description: NestEventEntityDescription

    def __init__(
        self,
        coordinator: NestCoordinator,
        device: NestDevice,
        description: NestEventEntityDescription,
    ) -> None:
        """Initialize the event entity."""
        super().__init__(coordinator, device)
        self.entity_description = description
        self._attr_unique_id = f"{device.serial_number}-{description.key}"
        self._seen_events: OrderedDict[str, tuple[str, str | None, str | None]] = (
            OrderedDict()
        )

    @callback
    def _async_handle_event(self, event: Event) -> None:
        """Handle the bus event."""
        event_data = event.data
        if event_data.get("serial_number") != self.device.serial_number:
            return

        nest_event = event_data.get("nest_event", {})
        nest_event_types = nest_event.get("types", [])

        # Find the single most specific matching type via the priority list.
        nest_type = next(
            (
                t
                for t in NEST_EVENT_TYPE_PRIORITY
                if t in nest_event_types and t in self.entity_description.event_filter
            ),
            None,
        )
        if nest_type is None:
            return

        event_type = _NEST_EVENT_TYPE_MAP.get(nest_type)
        if not event_type:
            LOGGER.warning(
                "Received unmapped Nest event type '%s' for device %s",
                nest_type,
                self.device.serial_number,
            )
            return

        # Doorbell event entities now have a standard `ring` event type.
        # Integrations that use `EventDeviceClass.DOORBELL` must fire the
        # standardized `DoorbellEventType.RING` event type.
        if event_type == EVENT_TYPE_DOORBELL_CHIME:
            event_type = DoorbellEventType.RING

        nest_event_id = nest_event.get("id")
        face_id = nest_event.get("face_id") or None
        face_name = nest_event.get("face_name") or None
        if nest_event_id:
            prev = self._seen_events.get(nest_event_id)
            if prev is not None:
                prev_type, prev_face_id, prev_face_name = prev
                face_enriched = event_type == EVENT_TYPE_CAMERA_FACE and (
                    (prev_face_id is None and face_id is not None)
                    or (prev_face_name is None and face_name is not None)
                )
                if event_type == prev_type and not face_enriched:
                    return
                self._seen_events.move_to_end(nest_event_id)
                self._seen_events[nest_event_id] = (
                    event_type,
                    face_id or prev_face_id,
                    face_name or prev_face_name,
                )
            else:
                self._seen_events[nest_event_id] = (event_type, face_id, face_name)
                while len(self._seen_events) > _MAX_SEEN_EVENTS:
                    self._seen_events.popitem(last=False)

        attributes = {
            "nest_event_id": nest_event_id,
            "window_id": nest_event.get("window_id"),
            "window_start_time": nest_event.get("window_start_time"),
            "window_end_time": nest_event.get("window_end_time"),
            "camera_uuid": nest_event.get("camera_uuid"),
            "start_time": nest_event.get("start_time"),
            "end_time": nest_event.get("end_time"),
            "playback_time": nest_event.get("playback_time"),
            "in_progress": nest_event.get("in_progress"),
            "face_id": nest_event.get("face_id"),
            "face_name": nest_event.get("face_name"),
            "zone_ids": nest_event.get("zone_ids"),
            "importance": nest_event.get("importance"),
            "is_important": nest_event.get("is_important"),
            "face_category": nest_event.get("face_category"),
            "all_event_types": nest_event_types,
        }

        self._trigger_event(event_type, attributes)
        self.async_write_ha_state()

    @override
    async def async_added_to_hass(self) -> None:
        """Register callbacks."""
        await super().async_added_to_hass()
        self.async_on_remove(
            self.hass.bus.async_listen(NEST_LEGACY_EVENT, self._async_handle_event)
        )
