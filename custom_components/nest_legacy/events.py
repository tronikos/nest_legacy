"""Constants and helpers for Nest Legacy events."""

from collections.abc import Iterable

# This is the global event type that the coordinator fires on the HA event bus.
# Event entities will listen for this event.
NEST_LEGACY_EVENT = "nest_legacy_event"

# These are the event types that the EventEntity can fire, which are used in automations.
EVENT_TYPE_DOORBELL_CHIME = "doorbell_chime"
EVENT_TYPE_CAMERA_MOTION = "camera_motion"
EVENT_TYPE_CAMERA_PERSON = "camera_person"
EVENT_TYPE_CAMERA_SOUND = "camera_sound"
EVENT_TYPE_CAMERA_FACE = "camera_face"
EVENT_TYPE_CAMERA_ANIMAL = "camera_animal"
EVENT_TYPE_CAMERA_VEHICLE = "camera_vehicle"
EVENT_TYPE_CAMERA_PACKAGE_DELIVERED = "camera_package_delivered"
EVENT_TYPE_CAMERA_PACKAGE_RETRIEVED = "camera_package_retrieved"

# Priority order for selecting a single HA event type when a Nest event carries
# multiple types simultaneously (e.g. ["person", "face"]). More specific types
# rank higher so the richest event type wins. A package event usually also
# carries the person who delivered or retrieved it, so it ranks above them.
NEST_EVENT_TYPE_PRIORITY: tuple[str, ...] = (
    "doorbell",
    "package-delivered",
    "package-retrieved",
    "face",
    "unfamiliar-face",
    "person",
    "animal-dog",
    "animal-cat",
    "animal",
    "vehicle",
    "person-talking",
    "dog-barking",
    "sound",
    "motion",
)

_ACTIVITY_TYPE_RANK: dict[str, int] = {
    event_type: index
    for index, event_type in enumerate(NEST_EVENT_TYPE_PRIORITY)
    if event_type != "doorbell"
}
_UNRANKED_ACTIVITY = len(NEST_EVENT_TYPE_PRIORITY)


def activity_event_rank(event_types: Iterable[str]) -> int:
    """Return the highest-priority (lowest) rank among non-doorbell event types."""
    return min(
        (_ACTIVITY_TYPE_RANK.get(t, _UNRANKED_ACTIVITY) for t in event_types),
        default=_UNRANKED_ACTIVITY,
    )
