"""Coordinator for the Ampère parcel tracker integration.

Fetching and event firing only — the parcel mapping lives in :mod:`.parcels`,
shared verbatim with the account-less variant.
"""

from __future__ import annotations

import asyncio
from datetime import UTC, datetime, timedelta
import hashlib
import logging

import aiohttp
from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant, callback
from homeassistant.exceptions import ConfigEntryAuthFailed
from homeassistant.helpers import device_registry as dr
from homeassistant.helpers.aiohttp_client import async_get_clientsession
from homeassistant.helpers.update_coordinator import DataUpdateCoordinator
from homeassistant.util import dt as dt_util

from .api import AmpReApiClient, AmpReApiError, AmpReAuthError
from .const import (
    CONF_BARCODE,
    CONF_COOKIE,
    CONF_INCLUDE_HISTORY,
    CONF_PARCEL_TOKEN,
    CONF_PARCELS,
    CONF_TRACKING_LINK,
    DEFAULT_INCLUDE_HISTORY,
    DOMAIN,
    HOT_INTERVAL_MINUTES,
    HOT_LOOKAHEAD_HOURS,
    MID_INTERVAL_MINUTES,
    QUIET_WINDOW_END_HOUR,
    QUIET_WINDOW_START_HOUR,
    STAGGER_MINUTES,
    ParcelStatus,
)
from .contents import ContentsStore
from .parcels import apply_delivered_filter, normalize_parcel, sort_parcels_by_ts

_LOGGER = logging.getLogger(__name__)


def _stagger_minutes(entry_id: str) -> int:
    """Deterministic per-install offset, stable across restarts."""
    digest = hashlib.sha256(entry_id.encode()).hexdigest()
    return int(digest, 16) % STAGGER_MINUTES


def _in_quiet_window(moment: datetime) -> bool:
    """Whether ``moment`` (local time) falls in the no-polling window."""
    return QUIET_WINDOW_START_HOUR <= moment.hour < QUIET_WINDOW_END_HOUR


def _next_anchor(now: datetime) -> datetime:
    """Return the next of the two daily anchors (00:00 / 06:00 local)."""
    six_today = now.replace(
        hour=QUIET_WINDOW_END_HOUR, minute=0, second=0, microsecond=0
    )
    if now < six_today:
        return six_today
    return (now + timedelta(days=1)).replace(
        hour=QUIET_WINDOW_START_HOUR, minute=0, second=0, microsecond=0
    )


def _hottest_tier_minutes(active_parcels: list[dict], now: datetime) -> int | None:
    """Tier for the barcode-based model.

    ``None`` means "stop polling entirely" — nothing is tracked, or every
    tracked parcel is already delivered (already filtered out of
    ``active_parcels`` by the caller).
    """
    if not active_parcels:
        return None

    for parcel in active_parcels:
        if parcel["status"] != ParcelStatus.OUT_FOR_DELIVERY:
            continue
        planned_from = parcel.get("planned_from")
        if not planned_from:
            return HOT_INTERVAL_MINUTES
        planned_dt = dt_util.parse_datetime(planned_from)
        if planned_dt is None:
            return HOT_INTERVAL_MINUTES
        if dt_util.as_utc(now) >= dt_util.as_utc(planned_dt) - timedelta(
            hours=HOT_LOOKAHEAD_HOURS
        ):
            return HOT_INTERVAL_MINUTES

    return MID_INTERVAL_MINUTES


# Home Assistant floors the loop time when it schedules a refresh, so a poll
# aimed exactly at an anchor can fire up to a second early, land just outside
# the quiet window and reschedule itself for the same anchor in a tight loop.
_ANCHOR_SLACK = timedelta(seconds=2)


def _next_update_interval(
    now: datetime, tier_minutes: int | None, entry_id: str
) -> timedelta | None:
    """Turn a tier into the coordinator's next ``update_interval``.

    ``None`` fully suspends scheduling (``DataUpdateCoordinator`` honours
    this natively). Otherwise, clamp the naive next-due time forward to the
    next anchor whenever it would land inside the quiet window — including
    when ``now`` itself is already inside it (an anchor poll computing its
    own follow-up).
    """
    if tier_minutes is None:
        return None

    if _in_quiet_window(now):
        return _next_anchor(now) - now + _ANCHOR_SLACK

    stagger = timedelta(minutes=_stagger_minutes(entry_id))
    candidate = now + timedelta(minutes=tier_minutes) + stagger
    if _in_quiet_window(candidate):
        return _next_anchor(now) - now + _ANCHOR_SLACK
    return candidate - now


class AmpReCoordinator(DataUpdateCoordinator[list[dict]]):
    """Polls every tracked parcel's session and publishes the canonical lists.

    ``coordinator.data`` is the active (not-yet-delivered) parcels,
    ``self.delivered`` the rest. One hub can hold several parcels — each its
    own already-exchanged :class:`AmpReApiClient` (own cookie, own
    parcel-token) — since Ampère has no shared account credential to fetch a
    real inbox with. See ``api.py``'s module docstring.
    """

    config_entry: ConfigEntry

    def __init__(
        self,
        hass: HomeAssistant,
        clients: list[AmpReApiClient],
        entry: ConfigEntry,
    ) -> None:
        """Initialise the coordinator."""
        super().__init__(
            hass,
            _LOGGER,
            # Passing config_entry makes self.config_entry available on the
            # base class, which every helper below relies on.
            config_entry=entry,
            name=DOMAIN,
            # Recomputed at the end of every refresh — start with the hot
            # cadence so the very first poll, right after setup, happens
            # promptly regardless of what it finds.
            update_interval=timedelta(minutes=HOT_INTERVAL_MINUTES),
        )
        self._clients = clients
        # A poll that started before the tracked parcels changed must not
        # publish its result after the poll that was started for that change.
        self._poll_lock = asyncio.Lock()
        self.contents_store = ContentsStore(hass, entry.entry_id)
        self.delivered: list[dict] = []
        # parcel_token -> last successful raw payload, so a delivered parcel
        # skipped from the fetch (below) still has something to normalize.
        self._raw_cache: dict[str, dict] = {}
        # Parcel tokens confirmed delivered on a prior refresh — excluded
        # from the fetch this cycle since a delivered parcel's payload can
        # never change again. Keyed on the client's current parcel_token
        # (not the barcode, which may be unset). Lives for the integration's
        # lifetime (resets on restart).
        self._delivered_codes: set[str] = set()
        # barcode -> last seen ParcelStatus / (planned_from, planned_to).
        # ``None`` on the first refresh so events are suppressed for parcels
        # that already existed when the integration started — otherwise every
        # restart would flood users with "registered" notifications.
        self._known_state: dict[str, ParcelStatus] | None = None
        self._known_delivery_times: dict[str, tuple[str | None, str | None]] | None = (
            None
        )
        # Cached device id, attached to every fired event so device-trigger
        # automations can filter to this account's device.
        self._cached_device_id: str | None = None
        # Timestamp of the last successful poll (diagnostic sensor).
        self.last_success_time: datetime | None = None
        # Set right before raising ConfigEntryAuthFailed below — the reauth
        # flow reads this (via entry.runtime_data.coordinator) to target the
        # one parcel that actually needs a fresh link, without re-testing
        # every session itself. Best-effort: unset if the very first refresh
        # (before entry.runtime_data exists) is what failed — the reauth
        # flow falls back to asking in that case. See AGENTS.md.
        self.failed_parcel_token: str | None = None
        # Tier last computed by _hottest_tier_minutes — surfaced in
        # diagnostics. None before the first refresh, and whenever polling is
        # fully suspended (nothing tracked, or everything delivered).
        self._current_tier_minutes: int | None = None

    def _carry_contents(self, token: str, barcode: str) -> None:
        """Move a text saved before the parcel had a barcode onto the barcode."""
        carried = self.contents_store.get(token)
        if carried is not None:
            if self.contents_store.get(barcode) is None:
                self.contents_store.async_set(barcode, carried)
            self.contents_store.async_set(token, None)

    def _apply_contents(self, parcel: dict) -> dict:
        """Put the user's own contents text over the carrier's, when there is one."""
        barcode = parcel.get("barcode")
        token = (parcel.get("raw") or {}).get("parcel_token")
        if barcode and token and barcode != token:
            self._carry_contents(token, barcode)
        user_value = self.contents_store.get(barcode) if barcode else None
        if user_value is not None:
            parcel["contents"] = user_value
        return parcel

    @callback
    def async_reapply_contents(self) -> None:
        """Show a changed contents value without polling the carrier again.

        Publishes new dicts: Home Assistant's current states hold the old ones,
        so changing those in place would look like no change at all.
        """

        def reapplied(parcels: list[dict]) -> list[dict]:
            return [
                self._apply_contents({**parcel, "contents": None}) for parcel in parcels
            ]

        self.data = reapplied(self.data or [])
        self.delivered = reapplied(self.delivered)
        self.async_update_listeners()

    @callback
    def async_sync_clients(self) -> None:
        """Match the running clients to the parcels stored on the entry.

        Changes the list in place, because the entry's runtime data holds the
        same one, and keeps the client of a parcel that is still tracked.
        """
        by_token = {client.parcel_token: client for client in self._clients}
        session = async_get_clientsession(self.hass)
        self._clients[:] = [
            by_token.get(parcel[CONF_PARCEL_TOKEN])
            or AmpReApiClient(
                parcel[CONF_COOKIE],
                parcel[CONF_PARCEL_TOKEN],
                parcel[CONF_TRACKING_LINK],
                session,
            )
            for parcel in self.config_entry.data.get(CONF_PARCELS, [])
        ]

    @callback
    def async_forget(self, codes: set[str]) -> None:
        """Drop parcels from the published lists, by barcode or parcel-token."""

        def kept(parcels: list[dict]) -> list[dict]:
            return [
                parcel
                for parcel in parcels
                if parcel["barcode"] not in codes
                and parcel["raw"].get("parcel_token") not in codes
            ]

        self.data = kept(self.data or [])
        self.delivered = kept(self.delivered)
        for code in codes:
            (self._known_state or {}).pop(code, None)
            (self._known_delivery_times or {}).pop(code, None)
        self.async_update_listeners()

    @property
    def current_tier_minutes(self) -> int | None:
        """Tier minutes computed on the last refresh (diagnostics only)."""
        return self._current_tier_minutes

    @property
    def delivered_codes(self) -> set[str]:
        """Parcel tokens currently skipped from the fetch (diagnostics only)."""
        return self._delivered_codes

    def _device_id(self) -> str | None:
        """Resolve (and cache) this entry's device id for event payloads."""
        if self._cached_device_id is not None:
            return self._cached_device_id
        registry = dr.async_get(self.hass)
        device = next(
            iter(
                dr.async_entries_for_config_entry(registry, self.config_entry.entry_id)
            ),
            None,
        )
        if device is not None:
            self._cached_device_id = device.id
        return self._cached_device_id

    @property
    def _include_history(self) -> bool:
        """Whether the opt-in per-parcel history option is enabled."""
        return bool(
            self.config_entry.options.get(CONF_INCLUDE_HISTORY, DEFAULT_INCLUDE_HISTORY)
        )

    def _cache_barcodes(self, raws: list[dict]) -> None:
        """Persist each parcel's real tracking code onto its CONF_PARCELS entry.

        Only a genuine ``raw["barcode"]`` counts — never the parcel-token
        fallback :func:`.parcels.normalize_parcel` substitutes when the
        scrape comes up empty, since caching that would defeat the point:
        this cache exists so config_flow.py's ``_label_for`` can show the
        carrier's own code even with no live coordinator data (e.g. mid
        auth-failure, exactly when a user is most likely to open the
        remove-parcel picker), which the parcel-token fallback already
        covers on its own.

        A barcode that turns up on two items is one parcel added twice, whose
        barcode was not readable at the time. Only one is kept, by preference
        one that answered this poll.
        """
        parcels = [dict(item) for item in self.config_entry.data.get(CONF_PARCELS, [])]
        changed = False
        for raw in raws:
            barcode = raw.get("barcode")
            token = raw.get("parcel_token")
            if not barcode or not token:
                continue
            for item in parcels:
                if (
                    item.get(CONF_PARCEL_TOKEN) == token
                    and item.get(CONF_BARCODE) != barcode
                ):
                    item[CONF_BARCODE] = barcode
                    changed = True

        answered = {raw.get("parcel_token") for raw in raws}
        by_barcode: dict[str, dict] = {}
        for item in parcels:
            if not (barcode := item.get(CONF_BARCODE)):
                continue
            kept = by_barcode.setdefault(barcode, item)
            if (
                kept[CONF_PARCEL_TOKEN] not in answered
                and item[CONF_PARCEL_TOKEN] in answered
            ):
                by_barcode[barcode] = item
        unique = []
        for item in parcels:
            barcode = item.get(CONF_BARCODE)
            if barcode and by_barcode[barcode] is not item:
                self._carry_contents(item[CONF_PARCEL_TOKEN], barcode)
            else:
                unique.append(item)

        if changed or len(unique) != len(parcels):
            self.hass.config_entries.async_update_entry(
                self.config_entry,
                data={**self.config_entry.data, CONF_PARCELS: unique},
            )
        if len(unique) != len(parcels):
            self.async_sync_clients()

    async def _async_recover_client(self, client: AmpReApiClient) -> bool:
        """Try to silently heal one client whose session just died.

        Re-exchanges the client's own stored tracking link in place
        (:meth:`AmpReApiClient.async_reexchange` — confirmed safely
        reusable, see api.py) and, on success, moves the matching
        ``CONF_PARCELS`` entry from its old parcel-token onto the fresh
        cookie/token pair — the same update ``config_flow.py``'s
        ``reauth_confirm`` makes, just applied automatically instead of
        behind a confirmed form submit. Returns whether recovery succeeded;
        the caller still has to retry the actual parcel fetch itself.
        """
        old_token = client.parcel_token
        try:
            await client.async_reexchange()
        except (AmpReAuthError, AmpReApiError, aiohttp.ClientError):
            return False

        parcels = [dict(item) for item in self.config_entry.data.get(CONF_PARCELS, [])]
        for item in parcels:
            if item.get(CONF_PARCEL_TOKEN) == old_token:
                item[CONF_COOKIE] = client.cookie
                item[CONF_PARCEL_TOKEN] = client.parcel_token
        self.hass.config_entries.async_update_entry(
            self.config_entry, data={**self.config_entry.data, CONF_PARCELS: parcels}
        )
        _LOGGER.info(
            "Ampère: a tracked parcel's session had expired — reconnected "
            "automatically using its saved tracking link"
        )
        return True

    async def _async_update_data(self) -> list[dict]:
        try:
            async with self._poll_lock:
                return await self._async_poll()
        except Exception:
            # The base class keeps the last interval after a failure, which
            # after an overnight poll is the whole quiet window.
            now = dt_util.now()
            tier = _hottest_tier_minutes(self.data or [], now)
            self.update_interval = _next_update_interval(
                now,
                tier if tier is not None else MID_INTERVAL_MINUTES,
                self.config_entry.entry_id,
            )
            raise

    async def _async_poll(self) -> list[dict]:
        """Fetch every tracked parcel's session and split active vs delivered.

        ``aiohttp.ClientError`` and ``AmpReApiError`` are deliberately not
        caught — ``DataUpdateCoordinator`` turns them into a failed
        update and the wrapper above reschedules it. An expired *session* is recoverable on its own: the
        client's stored tracking link is confirmed safely reusable (see
        ``AmpReApiClient.async_reexchange``), so a dying cookie is silently
        re-exchanged and retried once via :meth:`_async_recover_client`
        before this ever surfaces as an auth failure — a user should not
        have to click through a reauth prompt just to replay a link this
        integration already has saved. Only when that re-exchange itself
        fails (the *link*, not just the session, is dead) does the client
        actually count as failing — and even then, one dead parcel must not
        blank out every other still-working one's data: every client is
        tried, and only once all of them have run does a lone unrecoverable
        failure turn into ``ConfigEntryAuthFailed`` (which discards this
        cycle's result entirely, per ``DataUpdateCoordinator``'s own
        contract — the *previous* cycle's data for every parcel, including
        the still-good ones, stays visible and un-stale until reauth fixes
        the broken one).
        """
        # A delivered parcel's payload can never change again, so its session
        # is skipped from the fetch this cycle — not from ``self._clients``,
        # which stays untouched until the user removes it by hand.
        tracked_tokens = {client.parcel_token for client in self._clients}
        self._raw_cache = {
            token: raw
            for token, raw in self._raw_cache.items()
            if token in tracked_tokens
        }
        self._delivered_codes &= tracked_tokens
        clients_to_fetch = [
            client
            for client in self._clients
            if client.parcel_token not in self._delivered_codes
        ]

        answers: list[tuple[AmpReApiClient, dict]] = []
        failing_tokens: list[str] = []
        last_auth_error: AmpReAuthError | None = None
        for client in clients_to_fetch:
            try:
                fetched = await client.async_get_parcels()
                for raw in fetched:
                    self._raw_cache[raw.get("parcel_token") or client.parcel_token] = (
                        raw
                    )
                answers.extend((client, raw) for raw in fetched)
                continue
            except AmpReAuthError as err:
                # `as err` unbinds at the end of this except block (PEP
                # 3110) — stash it in a plain variable so it survives past
                # the recovery attempt below.
                auth_error = err

            old_token = client.parcel_token
            if await self._async_recover_client(client):
                try:
                    fetched = await client.async_get_parcels()
                    for raw in fetched:
                        self._raw_cache[
                            raw.get("parcel_token") or client.parcel_token
                        ] = raw
                    answers.extend((client, raw) for raw in fetched)
                    continue
                except AmpReAuthError as err:
                    # entry.data was already updated onto the new token by
                    # _async_recover_client, so that's what a subsequent
                    # reauth flow must target — not the now-stale old one.
                    failing_tokens.append(client.parcel_token)
                    last_auth_error = err
                    continue

            failing_tokens.append(old_token)
            last_auth_error = auth_error

        # Cache every parcel that *did* answer, even if another one failed —
        # a partial failure must not stall barcode caching for the parcels
        # that are still fine, since the picker (config_flow.py's
        # _label_for) is most likely to be opened during exactly this kind
        # of failure.
        self._cache_barcodes([raw for _, raw in answers])

        # Parcels can be removed during the fetch, by the user or as a
        # duplicate just now; those must not come back or fail the poll.
        raws = [raw for client, raw in answers if client in self._clients]
        tracked_tokens = {client.parcel_token for client in self._clients}
        self._delivered_codes &= tracked_tokens
        failing_tokens = [token for token in failing_tokens if token in tracked_tokens]

        if failing_tokens:
            # Only the first is targeted — HA allows one reauth flow per
            # entry at a time anyway, so a second simultaneous failure just
            # surfaces its own reauth prompt on the very next poll after the
            # first is fixed and the entry reloads.
            self.failed_parcel_token = failing_tokens[0]
            if len(failing_tokens) > 1:
                _LOGGER.warning(
                    "Ampère: %d tracked parcels' sessions expired at once — "
                    "reconnect them one at a time via reauth",
                    len(failing_tokens),
                )
            raise ConfigEntryAuthFailed(
                "Ampère session expired for one or more tracked parcels"
            ) from last_auth_error

        # Parcels skipped from the fetch above (already confirmed delivered)
        # — re-add their cached payload so the delivered sensor keeps its
        # data until the retention filter drops it.
        for token in self._delivered_codes:
            cached = self._raw_cache.get(token)
            if cached is not None:
                raws.append(cached)

        include_history = self._include_history
        normalized = [
            self._apply_contents(normalize_parcel(raw, include_history=include_history))
            for raw in raws
        ]
        active = [parcel for parcel in normalized if not parcel["delivered"]]
        delivered = [parcel for parcel in normalized if parcel["delivered"]]
        # Rebuilt fresh from this cycle's data — a parcel whose payload just
        # flipped to delivered is skipped starting next cycle; one that
        # somehow un-delivers (should not happen, but the fetch list must
        # never permanently drop a token) rejoins it automatically.
        self._delivered_codes = {
            token
            for token, parcel in zip(
                (raw.get("parcel_token") for raw in raws), normalized, strict=True
            )
            if parcel["delivered"] and token
        }

        delivered_sorted = sort_parcels_by_ts(
            delivered, "delivered_at", descending=True
        )
        self.delivered = apply_delivered_filter(delivered_sorted, self.config_entry)
        normalized_active = sort_parcels_by_ts(active, "planned_from")

        # Events and remembered state cover every parcel; the retention option
        # only limits what the delivered sensor shows.
        incoming = normalized_active + delivered_sorted
        self._fire_change_events(incoming)
        self._known_state = {
            parcel["barcode"]: parcel["status"]
            for parcel in incoming
            if parcel.get("barcode")
        }
        self._known_delivery_times = {
            parcel["barcode"]: (parcel.get("planned_from"), parcel.get("planned_to"))
            for parcel in incoming
            if parcel.get("barcode")
        }

        self.last_success_time = datetime.now(UTC)

        now = dt_util.now()
        self._current_tier_minutes = _hottest_tier_minutes(normalized_active, now)
        self.update_interval = _next_update_interval(
            now, self._current_tier_minutes, self.config_entry.entry_id
        )

        return normalized_active

    def _fire_change_events(self, parcels: list[dict]) -> None:
        """Fire registered / status-changed / delivered / delivery-time events.

        Silent on the very first refresh — we cannot know which parcels are
        genuinely new versus already present before HA started.

        The event contract, identical across the suite:

        * every payload is the full normalised parcel plus ``device_id``;
        * the hop **to** ``delivered`` fires only ``_parcel_delivered``, never
          also ``_parcel_status_changed``;
        * a barcode first seen already-delivered fires nothing;
        * ``registered`` only fires for a new, not-yet-delivered barcode;
        * an ETA going ``value → null`` is intentionally silent — the carrier
          just lost the window, which is not worth waking someone up for.
        """
        if self._known_state is None:
            return

        known_times = self._known_delivery_times or {}
        device_id = self._device_id()

        for parcel in parcels:
            barcode = parcel.get("barcode")
            if not barcode:
                continue
            new_status = parcel["status"]
            if barcode not in self._known_state:
                if new_status != ParcelStatus.DELIVERED:
                    self.hass.bus.async_fire(
                        f"{DOMAIN}_parcel_registered",
                        {**parcel, "device_id": device_id},
                    )
                continue

            if self._known_state[barcode] != new_status:
                if new_status == ParcelStatus.DELIVERED:
                    self.hass.bus.async_fire(
                        f"{DOMAIN}_parcel_delivered",
                        {**parcel, "device_id": device_id},
                    )
                else:
                    self.hass.bus.async_fire(
                        f"{DOMAIN}_parcel_status_changed",
                        {
                            **parcel,
                            "device_id": device_id,
                            "old_status": self._known_state[barcode],
                            "new_status": new_status,
                        },
                    )

            old_from, old_to = known_times.get(barcode, (None, None))
            new_from = parcel.get("planned_from")
            new_to = parcel.get("planned_to")
            from_changed = new_from is not None and new_from != old_from
            to_changed = new_to is not None and new_to != old_to
            if from_changed or to_changed:
                self.hass.bus.async_fire(
                    f"{DOMAIN}_parcel_delivery_time_changed",
                    {
                        **parcel,
                        "device_id": device_id,
                        "old_planned_from": old_from,
                        "new_planned_from": new_from,
                        "old_planned_to": old_to,
                        "new_planned_to": new_to,
                    },
                )
