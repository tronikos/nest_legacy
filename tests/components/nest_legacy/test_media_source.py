"""Tests for the Nest Legacy media source."""

import asyncio
import dataclasses
from http import HTTPStatus
import os
from pathlib import Path
import shlex
from typing import Any
from unittest.mock import AsyncMock, MagicMock, patch

from aiohttp import ClientError
from custom_components.nest_legacy import media_source as media_source_module
from custom_components.nest_legacy.const import DOMAIN
from custom_components.nest_legacy.pynest.exceptions import (
    NotAuthenticatedException,
    PynestException,
)
import pytest

from homeassistant.components.media_source import (
    URI_SCHEME,
    Unresolvable,
    async_browse_media,
    async_resolve_media,
)
from homeassistant.const import Platform
from homeassistant.core import HomeAssistant
from homeassistant.setup import async_setup_component

from pytest_homeassistant.common import MockConfigEntry
from pytest_homeassistant.typing import ClientSessionGenerator

CAMERA_SERIAL = "18B430CCCCCC0002"


@pytest.fixture
def platforms() -> list[Platform]:
    """Media browsing looks up camera entities."""
    return [Platform.CAMERA]


@pytest.fixture(autouse=True)
async def setup_media_source(hass: HomeAssistant) -> None:
    """Set up the media source integration."""
    assert await async_setup_component(hass, "media_source", {})


async def test_browse_lists_cameras(
    hass: HomeAssistant, init_integration: MockConfigEntry
) -> None:
    """The root of the media source lists the account's cameras."""
    browse = await async_browse_media(hass, f"{URI_SCHEME}{DOMAIN}")

    assert browse.title == "Cameras"
    assert [child.title for child in browse.children] == [
        "Front Door Doorbell",
        "Front Door Driveway",
    ]
    assert browse.children[0].identifier.endswith(CAMERA_SERIAL)


async def test_browse_days_for_camera(
    hass: HomeAssistant, init_integration: MockConfigEntry
) -> None:
    """Drilling into a camera offers the days that can be browsed."""
    browse = await async_browse_media(
        hass,
        f"{URI_SCHEME}{DOMAIN}/{init_integration.entry_id}/{CAMERA_SERIAL}",
    )

    assert browse.children
    assert all(child.can_expand for child in browse.children)


async def test_resolve_media(
    hass: HomeAssistant, init_integration: MockConfigEntry
) -> None:
    """An event resolves to the clip proxy URL."""
    resolved = await async_resolve_media(
        hass,
        f"{URI_SCHEME}{DOMAIN}/{init_integration.entry_id}/{CAMERA_SERIAL}/event-1",
        None,
    )

    assert resolved.mime_type == "video/mp4"
    assert CAMERA_SERIAL in resolved.url
    assert resolved.url.endswith("/event-1/clip")


async def test_resolve_rejects_a_malformed_identifier(
    hass: HomeAssistant, init_integration: MockConfigEntry
) -> None:
    """A truncated identifier is rejected rather than producing a bad URL."""
    with pytest.raises(Unresolvable):
        await async_resolve_media(
            hass, f"{URI_SCHEME}{DOMAIN}/{init_integration.entry_id}", None
        )


async def test_browse_unknown_config_entry(
    hass: HomeAssistant, init_integration: MockConfigEntry
) -> None:
    """Browsing an entry that no longer exists is reported, not swallowed."""
    with pytest.raises(Unresolvable):
        await async_browse_media(hass, f"{URI_SCHEME}{DOMAIN}/does-not-exist/x")


DAY = "2026-01-02"


def _event(event_id: str, start_time: int, types: list[str]) -> dict[str, Any]:
    """Return one camera event as the client reports it."""
    return {
        "id": event_id,
        "start_time": start_time,
        "end_time": start_time + 10,
        "types": types,
    }


@pytest.fixture
def camera_events(mock_nest_client: AsyncMock) -> list[dict[str, Any]]:
    """Return a day's worth of camera events, and serve them to the client."""
    events = [
        _event(f"event-{index}", 1767312000 + index * 60, ["motion"])
        for index in range(25)
    ]
    events.append(_event("event-doorbell", 1767315600, ["doorbell"]))
    mock_nest_client.async_get_camera_events.return_value = events
    return events


async def test_browse_event_types_for_a_day(
    hass: HomeAssistant,
    init_integration: MockConfigEntry,
    camera_events: list[dict[str, Any]],
) -> None:
    """A day lists the event types it holds and how many of each."""
    browse = await async_browse_media(
        hass,
        f"{URI_SCHEME}{DOMAIN}/{init_integration.entry_id}/{CAMERA_SERIAL}/{DAY}",
    )

    assert [child.title for child in browse.children] == [
        "All Events (26)",
        "Doorbell Events (1)",
        "Motion Events (25)",
    ]


async def test_browse_a_day_without_events(
    hass: HomeAssistant,
    init_integration: MockConfigEntry,
    mock_nest_client: AsyncMock,
) -> None:
    """A quiet day lists nothing rather than an empty All Events folder."""
    mock_nest_client.async_get_camera_events.return_value = []

    browse = await async_browse_media(
        hass,
        f"{URI_SCHEME}{DOMAIN}/{init_integration.entry_id}/{CAMERA_SERIAL}/{DAY}",
    )

    assert browse.children == []


async def test_events_are_paginated(
    hass: HomeAssistant,
    init_integration: MockConfigEntry,
    camera_events: list[dict[str, Any]],
) -> None:
    """A busy day is split into pages, newest first."""
    browse = await async_browse_media(
        hass,
        f"{URI_SCHEME}{DOMAIN}/{init_integration.entry_id}/{CAMERA_SERIAL}/{DAY}/all",
    )

    playable = [child for child in browse.children if child.can_play]
    assert len(playable) == 20
    assert playable[0].title.startswith("Doorbell at ")
    assert playable[0].thumbnail is not None

    next_page = browse.children[-1]
    assert next_page.can_expand
    assert next_page.title.startswith("Next Page")

    second = await async_browse_media(
        hass, f"{URI_SCHEME}{DOMAIN}/{next_page.identifier}"
    )
    assert len([child for child in second.children if child.can_play]) == 6


async def test_filtering_by_event_type(
    hass: HomeAssistant,
    init_integration: MockConfigEntry,
    camera_events: list[dict[str, Any]],
    mock_nest_client: AsyncMock,
) -> None:
    """Browsing one event type asks the API for just that type."""
    await async_browse_media(
        hass,
        f"{URI_SCHEME}{DOMAIN}/{init_integration.entry_id}/{CAMERA_SERIAL}/{DAY}/doorbell",
    )

    assert mock_nest_client.async_get_camera_events.call_args.kwargs["types"] == [
        "doorbell"
    ]


async def test_browse_reports_an_api_failure(
    hass: HomeAssistant,
    init_integration: MockConfigEntry,
    mock_nest_client: AsyncMock,
) -> None:
    """An API failure while browsing is reported, not shown as an empty day."""
    mock_nest_client.async_get_camera_events.side_effect = PynestException("boom")

    with pytest.raises(Unresolvable):
        await async_browse_media(
            hass,
            f"{URI_SCHEME}{DOMAIN}/{init_integration.entry_id}/{CAMERA_SERIAL}/{DAY}",
        )


@pytest.fixture
async def media_views(hass: HomeAssistant, init_integration: MockConfigEntry) -> None:
    """Register the media views, which happens on first use of the source."""
    await async_browse_media(hass, f"{URI_SCHEME}{DOMAIN}")


def _media_stream(payload: bytes) -> MagicMock:
    """Return a context manager yielding a response carrying the payload."""
    response = MagicMock()
    response.read = AsyncMock(return_value=payload)

    async def _iter_chunked(_size: int) -> Any:
        yield payload

    response.content.iter_chunked = _iter_chunked
    stream = MagicMock()
    stream.__aenter__ = AsyncMock(return_value=response)
    stream.__aexit__ = AsyncMock(return_value=False)
    return stream


@pytest.mark.usefixtures("media_views")
async def test_clip_and_thumbnail_views(
    hass: HomeAssistant,
    hass_client: ClientSessionGenerator,
    init_integration: MockConfigEntry,
    mock_nest_client: AsyncMock,
) -> None:
    """The proxy views stream the clip and the thumbnail through."""
    mock_nest_client.async_get_camera_event_media_stream = MagicMock(
        return_value=_media_stream(b"payload")
    )
    client = await hass_client()

    base = (
        f"/api/nest_legacy/event_media/{init_integration.entry_id}/{CAMERA_SERIAL}"
        "/event-1"
    )
    clip = await client.get(f"{base}/clip")
    assert clip.status == HTTPStatus.OK
    assert await clip.read() == b"payload"

    thumbnail = await client.get(f"{base}/thumbnail")
    assert thumbnail.status == HTTPStatus.OK
    assert thumbnail.content_type == "image/jpeg"


@pytest.mark.usefixtures("media_views")
async def test_views_reject_an_unknown_camera(
    hass: HomeAssistant,
    hass_client: ClientSessionGenerator,
    init_integration: MockConfigEntry,
) -> None:
    """A serial number that is not a camera is not served."""
    client = await hass_client()

    response = await client.get(
        f"/api/nest_legacy/event_media/{init_integration.entry_id}/nope/event-1/clip"
    )

    assert response.status == HTTPStatus.NOT_FOUND


@pytest.mark.usefixtures("media_views")
async def test_clip_view_reports_an_api_failure(
    hass: HomeAssistant,
    hass_client: ClientSessionGenerator,
    init_integration: MockConfigEntry,
    mock_nest_client: AsyncMock,
) -> None:
    """A failure fetching the clip is a server error, not an empty response."""
    mock_nest_client.async_get_camera_event_media_stream = MagicMock(
        side_effect=PynestException("boom")
    )
    client = await hass_client()

    response = await client.get(
        f"/api/nest_legacy/event_media/{init_integration.entry_id}"
        f"/{CAMERA_SERIAL}/event-1/clip"
    )

    assert response.status == HTTPStatus.INTERNAL_SERVER_ERROR


@pytest.mark.usefixtures("media_views")
async def test_media_source_handles_client_errors_and_malformed_paths(
    hass: HomeAssistant,
    hass_client: ClientSessionGenerator,
    init_integration: MockConfigEntry,
    mock_nest_client: AsyncMock,
) -> None:
    """Network errors and invalid dates/pages raise clean errors instead of 500 tracebacks."""
    with pytest.raises(Unresolvable):
        await async_browse_media(
            hass,
            f"{URI_SCHEME}{DOMAIN}/{init_integration.entry_id}/{CAMERA_SERIAL}/not-a-date",
        )
    with pytest.raises(Unresolvable):
        await async_browse_media(
            hass,
            f"{URI_SCHEME}{DOMAIN}/{init_integration.entry_id}/{CAMERA_SERIAL}/{DAY}/all/not-an-int",
        )

    mock_nest_client.async_get_camera_events.side_effect = ClientError("network down")
    with pytest.raises(Unresolvable):
        await async_browse_media(
            hass,
            f"{URI_SCHEME}{DOMAIN}/{init_integration.entry_id}/{CAMERA_SERIAL}/{DAY}/all",
        )

    mock_nest_client.async_get_camera_event_media_stream = MagicMock(
        side_effect=TimeoutError
    )
    client = await hass_client()
    response = await client.get(
        f"/api/nest_legacy/event_media/{init_integration.entry_id}"
        f"/{CAMERA_SERIAL}/event-1/thumbnail"
    )
    assert response.status == HTTPStatus.INTERNAL_SERVER_ERROR


def _make_protobuf(entry: MockConfigEntry) -> None:
    """Turn the test camera into a Protobuf-only camera."""
    data = entry.runtime_data.data
    data[CAMERA_SERIAL] = dataclasses.replace(data[CAMERA_SERIAL], is_protobuf=True)


async def test_protobuf_camera_events_have_thumbnails(
    hass: HomeAssistant,
    init_integration: MockConfigEntry,
    camera_events: list[dict[str, Any]],
) -> None:
    """Protobuf camera events get a thumbnail URL, served from the preview."""
    _make_protobuf(init_integration)

    browse = await async_browse_media(
        hass,
        f"{URI_SCHEME}{DOMAIN}/{init_integration.entry_id}/{CAMERA_SERIAL}/{DAY}/all",
    )

    playable = [child for child in browse.children if child.can_play]
    assert playable
    assert all(child.thumbnail.endswith("/thumbnail") for child in playable)


def _thumbnail_url(entry: MockConfigEntry) -> str:
    """Return the thumbnail URL of event-1."""
    return (
        f"/api/nest_legacy/event_media/{entry.entry_id}/{CAMERA_SERIAL}"
        "/event-1/thumbnail"
    )


@pytest.mark.usefixtures("media_views")
async def test_protobuf_thumbnail_is_the_first_frame(
    hass: HomeAssistant,
    hass_client: ClientSessionGenerator,
    init_integration: MockConfigEntry,
    mock_nest_client: AsyncMock,
) -> None:
    """The thumbnail is decoded from the preview once, then kept."""
    _make_protobuf(init_integration)
    mock_nest_client.async_get_camera_event_preview = AsyncMock(return_value=b"segment")
    client = await hass_client()
    paths: list[str] = []

    async def _get_image(
        _hass: HomeAssistant, input_source: str, **kwargs: Any
    ) -> bytes:
        option, path = shlex.split(input_source)
        assert option == "-i"
        paths.append(path)
        assert await hass.async_add_executor_job(Path(path).read_bytes) == b"segment"
        assert kwargs == {"extra_cmd": "-vf scale=320:-2"}
        return b"jpeg"

    with patch(
        "custom_components.nest_legacy.media_source.async_get_image",
        side_effect=_get_image,
    ) as get_image:
        first = await client.get(_thumbnail_url(init_integration))
        second = await client.get(_thumbnail_url(init_integration))

    for response in (first, second):
        assert response.status == HTTPStatus.OK
        assert response.content_type == "image/jpeg"
        assert await response.read() == b"jpeg"
    mock_nest_client.async_get_camera_event_preview.assert_awaited_once_with(
        init_integration.runtime_data.data[CAMERA_SERIAL], "event-1", 320
    )
    get_image.assert_called_once()
    assert paths[0].endswith(".mp4")
    assert not os.path.exists(paths[0])


@pytest.mark.usefixtures("media_views")
@pytest.mark.parametrize(
    "preview",
    [AsyncMock(return_value=None), AsyncMock(side_effect=ClientError("boom"))],
)
async def test_protobuf_thumbnail_not_found(
    hass: HomeAssistant,
    hass_client: ClientSessionGenerator,
    init_integration: MockConfigEntry,
    mock_nest_client: AsyncMock,
    preview: AsyncMock,
) -> None:
    """An event without a usable recording has no thumbnail, and no error."""
    _make_protobuf(init_integration)
    mock_nest_client.async_get_camera_event_preview = preview
    client = await hass_client()

    with patch(
        "custom_components.nest_legacy.media_source.async_get_image"
    ) as get_image:
        response = await client.get(_thumbnail_url(init_integration))

    assert response.status == HTTPStatus.NOT_FOUND
    get_image.assert_not_called()


@pytest.mark.usefixtures("media_views")
async def test_protobuf_thumbnail_reauthenticates_once(
    hass: HomeAssistant,
    hass_client: ClientSessionGenerator,
    init_integration: MockConfigEntry,
    mock_nest_client: AsyncMock,
) -> None:
    """A token rejected for the preview is renewed and the preview retried."""
    _make_protobuf(init_integration)
    mock_nest_client.async_get_camera_event_preview = AsyncMock(
        side_effect=[NotAuthenticatedException("401"), b"segment"]
    )
    mock_nest_client.google_access_token = "stale-token"
    client = await hass_client()
    coordinator = init_integration.runtime_data

    with (
        patch.object(
            coordinator, "async_reauthenticate", AsyncMock()
        ) as reauthenticate,
        patch(
            "custom_components.nest_legacy.media_source.async_get_image",
            AsyncMock(return_value=b"jpeg"),
        ),
    ):
        response = await client.get(_thumbnail_url(init_integration))

    assert response.status == HTTPStatus.OK
    reauthenticate.assert_awaited_once_with(force=True, rejected_token="stale-token")


def _rejected_stream() -> MagicMock:
    """Return a context manager that fails as a rejected access token does."""
    stream = MagicMock()
    stream.__aenter__ = AsyncMock(side_effect=NotAuthenticatedException("401"))
    stream.__aexit__ = AsyncMock(return_value=False)
    return stream


@pytest.mark.usefixtures("media_views")
async def test_clip_view_reauthenticates_once_on_a_rejected_token(
    hass: HomeAssistant,
    hass_client: ClientSessionGenerator,
    init_integration: MockConfigEntry,
    mock_nest_client: AsyncMock,
) -> None:
    """A token rejected before it expires is renewed and the clip retried."""
    mock_nest_client.async_get_camera_event_media_stream = MagicMock(
        side_effect=[_rejected_stream(), _media_stream(b"payload")]
    )
    client = await hass_client()
    coordinator = init_integration.runtime_data

    with patch.object(
        coordinator, "async_reauthenticate", AsyncMock()
    ) as reauthenticate:
        response = await client.get(
            f"/api/nest_legacy/event_media/{init_integration.entry_id}"
            f"/{CAMERA_SERIAL}/event-1/clip"
        )

    assert response.status == HTTPStatus.OK
    assert await response.read() == b"payload"
    reauthenticate.assert_awaited_once_with(force=True)


@pytest.mark.usefixtures("media_views")
async def test_clip_view_gives_up_after_one_reauthentication(
    hass: HomeAssistant,
    hass_client: ClientSessionGenerator,
    init_integration: MockConfigEntry,
    mock_nest_client: AsyncMock,
) -> None:
    """A token that is still rejected after renewing it is a server error."""
    mock_nest_client.async_get_camera_event_media_stream = MagicMock(
        side_effect=[_rejected_stream(), _rejected_stream()]
    )
    client = await hass_client()
    coordinator = init_integration.runtime_data

    with patch.object(
        coordinator, "async_reauthenticate", AsyncMock()
    ) as reauthenticate:
        response = await client.get(
            f"/api/nest_legacy/event_media/{init_integration.entry_id}"
            f"/{CAMERA_SERIAL}/event-1/clip"
        )

    assert response.status == HTTPStatus.INTERNAL_SERVER_ERROR
    reauthenticate.assert_awaited_once_with(force=True)


@pytest.mark.usefixtures("media_views")
@pytest.mark.parametrize("image", [b"", None])
async def test_protobuf_thumbnail_without_a_frame(
    hass: HomeAssistant,
    hass_client: ClientSessionGenerator,
    init_integration: MockConfigEntry,
    mock_nest_client: AsyncMock,
    image: bytes | None,
) -> None:
    """No frame from ffmpeg gives not found, and is tried again next time."""
    _make_protobuf(init_integration)
    mock_nest_client.async_get_camera_event_preview = AsyncMock(return_value=b"segment")
    client = await hass_client()

    with patch(
        "custom_components.nest_legacy.media_source.async_get_image",
        AsyncMock(return_value=image),
    ) as get_image:
        first = await client.get(_thumbnail_url(init_integration))
        second = await client.get(_thumbnail_url(init_integration))

    assert first.status == second.status == HTTPStatus.NOT_FOUND
    assert get_image.await_count == 2


@pytest.mark.usefixtures("media_views")
async def test_protobuf_thumbnail_temporary_file_fails(
    hass: HomeAssistant,
    hass_client: ClientSessionGenerator,
    init_integration: MockConfigEntry,
    mock_nest_client: AsyncMock,
) -> None:
    """A temporary file that cannot be written gives not found, not an error."""
    _make_protobuf(init_integration)
    mock_nest_client.async_get_camera_event_preview = AsyncMock(return_value=b"segment")
    client = await hass_client()

    with (
        patch(
            "custom_components.nest_legacy.media_source.tempfile.mkstemp",
            side_effect=OSError("disk full"),
        ),
        patch(
            "custom_components.nest_legacy.media_source.async_get_image"
        ) as get_image,
    ):
        response = await client.get(_thumbnail_url(init_integration))

    assert response.status == HTTPStatus.NOT_FOUND
    get_image.assert_not_called()


def test_temporary_file_removed_when_writing_fails(tmp_path: Path) -> None:
    """A temporary file that was created but not written is not left behind."""
    path = tmp_path / "preview.mp4"
    fd = os.open(path, os.O_CREAT | os.O_RDWR)
    failing_file = MagicMock()
    failing_file.__enter__.return_value.write.side_effect = OSError("disk full")
    failing_file.__exit__.side_effect = lambda *_args: os.close(fd)

    with (
        patch(
            "custom_components.nest_legacy.media_source.tempfile.mkstemp",
            return_value=(fd, str(path)),
        ),
        patch(
            "custom_components.nest_legacy.media_source.os.fdopen",
            return_value=failing_file,
        ),
        pytest.raises(OSError, match="disk full"),
    ):
        media_source_module._write_temp_mp4(b"segment")

    assert not path.exists()


def test_removing_a_file_in_use_is_not_an_error(tmp_path: Path) -> None:
    """A file ffmpeg still holds, or that is gone already, is left alone."""
    media_source_module._remove_file(str(tmp_path / "gone.mp4"))
    with patch(
        "custom_components.nest_legacy.media_source.os.unlink",
        side_effect=PermissionError("in use"),
    ):
        media_source_module._remove_file(str(tmp_path / "in-use.mp4"))


@pytest.mark.parametrize(("current", "renews"), [("stale-token", True), ("new", False)])
async def test_rejected_token_is_renewed_once(
    hass: HomeAssistant,
    init_integration: MockConfigEntry,
    mock_nest_client: AsyncMock,
    current: str,
    renews: bool,
) -> None:
    """A token another request renewed meanwhile is not renewed again."""
    mock_nest_client.google_access_token = current
    mock_nest_client.async_authenticate_with_google_credentials.reset_mock()

    await init_integration.runtime_data.async_reauthenticate(
        force=True, rejected_token="stale-token"
    )

    assert (
        mock_nest_client.async_authenticate_with_google_credentials.await_count
        == int(renews)
    )


@pytest.mark.usefixtures("media_views")
async def test_clip_view_supports_byte_ranges_head_and_caching(
    hass: HomeAssistant,
    hass_client: ClientSessionGenerator,
    init_integration: MockConfigEntry,
    mock_nest_client: AsyncMock,
) -> None:
    """Safari/iOS byte-range probes and seeks receive 206 and reuse one download."""
    payload = b"0123456789"
    mock_nest_client.async_get_camera_event_media_stream = MagicMock(
        side_effect=lambda *_args, **_kwargs: _media_stream(payload)
    )
    client = await hass_client()
    url = (
        f"/api/nest_legacy/event_media/{init_integration.entry_id}/{CAMERA_SERIAL}"
        "/event-range/clip"
    )

    # Initial 2-byte probe (Safari's first request).
    probe = await client.get(url, headers={"Range": "bytes=0-1"})
    assert probe.status == HTTPStatus.PARTIAL_CONTENT
    assert probe.headers["Accept-Ranges"] == "bytes"
    assert probe.headers["Content-Range"] == "bytes 0-1/10"
    assert probe.headers["Content-Length"] == "2"
    assert probe.content_type == "video/mp4"
    assert await probe.read() == b"01"

    # Middle range.
    middle = await client.get(url, headers={"Range": "bytes=2-5"})
    assert middle.status == HTTPStatus.PARTIAL_CONTENT
    assert middle.headers["Content-Range"] == "bytes 2-5/10"
    assert await middle.read() == b"2345"

    # Open-ended range.
    tail = await client.get(url, headers={"Range": "bytes=7-"})
    assert tail.status == HTTPStatus.PARTIAL_CONTENT
    assert tail.headers["Content-Range"] == "bytes 7-9/10"
    assert await tail.read() == b"789"

    # Suffix range.
    suffix = await client.get(url, headers={"Range": "bytes=-3"})
    assert suffix.status == HTTPStatus.PARTIAL_CONTENT
    assert suffix.headers["Content-Range"] == "bytes 7-9/10"
    assert await suffix.read() == b"789"

    # End beyond length is clamped to last byte.
    clamped = await client.get(url, headers={"Range": "bytes=8-999"})
    assert clamped.status == HTTPStatus.PARTIAL_CONTENT
    assert clamped.headers["Content-Range"] == "bytes 8-9/10"
    assert await clamped.read() == b"89"

    # Full GET without Range still advertises Accept-Ranges and Content-Length.
    full = await client.get(url)
    assert full.status == HTTPStatus.OK
    assert full.headers["Accept-Ranges"] == "bytes"
    assert full.headers["Content-Length"] == "10"
    assert await full.read() == payload

    # HEAD advertises Accept-Ranges and Content-Length without body.
    head = await client.head(url)
    assert head.status == HTTPStatus.OK
    assert head.headers["Accept-Ranges"] == "bytes"
    assert head.headers["Content-Length"] == "10"
    assert await head.read() == b""

    # All 7 requests were satisfied from a single upstream fetch.
    assert mock_nest_client.async_get_camera_event_media_stream.call_count == 1


@pytest.mark.usefixtures("media_views")
@pytest.mark.parametrize(
    ("range_header", "expected_status"),
    [
        ("bytes=10-15", HTTPStatus.REQUESTED_RANGE_NOT_SATISFIABLE),
        ("bytes=5-2", HTTPStatus.REQUESTED_RANGE_NOT_SATISFIABLE),
        ("bytes=-0", HTTPStatus.REQUESTED_RANGE_NOT_SATISFIABLE),
        ("items=0-1", HTTPStatus.OK),
        ("bytes=0-1, 4-5", HTTPStatus.OK),
        ("bytes=abc-def", HTTPStatus.OK),
    ],
)
async def test_clip_view_range_edge_cases(
    hass: HomeAssistant,
    hass_client: ClientSessionGenerator,
    init_integration: MockConfigEntry,
    mock_nest_client: AsyncMock,
    range_header: str,
    expected_status: HTTPStatus,
) -> None:
    """Unsatisfiable ranges return 416; non-bytes/malformed/multi ranges fall back to 200."""
    payload = b"0123456789"
    mock_nest_client.async_get_camera_event_media_stream = MagicMock(
        side_effect=lambda *_args, **_kwargs: _media_stream(payload)
    )
    client = await hass_client()
    url = (
        f"/api/nest_legacy/event_media/{init_integration.entry_id}/{CAMERA_SERIAL}"
        "/event-edge/clip"
    )

    resp = await client.get(url, headers={"Range": range_header})
    assert resp.status == expected_status
    if expected_status == HTTPStatus.REQUESTED_RANGE_NOT_SATISFIABLE:
        assert resp.headers["Content-Range"] == "bytes */10"
    else:
        assert resp.headers["Accept-Ranges"] == "bytes"
        assert await resp.read() == payload


@pytest.mark.usefixtures("media_views")
async def test_clip_view_deduplicates_concurrent_fetches(
    hass: HomeAssistant,
    hass_client: ClientSessionGenerator,
    init_integration: MockConfigEntry,
    mock_nest_client: AsyncMock,
) -> None:
    """Concurrent range requests for the same clip share a single upstream fetch."""
    started = asyncio.Event()
    release = asyncio.Event()
    payload = b"abcdefghij"

    def _delayed_stream(*_args: Any, **_kwargs: Any) -> MagicMock:
        response = MagicMock()

        async def _iter_chunked(_size: int) -> Any:
            started.set()
            await release.wait()
            yield payload

        response.content.iter_chunked = _iter_chunked
        stream = MagicMock()
        stream.__aenter__ = AsyncMock(return_value=response)
        stream.__aexit__ = AsyncMock(return_value=False)
        return stream

    mock_nest_client.async_get_camera_event_media_stream = MagicMock(
        side_effect=_delayed_stream
    )
    client = await hass_client()
    url = (
        f"/api/nest_legacy/event_media/{init_integration.entry_id}/{CAMERA_SERIAL}"
        "/event-concurrent/clip"
    )

    task1 = asyncio.create_task(client.get(url, headers={"Range": "bytes=0-3"}))
    await started.wait()
    task2 = asyncio.create_task(client.get(url, headers={"Range": "bytes=4-7"}))
    await asyncio.sleep(0)
    release.set()

    resp1, resp2 = await asyncio.gather(task1, task2)
    assert resp1.status == HTTPStatus.PARTIAL_CONTENT
    assert await resp1.read() == b"abcd"
    assert resp2.status == HTTPStatus.PARTIAL_CONTENT
    assert await resp2.read() == b"efgh"
    assert mock_nest_client.async_get_camera_event_media_stream.call_count == 1


@pytest.mark.usefixtures("media_views")
async def test_clip_view_cache_eviction_and_oversized_clip(
    hass: HomeAssistant,
    hass_client: ClientSessionGenerator,
    init_integration: MockConfigEntry,
    mock_nest_client: AsyncMock,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Clips larger than the cache byte limit are still served, and old clips evict."""
    monkeypatch.setattr(media_source_module, "_CLIP_CACHE_MAX_ENTRIES", 1)
    monkeypatch.setattr(media_source_module, "_CLIP_CACHE_MAX_BYTES", 8)
    mock_nest_client.async_get_camera_event_media_stream = MagicMock(
        side_effect=[
            _media_stream(b"123456"),  # cached (6 <= 8)
            _media_stream(b"abcdef"),  # evicts first
            _media_stream(b"123456"),  # must re-fetch first
            _media_stream(b"0123456789"),  # > 8 bytes: served but not cached
            _media_stream(b"0123456789"),  # re-fetched
        ]
    )
    client = await hass_client()
    base = f"/api/nest_legacy/event_media/{init_integration.entry_id}/{CAMERA_SERIAL}"

    assert await (await client.get(f"{base}/c1/clip")).read() == b"123456"
    assert await (await client.get(f"{base}/c2/clip")).read() == b"abcdef"
    assert await (await client.get(f"{base}/c1/clip")).read() == b"123456"
    assert await (await client.get(f"{base}/big/clip")).read() == b"0123456789"
    assert await (await client.get(f"{base}/big/clip")).read() == b"0123456789"
    assert mock_nest_client.async_get_camera_event_media_stream.call_count == 5


@pytest.mark.usefixtures("media_views")
async def test_clip_view_cache_ttl_eviction_and_empty_clip_range(
    hass: HomeAssistant,
    hass_client: ClientSessionGenerator,
    init_integration: MockConfigEntry,
    mock_nest_client: AsyncMock,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Expired cached clips are re-fetched, and a Range on an empty clip gives 416."""
    now = [1000.0]
    monkeypatch.setattr(media_source_module.time, "monotonic", lambda: now[0])
    monkeypatch.setattr(media_source_module, "_CLIP_CACHE_TTL_SECONDS", 10.0)
    mock_nest_client.async_get_camera_event_media_stream = MagicMock(
        side_effect=[
            _media_stream(b"first"),
            _media_stream(b"second"),
            _media_stream(b""),
        ]
    )
    client = await hass_client()
    base = f"/api/nest_legacy/event_media/{init_integration.entry_id}/{CAMERA_SERIAL}"

    assert await (await client.get(f"{base}/ttl/clip")).read() == b"first"
    now[0] += 5.0
    assert await (await client.get(f"{base}/ttl/clip")).read() == b"first"
    now[0] += 11.0
    assert await (await client.get(f"{base}/ttl/clip")).read() == b"second"

    empty_resp = await client.get(f"{base}/empty/clip", headers={"Range": "bytes=0-1"})
    assert empty_resp.status == HTTPStatus.REQUESTED_RANGE_NOT_SATISFIABLE
    assert empty_resp.headers["Content-Range"] == "bytes */0"


async def test_browse_events_includes_face_name_in_title(
    hass: HomeAssistant,
    init_integration: MockConfigEntry,
    mock_nest_client: AsyncMock,
) -> None:
    """Face events show the recognized name in the Media Browser title."""
    mock_nest_client.async_get_camera_events.return_value = [
        {
            "id": "ev-named",
            "start_time": 1767315600,
            "end_time": 1767315610,
            "types": ["face"],
            "face_name": "Jason ",
        },
        {
            "id": "ev-unfamiliar",
            "start_time": 1767315500,
            "end_time": 1767315510,
            "types": ["unfamiliar-face"],
        },
    ]

    browse = await async_browse_media(
        hass,
        f"{URI_SCHEME}{DOMAIN}/{init_integration.entry_id}/{CAMERA_SERIAL}/{DAY}/all",
    )

    assert len(browse.children) == 2
    assert browse.children[0].title.startswith("Face (Jason) at ")
    assert browse.children[1].title.startswith("Unfamiliar-face at ")
