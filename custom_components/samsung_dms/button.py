"""Button platform for Samsung DMS units (filter reset)."""

from __future__ import annotations

from homeassistant.components.button import ButtonEntity
from homeassistant.config_entries import ConfigEntry
from homeassistant.const import EntityCategory
from homeassistant.core import HomeAssistant
from homeassistant.helpers.device_registry import DeviceInfo
from homeassistant.helpers.entity_platform import AddEntitiesCallback
from homeassistant.helpers.update_coordinator import CoordinatorEntity

from .const import DEVICE_TYPE_EHS, DOMAIN
from .coordinator import SamsungDMSCoordinator


async def async_setup_entry(
    hass: HomeAssistant,
    entry: ConfigEntry,
    async_add_entities: AddEntitiesCallback,
) -> None:
    """Set up a filter-reset button for split, duct and ERV units."""
    coordinator: SamsungDMSCoordinator = entry.runtime_data
    # The EHS hydro unit has no air filter to reset.
    async_add_entities(
        SamsungDMSFilterReset(coordinator, addr)
        for addr in coordinator.data
        if coordinator.device_type(addr) != DEVICE_TYPE_EHS
    )


class SamsungDMSFilterReset(CoordinatorEntity[SamsungDMSCoordinator], ButtonEntity):
    """Reset a unit's filter-hours counter and clear its filter warning."""

    _attr_has_entity_name = True
    _attr_translation_key = "reset_filter"
    _attr_entity_category = EntityCategory.CONFIG

    def __init__(self, coordinator: SamsungDMSCoordinator, addr: str) -> None:
        """Initialise the button for a given unit address."""
        super().__init__(coordinator)
        self._addr = addr
        self._attr_unique_id = f"{coordinator.entry.entry_id}_{addr}_reset_filter"
        # Same device as the unit's other entities (see binary_sensor.py).
        meta = coordinator.metadata.get(addr, {})
        self._attr_device_info = coordinator.with_via_device(
            DeviceInfo(
                identifiers={(DOMAIN, f"{coordinator.entry.entry_id}_{addr}")},
                name=meta.get("name") or f"Samsung {addr}",
                manufacturer="Samsung",
            ),
            addr,
        )

    @property
    def available(self) -> bool:
        """Return True when the coordinator still reports this unit."""
        return super().available and self._addr in self.coordinator.data

    async def async_press(self) -> None:
        """Send the same command as the DMS panel's Reset filter button."""
        await self.coordinator.async_send_control(
            self._addr, {"resetFilter": "true"}, optimistic={"filterWarning": "false"}
        )
