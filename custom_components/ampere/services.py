"""Services for the Ampère parcel tracker integration.

`ampere.track_parcel` / `ampere.untrack_parcel` let you add or remove a tracked
parcel without opening the integration options — so a Lovelace button can start
tracking a parcel straight from a dashboard. `ampere.update_contents` sets or
clears the text describing what is in a parcel, tracked or not.

A parcel can only be added by its tracking link, so that is what
`track_parcel` takes in the suite-wide `tracking_code` field.
"""

from __future__ import annotations

import aiohttp
from homeassistant.config_entries import SOURCE_REAUTH, ConfigEntry, ConfigEntryState
from homeassistant.core import HomeAssistant, ServiceCall
from homeassistant.exceptions import HomeAssistantError, ServiceValidationError
from homeassistant.helpers import config_validation as cv
import voluptuous as vol

from .api import AmpReApiError, AmpReAuthError
from .config_flow import async_link_parcel, is_tracking_link
from .const import (
    CONF_BARCODE,
    CONF_CONTENTS,
    CONF_PARCEL_TOKEN,
    CONF_PARCELS,
    CONF_TRACKING_CODE,
    CONF_TRACKING_LINK,
    DOMAIN,
)
from .contents import normalize_code

SERVICE_TRACK_PARCEL = "track_parcel"
SERVICE_UNTRACK_PARCEL = "untrack_parcel"
SERVICE_UPDATE_CONTENTS = "update_contents"

_TRACK_SCHEMA = vol.Schema(
    {
        vol.Required(CONF_TRACKING_CODE): cv.string,
        vol.Optional(CONF_CONTENTS): cv.string,
    }
)
_UNTRACK_SCHEMA = vol.Schema({vol.Required(CONF_TRACKING_CODE): cv.string})
_UPDATE_CONTENTS_SCHEMA = _TRACK_SCHEMA


def _loaded_entry(hass: HomeAssistant) -> ConfigEntry:
    """Return the Ampère hub, or raise when it is not set up and loaded."""
    for entry in hass.config_entries.async_entries(DOMAIN):
        if entry.state is ConfigEntryState.LOADED:
            return entry
    raise ServiceValidationError("Ampère is not set up")


def _matches(parcel: dict[str, str], value: str) -> bool:
    """Whether ``value`` is this parcel's link, barcode or parcel-token.

    The token counts because it is shown as the tracking code for as long as
    the carrier has not given the parcel a barcode.
    """
    if value == parcel[CONF_TRACKING_LINK]:
        return True
    return normalize_code(value) in {
        normalize_code(code)
        for code in (parcel.get(CONF_BARCODE), parcel[CONF_PARCEL_TOKEN])
        if code
    }


def _find(entry: ConfigEntry, value: str) -> dict[str, str] | None:
    """Return the tracked parcel ``value`` refers to, if any."""
    return next(
        (p for p in entry.data.get(CONF_PARCELS, []) if _matches(p, value)), None
    )


def _contents_code(parcel: dict[str, str]) -> str:
    """Return the code this parcel's contents are stored under."""
    return parcel.get(CONF_BARCODE) or parcel[CONF_PARCEL_TOKEN]


def _save_parcels(
    hass: HomeAssistant, entry: ConfigEntry, parcels: list[dict[str, str]]
) -> None:
    """Store the tracked parcels and hand them to the running coordinator.

    No reload: one parcel with a dead link would make the setup fail and take
    every other parcel, and these actions, down with it.
    """
    hass.config_entries.async_update_entry(
        entry, data={**entry.data, CONF_PARCELS: parcels}
    )
    entry.runtime_data.coordinator.async_sync_clients()


async def _async_refresh(hass: HomeAssistant, entry: ConfigEntry) -> bool:
    """Poll now; once every parcel answers, a pending reconnect prompt is moot."""
    coordinator = entry.runtime_data.coordinator
    await coordinator.async_refresh()
    if not coordinator.last_update_success:
        return False
    for flow in list(entry.async_get_active_flows(hass, {SOURCE_REAUTH})):
        hass.config_entries.flow.async_abort(flow["flow_id"])
    return True


def async_setup_services(hass: HomeAssistant) -> None:
    """Register the Ampère services (idempotent)."""
    if hass.services.has_service(DOMAIN, SERVICE_TRACK_PARCEL):
        return

    async def _track(call: ServiceCall) -> None:
        value = call.data[CONF_TRACKING_CODE].strip()
        entry = _loaded_entry(hass)
        coordinator = entry.runtime_data.coordinator
        tracked = _find(entry, value)
        if tracked is not None:
            # Already tracked: only a changed contents value does anything.
            if CONF_CONTENTS in call.data and coordinator.contents_store.async_set(
                _contents_code(tracked), call.data[CONF_CONTENTS]
            ):
                coordinator.async_reapply_contents()
            return

        if not is_tracking_link(value):
            raise ServiceValidationError(
                "Ampère needs the tracking link from the bol.com e-mail to track "
                "a new parcel"
            )
        try:
            linked = await async_link_parcel(hass, value)
        except AmpReAuthError as err:
            raise ServiceValidationError(
                "That is not a working Ampère tracking link; copy it again from "
                "the bol.com e-mail"
            ) from err
        except (AmpReApiError, aiohttp.ClientError, TimeoutError) as err:
            raise HomeAssistantError("Could not reach Ampère") from err

        # Read again: the hub may have changed during the exchange.
        entry = _loaded_entry(hass)
        coordinator = entry.runtime_data.coordinator
        tracked = _find(entry, value) or _find(entry, _contents_code(linked))
        if CONF_CONTENTS in call.data:
            coordinator.contents_store.async_set(
                _contents_code(linked), call.data[CONF_CONTENTS]
            )
        parcels = entry.data.get(CONF_PARCELS, [])
        if tracked is None:
            parcels = [*parcels, linked]
        else:
            # Another link to a tracked parcel: the stored one may be dead.
            parcels = [{**p, **linked} if p is tracked else p for p in parcels]
        _save_parcels(hass, entry, parcels)
        if not await _async_refresh(hass, entry):
            raise HomeAssistantError(
                "The parcel was saved, but Ampère could not be updated; it shows "
                "up after the next successful update"
            )

    async def _untrack(call: ServiceCall) -> None:
        value = call.data[CONF_TRACKING_CODE].strip()
        entry = _loaded_entry(hass)
        coordinator = entry.runtime_data.coordinator
        coordinator.contents_store.async_set(value, None)
        current = entry.data.get(CONF_PARCELS, [])
        removed = [p for p in current if _matches(p, value)]
        if not removed:
            return
        codes = {
            code
            for parcel in removed
            for code in (parcel.get(CONF_BARCODE), parcel[CONF_PARCEL_TOKEN])
            if code
        }
        for code in codes:
            coordinator.contents_store.async_set(code, None)
        _save_parcels(hass, entry, [p for p in current if p not in removed])
        coordinator.async_forget(codes)
        if not coordinator.last_update_success:
            # The removed parcel may be the one that made the updates fail.
            await _async_refresh(hass, entry)

    async def _update_contents(call: ServiceCall) -> None:
        tracking_code = normalize_code(call.data[CONF_TRACKING_CODE])
        if not tracking_code:
            raise ServiceValidationError("A tracking code is required")
        coordinator = _loaded_entry(hass).runtime_data.coordinator
        if coordinator.contents_store.async_set(
            tracking_code, call.data.get(CONF_CONTENTS)
        ):
            coordinator.async_reapply_contents()

    hass.services.async_register(
        DOMAIN, SERVICE_TRACK_PARCEL, _track, schema=_TRACK_SCHEMA
    )
    hass.services.async_register(
        DOMAIN, SERVICE_UNTRACK_PARCEL, _untrack, schema=_UNTRACK_SCHEMA
    )
    hass.services.async_register(
        DOMAIN,
        SERVICE_UPDATE_CONTENTS,
        _update_contents,
        schema=_UPDATE_CONTENTS_SCHEMA,
    )


def async_unload_services(hass: HomeAssistant) -> None:
    """Remove the Ampère services when the entry unloads."""
    for service in (
        SERVICE_TRACK_PARCEL,
        SERVICE_UNTRACK_PARCEL,
        SERVICE_UPDATE_CONTENTS,
    ):
        if hass.services.has_service(DOMAIN, service):
            hass.services.async_remove(DOMAIN, service)
