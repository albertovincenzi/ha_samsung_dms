"""Tests for the ERV Plus controls: filter reset, DX coil mode, mode limit."""

from __future__ import annotations

from collections.abc import Generator
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from homeassistant.core import HomeAssistant
from homeassistant.helpers import entity_registry as er
from pytest_homeassistant_custom_component.common import MockConfigEntry

from custom_components.samsung_dms.api import SamsungDMSClient
from custom_components.samsung_dms.const import DOMAIN

_ERV = "02.00.09"


@pytest.fixture(autouse=True)
def no_confirm_polls() -> Generator[None, None, None]:
    """Skip the delayed confirmation polls so no timers outlive a test."""
    with patch("custom_components.samsung_dms.coordinator.CONFIRM_REFRESH_DELAYS", ()):
        yield


async def _setup_erv(
    hass: HomeAssistant, entry: MockConfigEntry, mock_client: MagicMock
) -> dict[str, str]:
    """Load an entry with one ERV Plus; return its entity ids by key."""
    mock_client.async_get_indoor_metadata.return_value = {
        _ERV: {"indoor_type": "pluserv"}
    }
    mock_client.async_get_monitoring.return_value = [
        {"addr": _ERV, "power": "on", "opMode": "heat", "filterWarning": "true"}
    ]
    entry.add_to_hass(hass)
    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()
    registry = er.async_get(hass)
    ids = {
        key: registry.async_get_entity_id(
            platform, DOMAIN, f"{entry.entry_id}_{_ERV}_{key}"
        )
        for platform, key in (
            ("button", "reset_filter"),
            ("select", "dx_mode"),
            ("select", "mode_limit"),
        )
    }
    assert all(ids.values()), ids
    return ids


async def test_reset_filter_sends_reset_command(
    hass: HomeAssistant, mock_config_entry: MockConfigEntry, mock_client: MagicMock
) -> None:
    """The button sends the same tag as the DMS panel's Reset filter."""
    ids = await _setup_erv(hass, mock_config_entry, mock_client)

    await hass.services.async_call(
        "button", "press", {"entity_id": ids["reset_filter"]}, blocking=True
    )

    mock_client.async_control.assert_awaited_once_with([_ERV], {"resetFilter": "true"})
    assert await hass.config_entries.async_unload(mock_config_entry.entry_id)


async def test_dx_mode_select_reads_and_sends_operation_mode(
    hass: HomeAssistant, mock_config_entry: MockConfigEntry, mock_client: MagicMock
) -> None:
    """The DX coil select shows opMode and writes operationMode."""
    ids = await _setup_erv(hass, mock_config_entry, mock_client)
    assert hass.states.get(ids["dx_mode"]).state == "heat"

    await hass.services.async_call(
        "select",
        "select_option",
        {"entity_id": ids["dx_mode"], "option": "off"},
        blocking=True,
    )

    mock_client.async_control.assert_awaited_once_with(
        [_ERV], {"operationMode": "off"}
    )
    assert await hass.config_entries.async_unload(mock_config_entry.entry_id)


async def test_mode_limit_select_sends_restriction(
    hass: HomeAssistant, mock_config_entry: MockConfigEntry, mock_client: MagicMock
) -> None:
    """The mode limit uses the restriction message, not a device control."""
    ids = await _setup_erv(hass, mock_config_entry, mock_client)
    # No controlMode reported yet -> the select has no current option.
    assert hass.states.get(ids["mode_limit"]).state == "unknown"

    await hass.services.async_call(
        "select",
        "select_option",
        {"entity_id": ids["mode_limit"], "option": "heat"},
        blocking=True,
    )

    mock_client.async_set_mode_restriction.assert_awaited_once_with([_ERV], "heat")
    mock_client.async_control.assert_not_called()
    assert await hass.config_entries.async_unload(mock_config_entry.entry_id)


async def test_mode_restriction_payload_matches_dms_panel() -> None:
    """The XML matches what the DMS web UI builds for coolonly/heatonly."""
    client = SamsungDMSClient(
        host="192.168.1.100", username="admin", password="secret", session=MagicMock()
    )
    client._post = AsyncMock()

    await client.async_set_mode_restriction([_ERV], "cool")

    body = client._post.await_args.args[1]
    assert (
        "<setUseRestriction><restrictionList><restriction>"
        "<operationMode><useMode>cool</useMode><controlMode>cool</controlMode>"
        "</operationMode><addressList><address>02.00.09</address></addressList>"
        "</restriction></restrictionList></setUseRestriction>"
    ) in body
