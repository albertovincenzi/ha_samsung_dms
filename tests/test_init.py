"""Tests for setup/unload and the diagnostics dump."""

from __future__ import annotations

from unittest.mock import MagicMock, patch

import pytest
from homeassistant.components.diagnostics.const import REDACTED
from homeassistant.config_entries import ConfigEntryState
from homeassistant.core import HomeAssistant
from homeassistant.exceptions import ServiceValidationError
from homeassistant.helpers import device_registry as dr
from homeassistant.helpers import entity_registry as er
from pytest_homeassistant.common import MockConfigEntry

from custom_components.samsung_dms.const import (
    CONF_HOST,
    CONF_PASSWORD,
    CONF_USERNAME,
    DOMAIN,
)
from custom_components.samsung_dms.diagnostics import (
    async_get_config_entry_diagnostics,
)


async def test_setup_and_unload(
    hass: HomeAssistant,
    mock_config_entry: MockConfigEntry,
    mock_client: MagicMock,
) -> None:
    """The entry loads with a mocked client and unloads cleanly."""
    mock_config_entry.add_to_hass(hass)

    assert await hass.config_entries.async_setup(mock_config_entry.entry_id)
    await hass.async_block_till_done()
    assert mock_config_entry.state is ConfigEntryState.LOADED

    assert await hass.config_entries.async_unload(mock_config_entry.entry_id)
    await hass.async_block_till_done()
    assert mock_config_entry.state is ConfigEntryState.NOT_LOADED


async def test_diagnostics_redacts_credentials(
    hass: HomeAssistant,
    mock_config_entry: MockConfigEntry,
    mock_client: MagicMock,
) -> None:
    """Credentials are redacted; the host (a LAN address) is kept."""
    mock_config_entry.add_to_hass(hass)
    assert await hass.config_entries.async_setup(mock_config_entry.entry_id)
    await hass.async_block_till_done()

    diag = await async_get_config_entry_diagnostics(hass, mock_config_entry)
    data = diag["entry"]["data"]

    assert data[CONF_PASSWORD] == REDACTED
    assert data[CONF_USERNAME] == REDACTED
    assert data[CONF_HOST] == "192.168.1.100"


_UNIT_ADDR = "01.00.01"


async def _setup_entry_with_unit(
    hass: HomeAssistant, entry: MockConfigEntry, mock_client: MagicMock
) -> str:
    """Load an entry that reports one indoor unit; return its climate entity."""
    mock_client.async_get_monitoring.return_value = [
        {"addr": _UNIT_ADDR, "power": "off", "opMode": "cool", "setTemp": "24"}
    ]
    entry.add_to_hass(hass)
    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()
    entity_id = er.async_get(hass).async_get_entity_id(
        "climate", DOMAIN, f"{entry.entry_id}_{_UNIT_ADDR}"
    )
    assert entity_id is not None
    return entity_id


async def test_unit_device_nests_under_outdoor_unit(
    hass: HomeAssistant,
    mock_config_entry: MockConfigEntry,
    mock_client: MagicMock,
) -> None:
    """Setup registers the outdoor unit first, so the indoor device links to it."""
    mock_client.async_get_outdoor_addresses.return_value = ["01.00.00"]
    entity_id = await _setup_entry_with_unit(hass, mock_config_entry, mock_client)

    devices = dr.async_get(hass)
    outdoor = devices.async_get_device_by_identifier(
        (DOMAIN, f"{mock_config_entry.entry_id}_outdoor_01.00.00"),
        mock_config_entry.entry_id,
    )
    unit = devices.async_get(er.async_get(hass).async_get(entity_id).device_id)
    assert outdoor is not None
    assert unit.via_device_id == outdoor.id
    assert await hass.config_entries.async_unload(mock_config_entry.entry_id)


async def test_climate_reports_native_setpoint(
    hass: HomeAssistant,
    mock_config_entry: MockConfigEntry,
    mock_client: MagicMock,
) -> None:
    """The setpoint reaches the state through the native_* properties."""
    entity_id = await _setup_entry_with_unit(hass, mock_config_entry, mock_client)
    assert hass.states.get(entity_id).attributes["temperature"] == 24
    assert await hass.config_entries.async_unload(mock_config_entry.entry_id)


async def test_set_use_limit_rejects_min_above_max(
    hass: HomeAssistant,
    mock_config_entry: MockConfigEntry,
    mock_client: MagicMock,
) -> None:
    """A minimum above the maximum is refused before touching the DMS."""
    entity_id = await _setup_entry_with_unit(hass, mock_config_entry, mock_client)

    with pytest.raises(ServiceValidationError):
        await hass.services.async_call(
            DOMAIN,
            "set_use_limit",
            {"entity_id": entity_id, "cool_min": 28, "cool_max": 22},
            blocking=True,
        )

    mock_client.async_set_use_limits.assert_not_called()
    assert await hass.config_entries.async_unload(mock_config_entry.entry_id)


async def test_set_use_limit_only_changes_the_owning_dms(
    hass: HomeAssistant,
    mock_config_entry: MockConfigEntry,
    mock_client: MagicMock,
) -> None:
    """Two DMS with the same unit address: only the targeted one changes."""
    entity_id = await _setup_entry_with_unit(hass, mock_config_entry, mock_client)
    other = MockConfigEntry(
        domain=DOMAIN,
        title="Samsung DMS (192.168.1.101)",
        data={**mock_config_entry.data, CONF_HOST: "192.168.1.101"},
        unique_id="192.168.1.101",
    )
    await _setup_entry_with_unit(hass, other, mock_client)

    await hass.services.async_call(
        DOMAIN,
        "set_use_limit",
        {"entity_id": entity_id, "cool_min": 22},
        blocking=True,
    )

    mock_client.async_set_use_limits.assert_awaited_once_with(
        {_UNIT_ADDR: {"coolLowerTemp": "22.0"}}
    )
    for entry in (mock_config_entry, other):
        assert await hass.config_entries.async_unload(entry.entry_id)


async def test_reset_filter_button_exists_for_indoor_units(
    hass: HomeAssistant,
    mock_config_entry: MockConfigEntry,
    mock_client: MagicMock,
) -> None:
    """Every unit, not only the ERV, gets a working filter-reset button."""
    await _setup_entry_with_unit(hass, mock_config_entry, mock_client)
    button_id = er.async_get(hass).async_get_entity_id(
        "button", DOMAIN, f"{mock_config_entry.entry_id}_{_UNIT_ADDR}_reset_filter"
    )
    assert button_id is not None

    with patch("custom_components.samsung_dms.coordinator.CONFIRM_REFRESH_DELAYS", ()):
        await hass.services.async_call(
            "button", "press", {"entity_id": button_id}, blocking=True
        )

    mock_client.async_control.assert_awaited_once_with(
        [_UNIT_ADDR], {"resetFilter": "true"}
    )
    assert await hass.config_entries.async_unload(mock_config_entry.entry_id)


async def test_no_reset_filter_button_for_ehs(
    hass: HomeAssistant,
    mock_config_entry: MockConfigEntry,
    mock_client: MagicMock,
) -> None:
    """The EHS hydro unit has no air filter: no reset button, no filter sensor.

    A filter sensor left by an older version is removed from the registry.
    """
    ehs_addr = "03.00.00"
    prefix = f"{mock_config_entry.entry_id}_{ehs_addr}"
    mock_client.async_get_indoor_metadata.return_value = {
        ehs_addr: {"indoor_type": "ehs"}
    }
    mock_client.async_get_monitoring.return_value = [
        {"addr": ehs_addr, "power": "off", "opMode": "heat"}
    ]
    mock_config_entry.add_to_hass(hass)
    registry = er.async_get(hass)
    stale = registry.async_get_or_create(
        "binary_sensor", DOMAIN, f"{prefix}_filter", config_entry=mock_config_entry
    )
    assert await hass.config_entries.async_setup(mock_config_entry.entry_id)
    await hass.async_block_till_done()

    assert not registry.async_get_entity_id("button", DOMAIN, f"{prefix}_reset_filter")
    assert registry.async_get(stale.entity_id) is None
    assert registry.async_get_entity_id("binary_sensor", DOMAIN, f"{prefix}_fault")
    assert await hass.config_entries.async_unload(mock_config_entry.entry_id)
