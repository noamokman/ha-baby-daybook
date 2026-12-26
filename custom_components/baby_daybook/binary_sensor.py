"""Binary sensor: is the baby asleep right now."""

from __future__ import annotations

from homeassistant.components.binary_sensor import BinarySensorDeviceClass, BinarySensorEntity
from homeassistant.core import HomeAssistant
from homeassistant.helpers.entity_platform import AddConfigEntryEntitiesCallback

from . import BabyDaybookConfigEntry
from .entity import BabyDaybookEntity


async def async_setup_entry(
    hass: HomeAssistant,
    entry: BabyDaybookConfigEntry,
    async_add_entities: AddConfigEntryEntitiesCallback,
) -> None:
    """Set up one 'sleeping now' sensor per baby."""
    coordinator = entry.runtime_data.coordinator
    async_add_entities(
        SleepingNowBinarySensor(coordinator, entry.entry_id, baby_uid)
        for baby_uid in coordinator.data.babies
    )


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
        }
