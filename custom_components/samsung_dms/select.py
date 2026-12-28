"""Select platform for Samsung ERV Plus units (DX coil mode, mode limit)."""

from __future__ import annotations

from collections.abc import Awaitable, Callable
from dataclasses import dataclass

from homeassistant.components.select import SelectEntity, SelectEntityDescription
from homeassistant.config_entries import ConfigEntry
from homeassistant.const import EntityCategory
from homeassistant.core import HomeAssistant
from homeassistant.helpers.entity_platform import AddEntitiesCallback
from homeassistant.helpers.update_coordinator import CoordinatorEntity

from .const import DEVICE_TYPE_PLUSERV, ERV_DX_MODES, ERV_MODE_LIMITS
from .coordinator import SamsungDMSCoordinator
from .fan import erv_device_info


@dataclass(frozen=True, kw_only=True)
class DMSSelectDescription(SelectEntityDescription):
    """Describes an ERV setting: where it is read and how it is sent."""

    source: str  # monitoring field the DMS reports the value in
    select_fn: Callable[[SamsungDMSCoordinator, str, str], Awaitable[None]]


SELECT_TYPES: tuple[DMSSelectDescription, ...] = (
    DMSSelectDescription(
        key="dx_mode",
        translation_key="dx_mode",
        options=ERV_DX_MODES,
        source="opMode",
        select_fn=lambda coordinator, addr, option: coordinator.async_send_control(
            addr, {"operationMode": option}, optimistic={"opMode": option}
        ),
    ),
    DMSSelectDescription(
        key="mode_limit",
        translation_key="mode_limit",
        options=ERV_MODE_LIMITS,
        source="controlMode",
        entity_category=EntityCategory.CONFIG,
        select_fn=lambda coordinator, addr, option: coordinator.async_set_mode_limit(
            addr, option
        ),
    ),
)


async def async_setup_entry(
    hass: HomeAssistant,
    entry: ConfigEntry,
    async_add_entities: AddEntitiesCallback,
) -> None:
    """Set up the ERV setting selects."""
    coordinator: SamsungDMSCoordinator = entry.runtime_data
    async_add_entities(
        SamsungDMSSelect(coordinator, addr, description)
        for addr in coordinator.data
        if coordinator.device_type(addr) == DEVICE_TYPE_PLUSERV
        for description in SELECT_TYPES
    )


class SamsungDMSSelect(CoordinatorEntity[SamsungDMSCoordinator], SelectEntity):
    """One ERV setting shown as a list of options."""

    _attr_has_entity_name = True
    entity_description: DMSSelectDescription

    def __init__(
        self,
        coordinator: SamsungDMSCoordinator,
        addr: str,
        description: DMSSelectDescription,
    ) -> None:
        """Initialise the select for a given ERV address and setting."""
        super().__init__(coordinator)
        self._addr = addr
        self.entity_description = description
        self._attr_unique_id = f"{coordinator.entry.entry_id}_{addr}_{description.key}"
        self._attr_device_info = erv_device_info(coordinator, addr)

    @property
    def available(self) -> bool:
        """Return True when the coordinator still reports this unit."""
        return super().available and self._addr in self.coordinator.data

    @property
    def current_option(self) -> str | None:
        """Return the reported value, or None when it is not a known option."""
        unit = self.coordinator.data.get(self._addr, {})
        value = unit.get(self.entity_description.source)
        return value if value in self.options else None

    async def async_select_option(self, option: str) -> None:
        """Send the chosen option to the DMS."""
        await self.entity_description.select_fn(self.coordinator, self._addr, option)
