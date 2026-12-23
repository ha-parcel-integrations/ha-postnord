"""Coordinator for the account inbox source.

Exposes the same surface as the tracking coordinator — ``data`` is the active
incoming parcels, ``delivered`` the retained delivered ones — so the sensor,
calendar and diagnostics platforms need no source switch. Parcels the account
sent live apart in ``outgoing_active`` / ``outgoing_delivered``.
"""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
import logging

from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant, callback
from homeassistant.exceptions import ConfigEntryAuthFailed
from homeassistant.helpers import device_registry as dr
from homeassistant.helpers.update_coordinator import DataUpdateCoordinator, UpdateFailed

from ..const import (
    CONF_INCLUDE_HISTORY,
    DEFAULT_INCLUDE_HISTORY,
    DOMAIN,
    MID_INTERVAL_MINUTES,
    ParcelStatus,
)
from ..contents import ContentsStore, normalize_code
from ..events import (
    fire_incoming_change_events,
    fire_outgoing_change_events,
    snapshot_delivery_times,
    snapshot_states,
)
from ..status import NEW_ISSUE_URL
from ..tracking.parcels import apply_delivered_filter, sort_parcels_by_ts
from .client import (
    PostNordAccountApiError,
    PostNordAccountClient,
    PostNordAccountCompatibilityError,
    PostNordAccountReauthRequired,
)
from .parcels import is_archived, is_outgoing, normalize_account_parcel

_LOGGER = logging.getLogger(__name__)

_compatibility_warned = False


def _warn_compatibility() -> None:
    """Warn once when PostNord stops accepting the app's gateway key."""
    global _compatibility_warned  # noqa: PLW0603 - one-shot flag, reset by tests
    if _compatibility_warned:
        return
    _compatibility_warned = True
    _LOGGER.warning(
        "PostNord refused a freshly renewed account token, which means the "
        "app key this integration uses was changed. Logging in again will not "
        "fix it — please report it at %s",
        NEW_ISSUE_URL,
    )


class PostNordAccountCoordinator(DataUpdateCoordinator[list[dict]]):
    """Refresh the whole account inbox; accounts never suspend polling."""

    config_entry: ConfigEntry

    def __init__(
        self, hass: HomeAssistant, client: PostNordAccountClient, entry: ConfigEntry
    ) -> None:
        """Initialise a continuously-polled account inbox coordinator."""
        super().__init__(
            hass,
            _LOGGER,
            config_entry=entry,
            name=f"{DOMAIN} account",
            update_interval=timedelta(minutes=MID_INTERVAL_MINUTES),
        )
        self._client = client
        self.contents_store = ContentsStore(hass, entry.entry_id)
        # Every code this entry lists, outgoing and delivered ones included:
        # update_contents asks which entry a code belongs to.
        self.known_codes: frozenset[str] = frozenset()
        self.delivered: list[dict] = []
        self.outgoing_active: list[dict] = []
        self.outgoing_delivered: list[dict] = []
        # id(parcel) -> the barcode its contents are stored under, rebuilt every poll.
        self._parcel_codes: dict[int, str] = {}
        # None on the first update deliberately suppresses historical events.
        self._known_state: dict[str, ParcelStatus] | None = None
        self._known_delivery_times: dict[str, tuple[str | None, str | None]] | None = (
            None
        )
        self._known_outgoing_state: dict[str, ParcelStatus] | None = None
        self._cached_device_id: str | None = None
        # The inbox is one batched call, so no parcel is ever skipped.
        self._delivered_codes: set[str] = set()
        self.last_success_time: datetime | None = None
        self.current_tier_minutes: int | None = MID_INTERVAL_MINUTES

    @property
    def delivered_codes(self) -> set[str]:
        """Account polls are batched; no individual parcel is skipped."""
        return self._delivered_codes

    def _device_id(self) -> str | None:
        """Resolve the account device id for event and device-trigger payloads."""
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

    def _apply_contents(self, parcel: dict) -> dict:
        """Put the user's own contents text over the carrier's, when there is one."""
        user_value = self.contents_store.get(parcel["barcode"])
        if user_value is not None:
            parcel["contents"] = user_value
        return parcel

    @callback
    def async_reapply_contents(self) -> None:
        """Re-read the contents store into the published parcels, without a poll.

        Publishes new dicts: Home Assistant's current states hold the old ones,
        so changing those in place would look like no change at all.
        """
        codes: dict[int, str] = {}

        def reapplied(parcels: list[dict]) -> list[dict]:
            fresh = []
            for parcel in parcels:
                code = self._parcel_codes.get(id(parcel), parcel.get("barcode") or "")
                copy = {**parcel, "contents": self.contents_store.get(code)}
                codes[id(copy)] = code
                fresh.append(copy)
            return fresh

        self.data = reapplied(self.data or [])
        self.delivered = reapplied(self.delivered)
        self.outgoing_active = reapplied(self.outgoing_active)
        self.outgoing_delivered = reapplied(self.outgoing_delivered)
        self._parcel_codes = codes
        self.async_update_listeners()

    async def _async_update_data(self) -> list[dict]:
        try:
            buckets = await self._client.async_get_tracking()
        except PostNordAccountReauthRequired as err:
            raise ConfigEntryAuthFailed("PostNord account needs a new login") from err
        except PostNordAccountCompatibilityError as err:
            _warn_compatibility()
            raise UpdateFailed("PostNord refused the app key") from err
        except PostNordAccountApiError as err:
            raise UpdateFailed("Unable to update the PostNord account inbox") from err

        include_history = bool(
            self.config_entry.options.get(CONF_INCLUDE_HISTORY, DEFAULT_INCLUDE_HISTORY)
        )
        # Parcels the user deleted in the app sit in ``deletedShipments``,
        # which is deliberately never read.
        # The same shipment can surface in both buckets while PostNord archives
        # it; keep the first, which is the active one.
        incoming: dict[str, dict] = {}
        outgoing: dict[str, dict] = {}
        # An archived parcel is not in the app's inbox, so it is never listed
        # as active, but it stays in the event state: one archived on the way
        # still fires its delivered event when it arrives.
        archived: set[str] = set()
        for raw in buckets["activeShipments"] + buckets["archivedShipments"]:
            parcel = self._apply_contents(
                normalize_account_parcel(raw, include_history=include_history)
            )
            target = outgoing if is_outgoing(raw) else incoming
            if parcel["barcode"] and parcel["barcode"] not in target:
                target[parcel["barcode"]] = parcel
                if is_archived(raw):
                    archived.add(parcel["barcode"])

        self._parcel_codes = {
            id(parcel): code
            for bucket in (incoming, outgoing)
            for code, parcel in bucket.items()
        }
        self.known_codes = frozenset(
            normalize_code(code) for code in (*incoming, *outgoing)
        )

        def is_listed_active(parcel: dict) -> bool:
            return not parcel["delivered"] and parcel["barcode"] not in archived

        self.outgoing_active = sort_parcels_by_ts(
            [p for p in outgoing.values() if is_listed_active(p)], "planned_from"
        )
        outgoing_delivered_sorted = sort_parcels_by_ts(
            [p for p in outgoing.values() if p["delivered"]],
            "delivered_at",
            descending=True,
        )
        self.outgoing_delivered = apply_delivered_filter(
            outgoing_delivered_sorted, self.config_entry
        )
        fire_outgoing_change_events(
            self.hass,
            list(outgoing.values()),
            self._known_outgoing_state,
            self._device_id(),
        )
        self._known_outgoing_state = snapshot_states(list(outgoing.values()))

        active = [p for p in incoming.values() if is_listed_active(p)]
        archived_on_the_way = [
            p
            for p in incoming.values()
            if not p["delivered"] and p["barcode"] in archived
        ]
        delivered = [p for p in incoming.values() if p["delivered"]]
        delivered_sorted = sort_parcels_by_ts(
            delivered, "delivered_at", descending=True
        )
        self.delivered = apply_delivered_filter(delivered_sorted, self.config_entry)
        normalized_active = sort_parcels_by_ts(active, "planned_from")

        # Active + delivered, combined so the transition to delivered is
        # visible in one set — same shape the tracking coordinator diffs.
        # Events and remembered state cover every parcel; the retention option
        # only limits what the delivered sensor shows.
        seen = normalized_active + archived_on_the_way + delivered_sorted
        fire_incoming_change_events(
            self.hass,
            seen,
            self._known_state,
            self._known_delivery_times,
            self._device_id(),
        )
        self._known_state = snapshot_states(seen)
        self._known_delivery_times = snapshot_delivery_times(seen)

        self.last_success_time = datetime.now(UTC)
        return normalized_active
