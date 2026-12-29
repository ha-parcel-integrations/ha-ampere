"""Tests for the track and untrack actions."""

import asyncio
from unittest.mock import AsyncMock, patch

import aiohttp
from homeassistant.config_entries import ConfigEntryState
from homeassistant.exceptions import HomeAssistantError, ServiceValidationError
import pytest
from pytest_homeassistant_custom_component.common import (
    MockConfigEntry,
    async_capture_events,
)

from custom_components.ampere.api import AmpReApiError, AmpReAuthError
from custom_components.ampere.const import CONF_PARCELS, CONF_TRACKING_LINK, DOMAIN

from .payloads import (
    BARCODE,
    COOKIE,
    PARCEL_TOKEN,
    TRACKING_LINK,
    out_for_delivery_sample,
    parcel_credential,
)

EXCHANGE = "custom_components.ampere.config_flow.async_exchange_tracking_link"
API_EXCHANGE = "custom_components.ampere.api.async_exchange_tracking_link"
FETCH = "custom_components.ampere.api.AmpReApiClient.async_get_parcels"
SECOND_TOKEN = "second-opaque-token"
SECOND_LINK = "https://link.bol.com/t/othermailtoken?notificationId=5678"
SECOND_BARCODE = "AMPBFSD00987654321"


@pytest.fixture
def barcodes():
    """The barcode the carrier shows per parcel-token."""
    return {PARCEL_TOKEN: BARCODE, SECOND_TOKEN: SECOND_BARCODE}


@pytest.fixture(autouse=True)
def carrier(barcodes):
    """Answer polls per parcel-token, and exchange any link to the second one."""

    async def _fetch(client):
        token = client.parcel_token
        if isinstance(barcodes[token], Exception):
            raise barcodes[token]
        return [out_for_delivery_sample(barcode=barcodes[token], parcel_token=token)]

    with (
        patch(FETCH, new=_fetch),
        patch(EXCHANGE, new=AsyncMock(return_value=(COOKIE, SECOND_TOKEN))) as exchange,
    ):
        yield exchange


async def _setup(hass, parcels=None) -> MockConfigEntry:
    entry = MockConfigEntry(
        domain=DOMAIN,
        title="Ampère",
        data={CONF_PARCELS: [parcel_credential()] if parcels is None else parcels},
    )
    entry.add_to_hass(hass)
    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()
    return entry


async def _call(hass, service: str, code: str, **data) -> None:
    await hass.services.async_call(
        DOMAIN, service, {"tracking_code": code, **data}, blocking=True
    )
    await hass.async_block_till_done()


def _contents(entry) -> dict[str, str | None]:
    return {p["barcode"]: p["contents"] for p in entry.runtime_data.coordinator.data}


async def test_track_adds_a_parcel_by_its_link(hass):
    entry = await _setup(hass, [])

    await _call(hass, "track_parcel", f" {SECOND_LINK} ")

    assert [p[CONF_TRACKING_LINK] for p in entry.data[CONF_PARCELS]] == [SECOND_LINK]
    assert _contents(entry) == {SECOND_BARCODE: None}


async def test_track_with_contents_fires_registered_without_a_reload(hass):
    entry = await _setup(hass)
    coordinator = entry.runtime_data.coordinator
    events = async_capture_events(hass, f"{DOMAIN}_parcel_registered")

    await _call(hass, "track_parcel", SECOND_LINK, contents="Running shoes")

    assert _contents(entry) == {BARCODE: None, SECOND_BARCODE: "Running shoes"}
    assert [event.data["barcode"] for event in events] == [SECOND_BARCODE]
    assert entry.runtime_data.coordinator is coordinator


async def test_track_keeps_contents_for_a_parcel_without_a_barcode(hass, barcodes):
    barcodes[SECOND_TOKEN] = None
    entry = await _setup(hass, [])
    await _call(hass, "track_parcel", SECOND_LINK, contents="Running shoes")
    assert _contents(entry) == {SECOND_TOKEN: "Running shoes"}

    barcodes[SECOND_TOKEN] = SECOND_BARCODE
    await entry.runtime_data.coordinator.async_refresh()
    assert _contents(entry) == {SECOND_BARCODE: "Running shoes"}


@pytest.mark.parametrize("code", [TRACKING_LINK, BARCODE.lower()])
async def test_track_again_only_changes_the_contents(hass, carrier, code):
    entry = await _setup(hass)

    await _call(hass, "track_parcel", code, contents="Running shoes")
    assert _contents(entry) == {BARCODE: "Running shoes"}
    await _call(hass, "track_parcel", code)
    assert _contents(entry) == {BARCODE: "Running shoes"}

    assert len(entry.data[CONF_PARCELS]) == 1
    carrier.assert_not_called()


async def test_a_fresh_link_replaces_the_dead_one_of_a_tracked_parcel(hass, barcodes):
    entry = await _setup(hass)
    coordinator = entry.runtime_data.coordinator
    barcodes[PARCEL_TOKEN] = AmpReAuthError("dead")
    with patch(API_EXCHANGE, new=AsyncMock(side_effect=AmpReAuthError("dead"))):
        await coordinator.async_refresh()
        await hass.async_block_till_done()
    assert not coordinator.last_update_success
    assert len(hass.config_entries.flow.async_progress()) == 1
    barcodes[SECOND_TOKEN] = BARCODE

    await _call(hass, "track_parcel", SECOND_LINK, contents="Running shoes")

    assert [p[CONF_TRACKING_LINK] for p in entry.data[CONF_PARCELS]] == [SECOND_LINK]
    assert coordinator.last_update_success
    assert _contents(entry) == {BARCODE: "Running shoes"}
    assert hass.config_entries.flow.async_progress() == []


async def test_a_dead_parcel_does_not_take_the_hub_down(hass, barcodes):
    entry = await _setup(hass)
    barcodes[PARCEL_TOKEN] = AmpReAuthError("dead")
    with patch(API_EXCHANGE, new=AsyncMock(side_effect=AmpReAuthError("dead"))):
        with pytest.raises(HomeAssistantError, match="was saved"):
            await _call(hass, "track_parcel", SECOND_LINK)
        await hass.async_block_till_done()
    assert entry.state is ConfigEntryState.LOADED
    assert len(entry.data[CONF_PARCELS]) == 2

    await _call(hass, "untrack_parcel", BARCODE)

    assert entry.runtime_data.coordinator.last_update_success
    assert _contents(entry) == {SECOND_BARCODE: None}


async def test_a_duplicate_is_merged_once_its_barcode_is_known(hass, barcodes):
    barcodes[SECOND_TOKEN] = None
    entry = await _setup(hass)
    await _call(hass, "track_parcel", SECOND_LINK, contents="Running shoes")
    assert len(entry.data[CONF_PARCELS]) == 2

    barcodes[SECOND_TOKEN] = BARCODE
    await entry.runtime_data.coordinator.async_refresh()

    assert [p[CONF_TRACKING_LINK] for p in entry.data[CONF_PARCELS]] == [TRACKING_LINK]
    assert len(entry.runtime_data.coordinator.data) == 1
    assert _contents(entry) == {BARCODE: "Running shoes"}


async def test_a_poll_under_way_does_not_bring_a_removed_parcel_back(hass):
    entry = await _setup(hass)
    coordinator = entry.runtime_data.coordinator
    started, finish = asyncio.Event(), asyncio.Event()

    async def _slow(_client):
        started.set()
        await finish.wait()
        return [out_for_delivery_sample()]

    with patch(FETCH, new=_slow):
        poll = hass.async_create_task(coordinator.async_refresh())
        await started.wait()
        await hass.services.async_call(
            DOMAIN, "untrack_parcel", {"tracking_code": BARCODE}, blocking=True
        )
        finish.set()
        await poll

    assert coordinator.data == []


async def test_track_needs_a_link_for_a_new_parcel(hass, carrier):
    entry = await _setup(hass, [])
    with pytest.raises(ServiceValidationError, match="tracking link"):
        await _call(hass, "track_parcel", BARCODE)
    assert entry.data[CONF_PARCELS] == []
    carrier.assert_not_called()


@pytest.mark.parametrize(
    ("error", "raised"),
    [
        (AmpReAuthError("HTTP 404"), ServiceValidationError),
        (AmpReApiError("HTTP 500"), HomeAssistantError),
        (aiohttp.ClientError(), HomeAssistantError),
        (TimeoutError(), HomeAssistantError),
    ],
)
async def test_track_reports_a_failed_exchange(hass, carrier, error, raised):
    entry = await _setup(hass, [])
    carrier.side_effect = error
    with pytest.raises(raised) as caught:
        await _call(hass, "track_parcel", SECOND_LINK)
    assert type(caught.value) is raised
    assert entry.data[CONF_PARCELS] == []


async def test_two_parcels_tracked_at_once_are_both_kept(hass, carrier):
    entry = await _setup(hass, [])
    tokens = {TRACKING_LINK: PARCEL_TOKEN, SECOND_LINK: SECOND_TOKEN}

    async def _exchange(_session, link):
        await asyncio.sleep(0)
        return COOKIE, tokens[link]

    carrier.side_effect = _exchange
    await asyncio.gather(*(_call(hass, "track_parcel", link) for link in tokens))

    assert _contents(entry) == {BARCODE: None, SECOND_BARCODE: None}


@pytest.mark.parametrize("code", [TRACKING_LINK, f" {BARCODE.lower()} ", PARCEL_TOKEN])
async def test_untrack_removes_the_parcel_and_its_contents(hass, code):
    entry = await _setup(hass)
    await _call(hass, "update_contents", BARCODE, contents="Running shoes")

    await _call(hass, "untrack_parcel", code)

    assert entry.data[CONF_PARCELS] == []
    coordinator = entry.runtime_data.coordinator
    assert coordinator.data == []
    assert coordinator.contents_store.get(BARCODE) is None


async def test_untrack_an_unknown_code_changes_nothing(hass):
    entry = await _setup(hass)
    coordinator = entry.runtime_data.coordinator

    await _call(hass, "untrack_parcel", SECOND_BARCODE)

    assert len(entry.data[CONF_PARCELS]) == 1
    assert entry.runtime_data.coordinator is coordinator


async def test_the_actions_go_when_the_entry_unloads(hass):
    entry = await _setup(hass)
    assert await hass.config_entries.async_unload(entry.entry_id)
    assert hass.services.async_services_for_domain(DOMAIN) == {}
