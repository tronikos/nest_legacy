"""Select platform for Nest."""

from dataclasses import dataclass
from typing import override

from bidict import bidict

from homeassistant.components.select import SelectEntity, SelectEntityDescription
from homeassistant.const import STATE_UNAVAILABLE, STATE_UNKNOWN, EntityCategory
from homeassistant.core import HomeAssistant
from homeassistant.helpers.entity_platform import AddConfigEntryEntitiesCallback
from homeassistant.util import ensure_unique_string

from .coordinator import NestConfigEntry, NestCoordinator
from .entity import NestEntity
from .pynest.enums import DualFuelBreakpointOverride, StructureMode
from .pynest.models import NestProtect, NestStructure, NestTempSensor, NestThermostat

PARALLEL_UPDATES = 0

_INTERNAL = "internal"

_BRIGHTNESS_BIDICT: bidict[int, str] = bidict({1: "low", 2: "medium", 3: "high"})


@dataclass(frozen=True, kw_only=True)
class NestProtectSelectEntityDescription(SelectEntityDescription):
    """Class to describe a Nest Protect select entity."""


@dataclass(frozen=True, kw_only=True)
class NestStructureSelectEntityDescription(SelectEntityDescription):
    """Class to describe a Nest Structure select entity."""


@dataclass(frozen=True, kw_only=True)
class NestThermostatSelectEntityDescription(SelectEntityDescription):
    """Class to describe a Nest Thermostat select entity."""


_PROTECT_DESCRIPTIONS: tuple[NestProtectSelectEntityDescription, ...] = (
    NestProtectSelectEntityDescription(
        key="night_light_brightness",
        translation_key="night_light_brightness",
        icon="mdi:lightbulb-on",
        options=[*_BRIGHTNESS_BIDICT.inverse],
        entity_category=EntityCategory.CONFIG,
    ),
)

_STRUCTURE_DESCRIPTIONS: tuple[NestStructureSelectEntityDescription, ...] = (
    NestStructureSelectEntityDescription(
        key="mode",
        translation_key="home_away_mode",
        icon="mdi:home-account",
        options=[e.value for e in StructureMode],
    ),
)

_THERMOSTAT_DESCRIPTIONS: tuple[NestThermostatSelectEntityDescription, ...] = (
    NestThermostatSelectEntityDescription(
        key="dual_fuel_breakpoint_override",
        translation_key="dual_fuel_breakpoint_override",
        icon="mdi:fire",
        options=[e.value for e in DualFuelBreakpointOverride],
        entity_category=EntityCategory.CONFIG,
    ),
)


async def async_setup_entry(
    hass: HomeAssistant,
    entry: NestConfigEntry,
    async_add_devices: AddConfigEntryEntitiesCallback,
) -> None:
    """Set up the Nest selects from a config entry."""
    coordinator = entry.runtime_data
    entities: list[SelectEntity] = [
        NestProtectSelect(coordinator, device, description)
        for device in coordinator.data.values()
        if isinstance(device, NestProtect)
        for description in _PROTECT_DESCRIPTIONS
        if getattr(device, description.key, None) is not None
    ]
    entities.extend(
        NestStructureSelect(coordinator, device, description)
        for device in coordinator.data.values()
        if isinstance(device, NestStructure)
        for description in _STRUCTURE_DESCRIPTIONS
    )
    entities.extend(
        NestThermostatSelect(coordinator, device, description)
        for device in coordinator.data.values()
        if isinstance(device, NestThermostat) and device.has_dual_fuel
        for description in _THERMOSTAT_DESCRIPTIONS
    )
    paired_thermostats = {
        sensor.associated_thermostat_object_key
        for sensor in coordinator.data.values()
        if isinstance(sensor, NestTempSensor)
    }
    entities.extend(
        NestActiveTemperatureSensorSelect(coordinator, device)
        for device in coordinator.data.values()
        if isinstance(device, NestThermostat)
        and device.object_key in paired_thermostats
    )
    async_add_devices(entities)


class NestProtectSelect(NestEntity[NestProtect], SelectEntity):
    """Representation of a Nest Protect Select."""

    entity_description: NestProtectSelectEntityDescription

    def __init__(
        self,
        coordinator: NestCoordinator,
        device: NestProtect,
        description: NestProtectSelectEntityDescription,
    ) -> None:
        """Initialize the select entity."""
        super().__init__(coordinator, device)
        self.entity_description = description
        self._attr_unique_id = f"{device.serial_number}-{description.key}"

    @override
    @property
    def current_option(self) -> str | None:
        """Return the selected entity option."""
        state = getattr(self.device, self.entity_description.key)
        return _BRIGHTNESS_BIDICT.get(state)

    @override
    async def async_select_option(self, option: str) -> None:
        """Change the selected option."""
        brightness_level = _BRIGHTNESS_BIDICT.inverse.get(option)
        await self._set_device_data({self.entity_description.key: brightness_level})


class NestStructureSelect(NestEntity[NestStructure], SelectEntity):
    """Representation of a Nest Structure Select."""

    entity_description: NestStructureSelectEntityDescription
    _attr_name = None  # The select is the main feature of the device

    def __init__(
        self,
        coordinator: NestCoordinator,
        device: NestStructure,
        description: NestStructureSelectEntityDescription,
    ) -> None:
        """Initialize the select entity."""
        super().__init__(coordinator, device)
        self.entity_description = description
        self._attr_unique_id = f"{device.serial_number}-{description.key}"

    @override
    @property
    def current_option(self) -> str | None:
        """Return the selected entity option."""
        return self.device.mode.value

    @override
    async def async_select_option(self, option: str) -> None:
        """Change the selected option."""
        await self._set_device_data({self.entity_description.key: option})


class NestThermostatSelect(NestEntity[NestThermostat], SelectEntity):
    """Representation of a Nest Thermostat Select."""

    entity_description: NestThermostatSelectEntityDescription

    def __init__(
        self,
        coordinator: NestCoordinator,
        device: NestThermostat,
        description: NestThermostatSelectEntityDescription,
    ) -> None:
        """Initialize the select entity."""
        super().__init__(coordinator, device)
        self.entity_description = description
        self._attr_unique_id = f"{device.serial_number}-{description.key}"

    @override
    @property
    def current_option(self) -> str | None:
        """Return the selected entity option."""
        return getattr(self.device, self.entity_description.key)

    @override
    async def async_select_option(self, option: str) -> None:
        """Change the selected option."""
        await self._set_device_data({self.entity_description.key: option})


class NestActiveTemperatureSensorSelect(NestEntity[NestThermostat], SelectEntity):
    """Select the sensor the thermostat uses for climate control."""

    _attr_translation_key = "active_temperature_sensor"
    _attr_icon = "mdi:thermometer-check"

    def __init__(self, coordinator: NestCoordinator, device: NestThermostat) -> None:
        """Initialize the temperature sensor selection."""
        super().__init__(coordinator, device)
        self._attr_unique_id = f"{device.serial_number}-active_temperature_sensor"

    @property
    def _sensors(self) -> dict[str, NestTempSensor]:
        """Map distinct options to the thermostat's currently paired sensors."""
        paired = [
            sensor
            for sensor in self.coordinator.data.values()
            if isinstance(sensor, NestTempSensor)
            and sensor.associated_thermostat_object_key == self.device.object_key
        ]
        sensors: dict[str, NestTempSensor] = {}
        reserved = {_INTERNAL, STATE_UNKNOWN, STATE_UNAVAILABLE}
        for sensor in sorted(paired, key=lambda sensor: sensor.serial_number):
            name = sensor.name.strip() or sensor.location or sensor.model or "Sensor"
            option = ensure_unique_string(name, reserved)
            reserved.add(option)
            if sensor.online or sensor.is_active_sensor:
                sensors[option] = sensor
        return sensors

    @override
    @property
    def options(self) -> list[str]:
        """Return the built-in sensor and the paired remote sensors."""
        return [_INTERNAL, *self._sensors]

    @override
    @property
    def current_option(self) -> str | None:
        """Return only a single source explicitly reported by Nest."""
        if self.device.uses_internal_sensor is True:
            return _INTERNAL
        if self.device.uses_internal_sensor is False:
            for option, sensor in self._sensors.items():
                if sensor.is_active_sensor:
                    return option
        return None

    @override
    @property
    def available(self) -> bool:
        """Do not offer control for missing, grouped or unresolved selections."""
        return (
            super().available
            and bool(self._sensors)
            and self.current_option is not None
        )

    @override
    async def async_select_option(self, option: str) -> None:
        """Use the same commands as the remote switches and wait for Nest updates."""
        current = self.current_option
        if current is None or option == current:
            return
        # Only switching off the currently active remote restores the backplate.
        active = option != _INTERNAL
        sensor = self._sensors[option if active else current]
        await self.coordinator.async_set_device_data(
            sensor, {"is_active_sensor": active}
        )
