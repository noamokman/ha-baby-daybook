"""Binary sensor: is the baby asleep right now."""

from __future__ import annotations

import logging

from homeassistant.components.binary_sensor import BinarySensorDeviceClass, BinarySensorEntity
from homeassistant.core import HomeAssistant, callback
from homeassistant.helpers.entity_platform import AddConfigEntryEntitiesCallback

from . import BabyDaybookConfigEntry, scope_matches_entry
from .entity import BabyDaybookEntity

_LOGGER = logging.getLogger(__name__)


async def async_setup_entry(
    hass: HomeAssistant,
    entry: BabyDaybookConfigEntry,
    async_add_entities: AddConfigEntryEntitiesCallback,
) -> None:
    """Set up one 'sleeping now' sensor per baby, including a baby found later."""
    if not scope_matches_entry(entry):
        # A save landed while the platforms were being set up; the reload it
        # scheduled sets this up again from what the entry now asks for, so
        # entities created from the older scope would only serve a reading
        # nobody asked for.
        _LOGGER.debug("Baby Daybook: the entry changed, not creating entities")
        return
    coordinator = entry.runtime_data.coordinator
    seen: set[str] = set()

    @callback
    def _add_new_babies() -> None:
        """Add a sensor for a baby the payload did not have at setup.

        Entities are registered per baby, so a baby that only appears in a later
        poll (a profile that could not be read at setup, or a new sibling) would
        otherwise stay invisible until the entry is reloaded.
        """
        if not scope_matches_entry(entry):
            # The entry moved while this payload was being published, and the
            # reload is on its way: creating entities now would serve the scope
            # the entry has just left.
            return
        new_uids = [uid for uid in coordinator.data.babies if uid not in seen]
        if not new_uids:
            return
        seen.update(new_uids)
        async_add_entities(
            SleepingNowBinarySensor(coordinator, entry.entry_id, uid) for uid in new_uids
        )

    _add_new_babies()
    entry.async_on_unload(coordinator.async_add_listener(_add_new_babies))


class SleepingNowBinarySensor(BabyDaybookEntity, BinarySensorEntity):
    """On while a ``sleeping`` timer is running in the app.

    A running timer is exactly what the app shows as "asleep": the activity has
    ``inProgress`` set and no end. Attributes carry when the sleep started and
    whether it is a nap or the night sleep.
    """

    _attr_translation_key = "sleeping_now"
    _attr_device_class = BinarySensorDeviceClass.OCCUPANCY

    def __init__(self, coordinator, entry_id: str, baby_uid: str) -> None:
        super().__init__(coordinator, entry_id, baby_uid)
        self._attr_unique_id = f"{entry_id}_{baby_uid}_sleeping_now"

    @property
    def is_on(self) -> bool:
        summary = self.summary
        return bool(summary and summary.sleeping_now)

    @property
    def extra_state_attributes(self) -> dict | None:
        summary = self.summary
        if summary is None:
            return None
        return {
            "asleep_since": summary.asleep_since.isoformat() if summary.asleep_since else None,
            "sleep_kind": summary.sleep_kind,
            "last_sleep_started": (
                summary.last_sleep_started.isoformat() if summary.last_sleep_started else None
            ),
            "next_nap_wake_up": (
                summary.next_nap_end.isoformat() if summary.next_nap_end else None
            ),
            "predicted_bedtime": (
                summary.predicted_bedtime.isoformat() if summary.predicted_bedtime else None
            ),
            **self._freshness_attributes(),
        }
