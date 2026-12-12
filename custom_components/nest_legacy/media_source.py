"""Media source for Nest Legacy camera events."""

import asyncio
from collections import OrderedDict, defaultdict
import contextlib
import datetime as dt
import logging
import os
import shlex
import tempfile
import time
from typing import cast, override
import weakref

from aiohttp import ClientError, web

from homeassistant.components.ffmpeg import async_get_image
from homeassistant.components.http import HomeAssistantView
from homeassistant.components.media_player import BrowseError, MediaClass
from homeassistant.components.media_source import (
    BrowseMediaSource,
    MediaSource,
    MediaSourceItem,
    PlayMedia,
    Unresolvable,
)
from homeassistant.core import HomeAssistant
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers import entity_registry as er
from homeassistant.util import dt as dt_util

from .const import DOMAIN
from .coordinator import NestConfigEntry, NestCoordinator
from .pynest.exceptions import NotAuthenticatedException, PynestException
from .pynest.models import NestCamera

_LOGGER = logging.getLogger(__name__)

# URL format for playable clips
_MEDIA_CLIP_URL_FORMAT = (
    "/api/nest_legacy/event_media/{config_entry_id}/{serial_number}/{event_id}/clip"
)
_CLIP_VIEW_NAME = "api:nest_legacy:event_media:clip"

# URL format for thumbnails
_MEDIA_THUMBNAIL_URL_FORMAT = "/api/nest_legacy/event_media/{config_entry_id}/{serial_number}/{event_id}/thumbnail"
_THUMBNAIL_VIEW_NAME = "api:nest_legacy:event_media:thumbnail"

# Clips are cached briefly in memory because Safari and the iOS app open a
# video with several byte-range requests; without a small cache each request
# would download the whole recording from Google again.
_CLIP_CACHE_MAX_ENTRIES = 3
_CLIP_CACHE_MAX_BYTES = 50 * 1024 * 1024
_CLIP_CACHE_TTL_SECONDS = 60.0
_CLIP_STREAM_CHUNK_SIZE = 65536
# Mirror the client's clip size cap for REST clips read into memory.
_MAX_CLIP_BYTES = 200 * 1024 * 1024

# Thumbnails of Protobuf camera events are taken from the first frame of the
# recording with ffmpeg, so they are kept once made, and only a few are made at
# a time: a page of the media browser asks for all of its thumbnails at once.
_PREVIEW_CACHE_SIZE = 500
_PREVIEW_CONCURRENCY = 2
_PREVIEW_WIDTH = 320

# Number of days back to display in the media browser
_DAYS_LOOKBACK = 10
# Number of events to show per page
_EVENTS_PER_PAGE = 20


async def async_get_media_source(hass: HomeAssistant) -> MediaSource:
    """Set up Nest media source."""
    hass.http.register_view(NestEventClipView(hass))
    hass.http.register_view(NestEventThumbnailView(hass))
    return NestMediaSource(hass)


class NestEventMediaView(HomeAssistantView):
    """Base class for Nest media views."""

    requires_auth = True

    def __init__(self, hass: HomeAssistant) -> None:
        """Initialize the media view."""
        self.hass = hass

    async def _handle_request(
        self,
        request: web.Request,
        config_entry_id: str,
        serial_number: str,
    ) -> tuple[NestConfigEntry, NestCamera]:
        """Handle the media request."""
        entry = self.hass.config_entries.async_get_entry(config_entry_id)
        if not entry:
            raise web.HTTPNotFound

        coordinator = cast(NestConfigEntry, entry).runtime_data
        device = coordinator.data.get(serial_number)
        if not isinstance(device, NestCamera):
            raise web.HTTPNotFound

        return cast(NestConfigEntry, entry), device


def _parse_byte_range(range_header: str | None, total: int) -> tuple[int, int] | None:
    """Parse a single HTTP byte Range header into an inclusive (start, end) pair.

    Returns None when no Range header is present or when the header should be
    ignored (non-bytes unit, multi-range, or malformed syntax) so the caller
    responds with the full 200 representation. Raises 416 Range Not Satisfiable
    for a syntactically valid bytes range that cannot be satisfied.
    """
    if not range_header:
        return None
    unit, sep, spec = range_header.strip().partition("=")
    if not sep or unit.strip().lower() != "bytes":
        return None
    spec = spec.strip()
    if "," in spec:
        return None
    start_str, dash, end_str = spec.partition("-")
    if not dash or (not start_str and not end_str):
        return None
    if (start_str and not (start_str.isascii() and start_str.isdigit())) or (
        end_str and not (end_str.isascii() and end_str.isdigit())
    ):
        return None

    if total == 0:
        raise web.HTTPRequestRangeNotSatisfiable(headers={"Content-Range": "bytes */0"})

    if not start_str:
        suffix = int(end_str)
        if suffix == 0:
            raise web.HTTPRequestRangeNotSatisfiable(
                headers={"Content-Range": f"bytes */{total}"}
            )
        return max(0, total - suffix), total - 1

    start = int(start_str)
    end = int(end_str) if end_str else total - 1
    if start >= total or start > end:
        raise web.HTTPRequestRangeNotSatisfiable(
            headers={"Content-Range": f"bytes */{total}"}
        )
    return start, min(end, total - 1)


class NestEventClipView(NestEventMediaView):
    """Provide a view to serve Nest event clips with HTTP byte-range support."""

    url = _MEDIA_CLIP_URL_FORMAT
    name = _CLIP_VIEW_NAME

    def __init__(self, hass: HomeAssistant) -> None:
        """Initialize the clip view."""
        super().__init__(hass)
        self._clips: OrderedDict[tuple[str, str, str], tuple[float, bytes]] = (
            OrderedDict()
        )
        self._clip_cache_bytes = 0
        self._clip_locks: weakref.WeakValueDictionary[
            tuple[str, str, str], asyncio.Lock
        ] = weakref.WeakValueDictionary()

    async def head(
        self,
        request: web.Request,
        config_entry_id: str,
        serial_number: str,
        event_id: str,
    ) -> web.StreamResponse:
        """Serve headers for a Nest event clip."""
        return await self._async_handle_clip_request(
            request, config_entry_id, serial_number, event_id, head_only=True
        )

    async def get(
        self,
        request: web.Request,
        config_entry_id: str,
        serial_number: str,
        event_id: str,
    ) -> web.StreamResponse:
        """Serve a Nest event clip."""
        return await self._async_handle_clip_request(
            request, config_entry_id, serial_number, event_id, head_only=False
        )

    async def _async_handle_clip_request(
        self,
        request: web.Request,
        config_entry_id: str,
        serial_number: str,
        event_id: str,
        *,
        head_only: bool,
    ) -> web.StreamResponse:
        """Handle a GET or HEAD request for a Nest event clip."""
        entry, device = await self._handle_request(
            request, config_entry_id, serial_number
        )
        coordinator = entry.runtime_data
        try:
            clip = await self._async_get_clip(
                config_entry_id, coordinator, device, event_id
            )
        except (ClientError, TimeoutError, PynestException, HomeAssistantError) as err:
            _LOGGER.error("Error fetching event media clip: %r", err)
            raise web.HTTPInternalServerError from err

        if clip is None:
            raise web.HTTPNotFound

        return await self._async_serve_clip(request, clip, head_only=head_only)

    def _evict_expired_clips(self, now: float) -> None:
        """Drop cached clips older than the TTL."""
        expired = [
            key
            for key, (cached_at, _) in self._clips.items()
            if now - cached_at > _CLIP_CACHE_TTL_SECONDS
        ]
        for key in expired:
            _, evicted = self._clips.pop(key)
            self._clip_cache_bytes -= len(evicted)

    def _get_cached_clip(self, key: tuple[str, str, str]) -> bytes | None:
        """Return a cached clip if present and fresh."""
        now = time.monotonic()
        self._evict_expired_clips(now)
        entry = self._clips.get(key)
        if entry is None:
            return None
        self._clips.move_to_end(key)
        return entry[1]

    def _cache_clip(self, key: tuple[str, str, str], data: bytes) -> None:
        """Store a clip in the bounded LRU cache."""
        now = time.monotonic()
        self._evict_expired_clips(now)
        if len(data) > _CLIP_CACHE_MAX_BYTES:
            return
        if (existing := self._clips.pop(key, None)) is not None:
            self._clip_cache_bytes -= len(existing[1])
        self._clips[key] = (now, data)
        self._clip_cache_bytes += len(data)
        while (
            len(self._clips) > _CLIP_CACHE_MAX_ENTRIES
            or self._clip_cache_bytes > _CLIP_CACHE_MAX_BYTES
        ):
            _, (_, evicted) = self._clips.popitem(last=False)
            self._clip_cache_bytes -= len(evicted)

    async def _async_get_clip(
        self,
        config_entry_id: str,
        coordinator: NestCoordinator,
        device: NestCamera,
        event_id: str,
    ) -> bytes | None:
        """Return the clip bytes, reusing the cache and deduplicating fetches."""
        key = (config_entry_id, device.object_key, event_id)
        if (cached := self._get_cached_clip(key)) is not None:
            return cached

        lock = self._clip_locks.get(key)
        if lock is None:
            lock = asyncio.Lock()
            self._clip_locks[key] = lock

        async with lock:
            if (cached := self._get_cached_clip(key)) is not None:
                return cached

            if coordinator.client.is_expired():
                await coordinator.async_reauthenticate()
            try:
                clip = await self._async_fetch_clip(coordinator, device, event_id)
            except NotAuthenticatedException:
                # The token can be rejected before the session expires; the
                # clip is only served once fully fetched, so retry once.
                await coordinator.async_reauthenticate(force=True)
                clip = await self._async_fetch_clip(coordinator, device, event_id)

            if clip is not None:
                self._cache_clip(key, clip)
            return clip

    async def _async_fetch_clip(
        self,
        coordinator: NestCoordinator,
        device: NestCamera,
        event_id: str,
    ) -> bytes | None:
        """Download one event clip into memory, enforcing the clip size cap."""
        async with coordinator.client.async_get_camera_event_media_stream(
            device, event_id, format="mp4"
        ) as response:
            if not response:
                return None
            buf = bytearray()
            async for chunk in response.content.iter_chunked(_CLIP_STREAM_CHUNK_SIZE):
                buf.extend(chunk)
                if len(buf) > _MAX_CLIP_BYTES:
                    _LOGGER.warning(
                        "Event clip %s for %s exceeds %d bytes, skipping",
                        event_id,
                        device.object_key,
                        _MAX_CLIP_BYTES,
                    )
                    return None
            return bytes(buf)

    async def _async_serve_clip(
        self,
        request: web.Request,
        data: bytes,
        *,
        head_only: bool,
    ) -> web.StreamResponse:
        """Write a full or byte-range response for a clip."""
        total = len(data)
        byte_range = (
            None
            if head_only
            else _parse_byte_range(request.headers.get("Range"), total)
        )
        headers = {"Accept-Ranges": "bytes"}
        if byte_range is None:
            status = 200
            start = 0
            length = total
        else:
            start, end = byte_range
            status = 206
            length = end - start + 1
            headers["Content-Range"] = f"bytes {start}-{end}/{total}"

        stream = web.StreamResponse(status=status, headers=headers)
        stream.content_type = "video/mp4"
        stream.content_length = length
        await stream.prepare(request)

        if not head_only and length > 0:
            view = memoryview(data)[start : start + length]
            for offset in range(0, length, _CLIP_STREAM_CHUNK_SIZE):
                await stream.write(
                    bytes(view[offset : offset + _CLIP_STREAM_CHUNK_SIZE])
                )

        return stream


class NestEventThumbnailView(NestEventMediaView):
    """Provide a view to serve Nest event thumbnails."""

    url = _MEDIA_THUMBNAIL_URL_FORMAT
    name = _THUMBNAIL_VIEW_NAME

    def __init__(self, hass: HomeAssistant) -> None:
        """Initialize the thumbnail view."""
        super().__init__(hass)
        self._previews: OrderedDict[tuple[str, str], bytes] = OrderedDict()
        self._preview_slots = asyncio.Semaphore(_PREVIEW_CONCURRENCY)

    async def get(
        self,
        request: web.Request,
        config_entry_id: str,
        serial_number: str,
        event_id: str,
    ) -> web.Response:
        """Serve a Nest event thumbnail."""
        entry, device = await self._handle_request(
            request, config_entry_id, serial_number
        )
        coordinator = entry.runtime_data
        if device.is_protobuf:
            image = await self._async_protobuf_thumbnail(coordinator, device, event_id)
            if not image:
                raise web.HTTPNotFound
            return web.Response(body=image, content_type="image/jpeg")
        try:
            if coordinator.client.is_expired():
                await coordinator.async_reauthenticate()
            async with coordinator.client.async_get_camera_event_media_stream(
                device, event_id, height=92, format="jpeg"
            ) as response:
                if not response:
                    raise web.HTTPNotFound

                image_bytes = await response.read()
                return web.Response(body=image_bytes, content_type="image/jpeg")
        except (ClientError, TimeoutError, PynestException, HomeAssistantError) as err:
            _LOGGER.error("Error fetching event media thumbnail: %r", err)
            raise web.HTTPInternalServerError from err

    async def _async_protobuf_thumbnail(
        self, coordinator: NestCoordinator, device: NestCamera, event_id: str
    ) -> bytes | None:
        """Return a thumbnail from the first frame of an event's recording."""
        key = (device.object_key, event_id)
        if (image := self._previews.get(key)) is not None:
            self._previews.move_to_end(key)
            return image
        async with self._preview_slots:
            if (image := self._previews.get(key)) is not None:
                self._previews.move_to_end(key)
                return image
            try:
                if coordinator.client.is_expired():
                    await coordinator.async_reauthenticate()
                token = coordinator.client.google_access_token
                try:
                    segment = await coordinator.client.async_get_camera_event_preview(
                        device, event_id, _PREVIEW_WIDTH
                    )
                except NotAuthenticatedException:
                    # The thumbnails of a page are refused together; the
                    # token is renewed for the first only.
                    await coordinator.async_reauthenticate(
                        force=True, rejected_token=token
                    )
                    segment = await coordinator.client.async_get_camera_event_preview(
                        device, event_id, _PREVIEW_WIDTH
                    )
                image = await self._async_first_frame(segment) if segment else None
            except (ClientError, OSError, PynestException, HomeAssistantError) as err:
                # A missing thumbnail is not worth an error per event. OSError
                # includes TimeoutError and the temporary file failing.
                _LOGGER.debug("Error making event thumbnail: %r", err)
                return None
            if not image:
                # ffmpeg gives b"" when it cannot decode a frame.
                return None
            self._previews[key] = image
            while len(self._previews) > _PREVIEW_CACHE_SIZE:
                self._previews.popitem(last=False)
        return image

    async def _async_first_frame(self, segment: bytes) -> bytes | None:
        """Decode the first video frame of an MP4 segment to a JPEG."""
        path = await self.hass.async_add_executor_job(_write_temp_mp4, segment)
        try:
            # ha-ffmpeg splits the input with shlex, so the path is quoted in
            # case the temporary directory has spaces in it.
            return await async_get_image(
                self.hass,
                f"-i {shlex.quote(path)}",
                extra_cmd=f"-vf scale={_PREVIEW_WIDTH}:-2",
            )
        finally:
            await self.hass.async_add_executor_job(_remove_file, path)


def _write_temp_mp4(data: bytes) -> str:
    """Write data to a temporary MP4 file for ffmpeg and return its path."""
    fd, path = tempfile.mkstemp(suffix=".mp4")
    try:
        with os.fdopen(fd, "wb") as file:
            file.write(data)
    except BaseException:
        _remove_file(path)
        raise
    return path


def _remove_file(path: str) -> None:
    """Remove a temporary file, if it can be.

    ffmpeg can still hold the file when a thumbnail request was cancelled,
    since the ffmpeg integration shields the decode from cancellation.
    """
    with contextlib.suppress(OSError):
        os.unlink(path)


class NestMediaSource(MediaSource):
    """Provide Nest camera event snapshots as a media source."""

    name: str = "Nest Legacy"

    def __init__(self, hass: HomeAssistant) -> None:
        """Initialize NestMediaSource."""
        super().__init__(DOMAIN)
        self.hass = hass

    def _get_config_entry(self, config_entry_id: str) -> NestConfigEntry:
        """Return the config entry."""
        entry = self.hass.config_entries.async_get_entry(config_entry_id)
        if not entry:
            raise Unresolvable(f"Config entry not found: {config_entry_id}")
        return cast(NestConfigEntry, entry)

    @override
    async def async_resolve_media(self, item: MediaSourceItem) -> PlayMedia:
        """Resolve media to a URL."""
        parts = item.identifier.split("/")
        if len(parts) != 3:  # config_entry_id/serial_number/event_id
            raise Unresolvable(
                f"Invalid media identifier for resolving: {item.identifier}"
            )

        config_entry_id, serial_number, event_id = parts
        url = _MEDIA_CLIP_URL_FORMAT.format(
            config_entry_id=config_entry_id,
            serial_number=serial_number,
            event_id=event_id,
        )
        return PlayMedia(url, "video/mp4")

    @override
    async def async_browse_media(
        self,
        item: MediaSourceItem,
    ) -> BrowseMediaSource:
        """Return media browser."""
        if not item.identifier:
            entries = self.hass.config_entries.async_loaded_entries(DOMAIN)
            if len(entries) == 1:
                return await self._browse_cameras(entries[0])
            return self._browse_root(entries)

        parts = item.identifier.split("/")
        config_entry_id = parts[0]
        entry = self._get_config_entry(config_entry_id)

        if len(parts) == 1:
            return await self._browse_cameras(entry)
        if len(parts) == 2:
            return self._browse_days_for_camera(entry, parts[1])
        if len(parts) == 3:
            return await self._browse_event_types_for_day(entry, parts[1], parts[2])
        if len(parts) >= 4:
            try:
                page = int(parts[4]) if len(parts) > 4 else 0
            except ValueError as err:
                raise Unresolvable(
                    f"Invalid media identifier page: {item.identifier}"
                ) from err
            return await self._browse_events_paginated(
                entry, parts[1], parts[2], parts[3], page
            )

        raise BrowseError(f"Invalid media identifier path: {item.identifier}")

    def _browse_root(self, entries: list[NestConfigEntry]) -> BrowseMediaSource:
        """Browse all available config entries."""
        return BrowseMediaSource(
            domain=DOMAIN,
            identifier="",
            media_class=MediaClass.DIRECTORY,
            media_content_type="",
            title=self.name,
            can_play=False,
            can_expand=True,
            children=[
                BrowseMediaSource(
                    domain=DOMAIN,
                    identifier=entry.entry_id,
                    media_class=MediaClass.DIRECTORY,
                    media_content_type="",
                    title=entry.title,
                    can_play=False,
                    can_expand=True,
                )
                for entry in entries
            ],
        )

    async def _browse_cameras(self, entry: NestConfigEntry) -> BrowseMediaSource:
        """Browse all available cameras for a config entry."""
        coordinator = entry.runtime_data
        entity_registry = er.async_get(self.hass)
        return BrowseMediaSource(
            domain=DOMAIN,
            identifier=entry.entry_id,
            media_class=MediaClass.DIRECTORY,
            media_content_type="",
            title="Cameras",
            can_play=False,
            can_expand=True,
            children=[
                BrowseMediaSource(
                    domain=DOMAIN,
                    identifier=f"{entry.entry_id}/{device.serial_number}",
                    media_class=MediaClass.DIRECTORY,
                    media_content_type="",
                    title=f"{device.location} {device.name}".strip(),
                    can_play=False,
                    can_expand=True,
                    thumbnail=(
                        f"/api/camera_proxy/{entity}"
                        if (
                            entity := entity_registry.async_get_entity_id(
                                "camera", DOMAIN, device.serial_number
                            )
                        )
                        else None
                    ),
                )
                for device in coordinator.data.values()
                if isinstance(device, NestCamera) and device.online
            ],
        )

    def _browse_days_for_camera(
        self, entry: NestConfigEntry, serial_number: str
    ) -> BrowseMediaSource:
        """Browse day directories for a specific camera."""
        coordinator = entry.runtime_data
        device = coordinator.data.get(serial_number)
        if not isinstance(device, NestCamera):
            raise Unresolvable(f"Device not found: {serial_number}")

        today = dt_util.now().date()
        children = []
        for i in range(_DAYS_LOOKBACK):
            day = today - dt.timedelta(days=i)
            day_str = day.strftime("%Y-%m-%d")

            if i == 0:
                title = "Today"
            elif i == 1:
                title = "Yesterday"
            else:
                title = day.strftime("%A, %B %d")

            children.append(
                BrowseMediaSource(
                    domain=DOMAIN,
                    identifier=f"{entry.entry_id}/{serial_number}/{day_str}",
                    media_class=MediaClass.DIRECTORY,
                    media_content_type="",
                    title=title,
                    can_play=False,
                    can_expand=True,
                )
            )

        return BrowseMediaSource(
            domain=DOMAIN,
            identifier=f"{entry.entry_id}/{serial_number}",
            media_class=MediaClass.DIRECTORY,
            media_content_type="",
            title=f"Recent Days for {device.location} {device.name}".strip(),
            can_play=False,
            can_expand=True,
            children=children,
        )

    async def _browse_event_types_for_day(
        self, entry: NestConfigEntry, serial_number: str, day_str: str
    ) -> BrowseMediaSource:
        """Browse event type directories for a specific day."""
        coordinator = entry.runtime_data
        device = coordinator.data.get(serial_number)
        if not isinstance(device, NestCamera):
            raise Unresolvable(f"Device not found: {serial_number}")

        try:
            day_dt = dt.datetime.strptime(day_str, "%Y-%m-%d").date()
        except ValueError as err:
            raise Unresolvable(f"Invalid date: {day_str}") from err
        start_of_day = dt_util.start_of_local_day(
            dt.datetime.combine(day_dt, dt.time.min)
        )
        end_of_day = start_of_day + dt.timedelta(days=1)

        try:
            if coordinator.client.is_expired():
                await coordinator.async_reauthenticate()
            events = await coordinator.client.async_get_camera_events(
                device,
                start_time=int(start_of_day.timestamp()),
                end_time=int(end_of_day.timestamp()),
            )
        except (ClientError, TimeoutError, PynestException, HomeAssistantError) as err:
            raise Unresolvable(f"Error fetching events: {err}") from err

        event_counts: dict[str, int] = defaultdict(int)
        for event in events:
            for event_type in event.get("types", []):
                event_counts[event_type] += 1

        children = []
        if events:
            children.append(
                BrowseMediaSource(
                    domain=DOMAIN,
                    identifier=f"{entry.entry_id}/{serial_number}/{day_str}/all",
                    media_class=MediaClass.DIRECTORY,
                    media_content_type="",
                    title=f"All Events ({len(events)})",
                    can_play=False,
                    can_expand=True,
                )
            )
        for event_type, count in sorted(event_counts.items()):
            children.append(
                BrowseMediaSource(
                    domain=DOMAIN,
                    identifier=f"{entry.entry_id}/{serial_number}/{day_str}/{event_type}",
                    media_class=MediaClass.DIRECTORY,
                    media_content_type="",
                    title=f"{event_type.replace('-', ' ').capitalize()} Events ({count})",
                    can_play=False,
                    can_expand=True,
                )
            )

        return BrowseMediaSource(
            domain=DOMAIN,
            identifier=f"{entry.entry_id}/{serial_number}/{day_str}",
            media_class=MediaClass.DIRECTORY,
            media_content_type="",
            title=f"Events for {day_str}",
            can_play=False,
            can_expand=True,
            children=children,
        )

    async def _browse_events_paginated(
        self,
        entry: NestConfigEntry,
        serial_number: str,
        day_str: str,
        browse_event_type: str,
        page: int,
    ) -> BrowseMediaSource:
        """Browse a paginated list of events."""
        coordinator = entry.runtime_data
        device = coordinator.data.get(serial_number)
        if not isinstance(device, NestCamera):
            raise Unresolvable(f"Device not found: {serial_number}")

        try:
            day_dt = dt.datetime.strptime(day_str, "%Y-%m-%d").date()
        except ValueError as err:
            raise Unresolvable(f"Invalid date: {day_str}") from err
        start_of_day = dt_util.start_of_local_day(
            dt.datetime.combine(day_dt, dt.time.min)
        )
        end_of_day = start_of_day + dt.timedelta(days=1)

        types_to_fetch = [browse_event_type] if browse_event_type != "all" else None
        try:
            if coordinator.client.is_expired():
                await coordinator.async_reauthenticate()
            all_events = await coordinator.client.async_get_camera_events(
                device,
                start_time=int(start_of_day.timestamp()),
                end_time=int(end_of_day.timestamp()),
                types=types_to_fetch,
            )
        except (ClientError, TimeoutError, PynestException, HomeAssistantError) as err:
            raise Unresolvable(f"Error fetching events: {err}") from err

        sorted_events = sorted(
            all_events, key=lambda e: e.get("start_time", 0), reverse=True
        )

        start_index = page * _EVENTS_PER_PAGE
        end_index = start_index + _EVENTS_PER_PAGE
        page_events = sorted_events[start_index:end_index]

        children = []
        for event in page_events:
            event_id = event.get("id")
            if not event_id:
                continue

            start_time = event.get("start_time", 0)
            if start_time > 1e10:
                start_time /= 1000
            dt_object = dt_util.as_local(dt_util.utc_from_timestamp(start_time))
            display_type = ", ".join(event.get("types", [])).capitalize()
            if face_name := (event.get("face_name") or "").strip():
                display_type = f"{display_type} ({face_name})"
            title = f"{display_type} at {dt_object.strftime('%H:%M:%S')}"

            # Resolvable identifier
            media_identifier = f"{entry.entry_id}/{serial_number}/{event_id}"

            thumbnail_url = _MEDIA_THUMBNAIL_URL_FORMAT.format(
                config_entry_id=entry.entry_id,
                serial_number=serial_number,
                event_id=event_id,
            )

            children.append(
                BrowseMediaSource(
                    domain=DOMAIN,
                    identifier=media_identifier,
                    media_class=MediaClass.VIDEO,
                    media_content_type="video/mp4",
                    title=title,
                    can_play=True,
                    can_expand=False,
                    thumbnail=thumbnail_url,
                )
            )

        # Add "Next Page" button if there are more events
        if len(sorted_events) > end_index:
            children.append(
                BrowseMediaSource(
                    domain=DOMAIN,
                    identifier=f"{entry.entry_id}/{serial_number}/{day_str}/{browse_event_type}/{page + 1}",
                    media_class=MediaClass.DIRECTORY,
                    media_content_type="",
                    title=f"Next Page ({end_index + 1} - {min(end_index + _EVENTS_PER_PAGE, len(sorted_events))})",
                    can_play=False,
                    can_expand=True,
                )
            )

        title_event_type = browse_event_type.replace("-", " ").capitalize()
        return BrowseMediaSource(
            domain=DOMAIN,
            identifier=f"{entry.entry_id}/{serial_number}/{day_str}/{browse_event_type}",
            media_class=MediaClass.DIRECTORY,
            media_content_type="",
            title=f"{title_event_type} Events",
            can_play=False,
            can_expand=True,
            children=children,
        )
