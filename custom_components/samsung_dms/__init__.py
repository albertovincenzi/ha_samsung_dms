"""The Samsung DMS integration."""

from __future__ import annotations

import logging
from collections.abc import Mapping
from typing import Any

import aiohttp
import voluptuous as vol
from homeassistant.config_entries import ConfigEntry
from homeassistant.const import Platform
from homeassistant.core import HomeAssistant, ServiceCall
from homeassistant.exceptions import (
    ConfigEntryAuthFailed,
    ConfigEntryNotReady,
    ServiceValidationError,
)
from homeassistant.helpers import config_validation as cv
from homeassistant.helpers import device_registry as dr
from homeassistant.helpers import entity_registry as er
from homeassistant.helpers.service import async_extract_entity_ids

from .api import (
    SamsungDMSAuthError,
    SamsungDMSClient,
    SamsungDMSConnectionError,
)
from .const import (
    CONF_HOST,
    CONF_PASSWORD,
    CONF_USERNAME,
    CONF_VERIFY_SSL,
    DEFAULT_VERIFY_SSL,
    DOMAIN,
)
from .coordinator import SamsungDMSCoordinator
from .outdoor import outdoor_device_info

_LOGGER = logging.getLogger(__name__)

PLATFORMS: list[Platform] = [
    Platform.CLIMATE,
    Platform.WATER_HEATER,
    Platform.FAN,
    Platform.SWITCH,
    Platform.BINARY_SENSOR,
    Platform.SENSOR,
    Platform.BUTTON,
    Platform.SELECT,
]

SERVICE_SET_USE_LIMIT = "set_use_limit"
# service field -> DMS form field
_LIMIT_FIELDS = {
    "cool_min": "coolLowerTemp",
    "cool_max": "coolUpperTemp",
    "heat_min": "heatLowerTemp",
    "heat_max": "heatUpperTemp",
}
# Accepts entity_id, device_id and area_id targets.
_SET_USE_LIMIT_SCHEMA = cv.make_entity_service_schema(
    {vol.Optional(field): vol.Coerce(float) for field in _LIMIT_FIELDS}
)


def _validate_limits(data: Mapping[str, Any]) -> None:
    """Reject a call whose minimum is above its maximum."""
    for low, high in (("cool_min", "cool_max"), ("heat_min", "heat_max")):
        if low in data and high in data and data[low] > data[high]:
            raise ServiceValidationError(
                translation_domain=DOMAIN,
                translation_key="invalid_limits",
                translation_placeholders={
                    "min": str(data[low]),
                    "max": str(data[high]),
                },
            )


async def _async_register_services(hass: HomeAssistant) -> None:
    """Register integration services once."""
    if hass.services.has_service(DOMAIN, SERVICE_SET_USE_LIMIT):
        return

    async def _handle_set_use_limit(call: ServiceCall) -> None:
        _validate_limits(call.data)
        overrides = {
            form_field: f"{float(call.data[svc_field]):.1f}"
            for svc_field, form_field in _LIMIT_FIELDS.items()
            if svc_field in call.data
        }
        if not overrides:
            return
        # Group the targets by DMS so each controller gets one form round-trip
        # and a unit address is only ever changed on the DMS that owns it.
        registry = er.async_get(hass)
        changes: dict[str, dict[str, dict[str, str]]] = {}
        for entity_id in await async_extract_entity_ids(call):
            entity = registry.async_get(entity_id)
            state = hass.states.get(entity_id)
            addr = state and state.attributes.get("address")
            if entity is None or entity.platform != DOMAIN or not addr:
                continue
            changes.setdefault(entity.config_entry_id, {})[addr] = dict(overrides)
        for entry_id, entry_changes in changes.items():
            entry = hass.config_entries.async_get_entry(entry_id)
            coordinator = getattr(entry, "runtime_data", None)
            if coordinator is not None:
                await coordinator.async_set_use_limits(entry_changes)

    hass.services.async_register(
        DOMAIN,
        SERVICE_SET_USE_LIMIT,
        _handle_set_use_limit,
        schema=_SET_USE_LIMIT_SCHEMA,
    )


async def async_setup_entry(hass: HomeAssistant, entry: ConfigEntry) -> bool:
    """Set up Samsung DMS from a config entry."""
    verify_ssl = entry.data.get(CONF_VERIFY_SSL, DEFAULT_VERIFY_SSL)

    # A bare-IP host requires an unsafe cookie jar to retain JSESSIONID, and the
    # DMS ships a self-signed cert so TLS verification is normally disabled.
    connector = aiohttp.TCPConnector(ssl=verify_ssl)
    session = aiohttp.ClientSession(
        connector=connector,
        cookie_jar=aiohttp.CookieJar(unsafe=True),
    )

    client = SamsungDMSClient(
        host=entry.data[CONF_HOST],
        username=entry.data[CONF_USERNAME],
        password=entry.data[CONF_PASSWORD],
        session=session,
    )

    try:
        await client.async_login()
    except SamsungDMSAuthError as err:
        await session.close()
        raise ConfigEntryAuthFailed(str(err)) from err
    except SamsungDMSConnectionError as err:
        await session.close()
        raise ConfigEntryNotReady(str(err)) from err

    coordinator = SamsungDMSCoordinator(hass, entry, client)
    # Friendly names/models come from a separate tree-view call; load once.
    await coordinator.async_load_metadata()
    try:
        await coordinator.async_config_entry_first_refresh()
    except Exception:
        await session.close()
        raise

    entry.runtime_data = coordinator
    # ``session.close`` is a coroutine function; HA awaits it during unload.
    entry.async_on_unload(session.close)
    entry.async_on_unload(entry.add_update_listener(_async_update_listener))

    # Child devices link to their outdoor unit by registry id, so the outdoor
    # devices must exist before any platform builds its entities.
    device_registry = dr.async_get(hass)
    for addr in coordinator.outdoor_addrs:
        device_registry.async_get_or_create_from_info(
            config_entry_id=entry.entry_id,
            device_info=outdoor_device_info(coordinator, addr),
        )

    await hass.config_entries.async_forward_entry_setups(entry, PLATFORMS)
    await _async_register_services(hass)
    return True


async def _async_update_listener(hass: HomeAssistant, entry: ConfigEntry) -> None:
    """Reload the entry when its options change (e.g. polling interval)."""
    await hass.config_entries.async_reload(entry.entry_id)


async def async_unload_entry(hass: HomeAssistant, entry: ConfigEntry) -> bool:
    """Unload a config entry."""
    return await hass.config_entries.async_unload_platforms(entry, PLATFORMS)
