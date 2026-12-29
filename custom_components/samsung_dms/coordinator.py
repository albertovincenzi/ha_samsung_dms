"""DataUpdateCoordinator for the Samsung DMS integration."""

from __future__ import annotations

import asyncio
import logging
from collections.abc import Awaitable, Callable
from datetime import timedelta
from functools import partial
from time import monotonic
from typing import Any

from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant
from homeassistant.exceptions import ConfigEntryAuthFailed, HomeAssistantError
from homeassistant.helpers import device_registry as dr
from homeassistant.helpers.event import async_call_later
from homeassistant.helpers.update_coordinator import DataUpdateCoordinator, UpdateFailed

from .api import SamsungDMSAuthError, SamsungDMSClient, SamsungDMSError
from .const import (
    CONF_SCAN_INTERVAL,
    CONFIRM_REFRESH_DELAYS,
    DEFAULT_SCAN_INTERVAL_SECONDS,
    DEVICE_TYPE_INDOOR,
    DOMAIN,
    OPTIMISTIC_TTL_SECONDS,
)
from .vrf_health import STATUS_ALERT, STATUS_OK, assess_outdoor

_LOGGER = logging.getLogger(__name__)

# Verdict persistence (hysteresis) for outdoor health, in consecutive polls.
# A VRF unit can momentarily cross a cycle threshold during modulation; require
# the condition to hold before raising a warning, and to clear before dropping
# it (~90 s each at the 30 s scan interval). ALERT-level conditions (comm error,
# extreme temperatures) bypass the raise delay for safety.
_HEALTH_RAISE_POLLS = 3
_HEALTH_CLEAR_POLLS = 3


class SamsungDMSCoordinator(DataUpdateCoordinator[dict[str, dict[str, Any]]]):
    """Polls the DMS and exposes state keyed by indoor-unit address."""

    def __init__(
        self,
        hass: HomeAssistant,
        entry: ConfigEntry,
        client: SamsungDMSClient,
    ) -> None:
        """Initialise the coordinator."""
        seconds = entry.options.get(
            CONF_SCAN_INTERVAL, DEFAULT_SCAN_INTERVAL_SECONDS
        )
        super().__init__(
            hass,
            _LOGGER,
            name=DOMAIN,
            update_interval=timedelta(seconds=seconds),
        )
        self.client = client
        self.entry = entry
        # addr -> {name, sub_type, indoor_type, model_code, version}
        self.metadata: dict[str, dict[str, Any]] = {}
        # Outdoor units: addresses + latest cycle data (with computed health).
        self.outdoor_addrs: list[str] = []
        self.outdoor: dict[str, dict[str, Any]] = {}
        # Pending optimistic overrides (monitoring-key space) applied on top of
        # each poll until the DMS confirms them or they age out. Keyed by addr.
        self._health_streak: dict[str, dict[str, Any]] = {}
        self._optimistic: dict[str, dict[str, Any]] = {}
        self._optimistic_until: dict[str, float] = {}
        # The use-limit page is a whole-form read-modify-write: serialise it so
        # two concurrent service calls cannot overwrite each other's changes.
        self._use_limit_lock = asyncio.Lock()

    def device_type(self, addr: str) -> str:
        """Return the device class for an address.

        One of ``indoor`` / ``ehs`` / ``pluserv``. Falls back to ``indoor``
        when metadata is unavailable, so units always get at least a climate
        entity.
        """
        return self.metadata.get(addr, {}).get("indoor_type", DEVICE_TYPE_INDOOR)

    def outdoor_parent(self, addr: str) -> str | None:
        """Return the outdoor unit that owns an indoor/ERV/EHS address.

        DMS addresses are ``system.channel.node``; every unit on a refrigerant
        circuit shares the ``system.channel`` prefix with its outdoor unit,
        whose node is ``00``. Indoor and outdoor addresses are separate
        namespaces, so an indoor unit at node ``00`` still belongs to the
        outdoor unit with the same address. Returns ``None`` when that outdoor
        unit is unknown.
        """
        parts = addr.split(".")
        if len(parts) != 3:
            return None
        parent = f"{parts[0]}.{parts[1]}.00"
        return parent if parent in self.outdoor_addrs else None

    def via_device_id(self, addr: str) -> str | None:
        """Return the registry id of the unit's outdoor device, if any.

        Nests indoor units, ERVs and the EHS under their condensing unit in the
        HA device tree. Setup registers every outdoor device before the
        platforms, so a known parent is always found.
        """
        parent = self.outdoor_parent(addr)
        if parent is None:
            return None
        return dr.async_get_device_id_by_identifier(
            self.hass,
            (DOMAIN, f"{self.entry.entry_id}_outdoor_{parent}"),
            config_entry_id=self.entry.entry_id,
        )

    async def async_load_metadata(self) -> None:
        """Load per-unit labels/models and outdoor addresses once at setup."""
        try:
            self.metadata = await self.client.async_get_indoor_metadata()
        except SamsungDMSError as err:
            _LOGGER.warning("Could not load Samsung DMS device names: %s", err)
            self.metadata = {}
        try:
            self.outdoor_addrs = await self.client.async_get_outdoor_addresses()
        except SamsungDMSError as err:
            _LOGGER.warning("Could not load Samsung DMS outdoor units: %s", err)
            self.outdoor_addrs = []

    async def _async_update_data(self) -> dict[str, dict[str, Any]]:
        """Fetch the latest monitoring snapshot, keyed by address."""
        try:
            units = await self.client.async_get_monitoring()
        except SamsungDMSAuthError as err:
            # The client already retried a re-login, so credentials are stale:
            # raise ConfigEntryAuthFailed to trigger Home Assistant's reauth flow.
            raise ConfigEntryAuthFailed(f"Authentication failed: {err}") from err
        except SamsungDMSError as err:
            raise UpdateFailed(f"Error communicating with DMS: {err}") from err

        await self._async_update_outdoor()

        return {
            unit["addr"]: self._apply_optimistic(unit["addr"], unit)
            for unit in units
            if unit.get("addr")
        }

    async def _async_update_outdoor(self) -> None:
        """Refresh outdoor cycle data and compute health (best-effort).

        Outdoor telemetry is auxiliary — a failure here must not fail the whole
        update, so it is logged and the previous snapshot is kept.
        """
        if not self.outdoor_addrs:
            return
        try:
            cycle = await self.client.async_get_cycle_monitoring(self.outdoor_addrs)
        except SamsungDMSError as err:
            _LOGGER.debug("Outdoor cycle poll failed: %s", err)
            return
        for addr, unit in cycle.items():
            health = assess_outdoor(unit)
            status, issues = self._debounce_health(addr, health)
            unit["health_status"] = status
            unit["health_issues"] = list(issues)
            unit["health_metrics"] = health.metrics
        self.outdoor = cycle

    def _debounce_health(
        self, addr: str, health: Any
    ) -> tuple[str, tuple[str, ...]]:
        """Smooth a raw health verdict with per-unit hysteresis.

        Raises to warning only after ``_HEALTH_RAISE_POLLS`` consecutive non-ok
        assessments and clears only after ``_HEALTH_CLEAR_POLLS`` consecutive ok
        ones, so a transient threshold crossing during VRF modulation does not
        flap the ``maintenance`` flag. ALERT conditions escalate immediately.
        """
        streak = self._health_streak.setdefault(
            addr, {"status": STATUS_OK, "bad": 0, "ok": 0, "issues": ()}
        )
        if health.status == STATUS_OK:
            streak["ok"] += 1
            streak["bad"] = 0
            if streak["status"] != STATUS_OK and streak["ok"] >= _HEALTH_CLEAR_POLLS:
                streak["status"] = STATUS_OK
                streak["issues"] = ()
        else:
            streak["bad"] += 1
            streak["ok"] = 0
            streak["issues"] = health.issues
            if health.status == STATUS_ALERT or streak["bad"] >= _HEALTH_RAISE_POLLS:
                streak["status"] = health.status
        issues = streak["issues"] if streak["status"] != STATUS_OK else ()
        return streak["status"], issues

    def _apply_optimistic(
        self, addr: str, unit: dict[str, Any]
    ) -> dict[str, Any]:
        """Overlay pending optimistic values, expiring confirmed/stale ones.

        The DMS lags a few seconds behind a control command, so a poll fired
        right after a write reports the *old* state. We keep the commanded
        value on top of each poll until the DMS reports the same value (the
        command took effect) or the guard times out (accept the DMS's truth).
        """
        overrides = self._optimistic.get(addr)
        if not overrides:
            return unit
        pending = {k: v for k, v in overrides.items() if str(unit.get(k)) != str(v)}
        if not pending or monotonic() >= self._optimistic_until.get(addr, 0.0):
            # Fully confirmed, or we've waited long enough — trust the DMS.
            self._optimistic.pop(addr, None)
            self._optimistic_until.pop(addr, None)
            return unit
        self._optimistic[addr] = pending
        return {**unit, **pending}

    async def async_send_control(
        self,
        addr: str,
        control_values: dict[str, str],
        optimistic: dict[str, Any] | None = None,
    ) -> None:
        """Send a control command and refresh state.

        ``optimistic`` (monitoring-key space) is shown immediately and held
        across polls until the DMS confirms it, so the UI reflects the change
        without waiting for the device to catch up.
        """
        await self._async_command(
            addr, partial(self.client.async_control, [addr], control_values), optimistic
        )

    async def async_set_mode_limit(self, addr: str, mode: str) -> None:
        """Limit the modes a unit may run in (``cool``/``heat``/``none``)."""
        await self._async_command(
            addr,
            partial(self.client.async_set_mode_restriction, [addr], mode),
            {"controlMode": mode},
        )

    async def _async_command(
        self,
        addr: str,
        send: Callable[[], Awaitable[None]],
        optimistic: dict[str, Any] | None,
    ) -> None:
        """Send a command with an optimistic overlay, then confirm by polling."""
        previous = self.data
        if optimistic and self.data and addr in self.data:
            self._optimistic[addr] = {**self._optimistic.get(addr, {}), **optimistic}
            self._optimistic_until[addr] = monotonic() + OPTIMISTIC_TTL_SECONDS
            patched = dict(self.data)
            patched[addr] = {**self.data[addr], **self._optimistic[addr]}
            self.async_set_updated_data(patched)

        try:
            await send()
        except SamsungDMSError as err:
            # Drop the optimistic guess: the DMS never received the command.
            if optimistic and previous is not None:
                self._optimistic.pop(addr, None)
                self._optimistic_until.pop(addr, None)
                self.async_set_updated_data(previous)
            raise _command_error(err) from err
        await self.async_request_refresh()

        # The DMS reflects a command a few seconds after it is issued. Poll
        # again shortly after so the confirmed value replaces the optimistic
        # guess quickly (and a silently-rejected command surfaces sooner),
        # rather than waiting for the next 30s scan.
        for delay in CONFIRM_REFRESH_DELAYS:
            async_call_later(self.hass, delay, self._async_confirm_refresh)

    async def _async_confirm_refresh(self, _now: Any) -> None:
        """Trigger a post-command confirmation poll (debouncer-coalesced)."""
        await self.async_request_refresh()

    async def async_set_use_limits(
        self, changes: dict[str, dict[str, str]]
    ) -> None:
        """Apply guest use-limit changes and refresh state."""
        try:
            async with self._use_limit_lock:
                await self.client.async_set_use_limits(changes)
        except SamsungDMSError as err:
            raise _command_error(err) from err
        await self.async_request_refresh()


def _command_error(err: SamsungDMSError) -> HomeAssistantError:
    """Wrap a DMS failure in a translated error for the HA frontend."""
    return HomeAssistantError(
        translation_domain=DOMAIN,
        translation_key="command_failed",
        translation_placeholders={"error": str(err)},
    )
