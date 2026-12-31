"""Shared entity plumbing for the Baby Daybook integration."""

from __future__ import annotations

from typing import Any

from homeassistant.helpers.device_registry import DeviceInfo
from homeassistant.helpers.update_coordinator import CoordinatorEntity

from . import baby_is_still_selected
from .const import ATTRIBUTION, DOMAIN, MANUFACTURER, MODEL
from .coordinator import BabyData, BabyDaybookCoordinator, payload_held_since
from .summary import BabySummary


class BabyDaybookEntity(CoordinatorEntity[BabyDaybookCoordinator]):
    """Base class for every Baby Daybook entity.

    One Home Assistant device per baby; ``has_entity_name`` + a translation key
    means the entity id reads ``sensor.adam_next_nap_starts`` without anyone
    hand-writing the name.
    """

    _attr_has_entity_name = True
    _attr_attribution = ATTRIBUTION
    _attr_should_poll = False

    def __init__(self, coordinator: BabyDaybookCoordinator, entry_id: str, baby_uid: str) -> None:
        super().__init__(coordinator)
        self._entry_id = entry_id
        self._baby_uid = baby_uid
        self._attr_unique_id = f"{entry_id}_{baby_uid}_{self.translation_key}"

    @property
    def suggested_object_id(self) -> str | None:
        """Base the entity id on the translation key, not the display name.

        Keeps ``sensor.adam_age_months`` stable even if the translated wording
        (``Age (months)``, say) changes.
        """
        return self.translation_key

    @property
    def baby(self) -> BabyData | None:
        return self.coordinator.data.get(self._baby_uid)

    @property
    def summary(self) -> BabySummary | None:
        baby = self.baby
        return baby.summary if baby else None

    @property
    def available(self) -> bool:
        if not super().available or self.summary is None:
            return False
        # The entry is the authority on the selection: a save that has landed
        # but not yet been reloaded must not be served, or Home Assistant sees a
        # reading for a baby nobody has selected any more.
        entry = self.platform.config_entry
        return entry is None or baby_is_still_selected(entry, self._baby_uid)

    @property
    def device_info(self) -> DeviceInfo:
        baby = self.baby
        name = baby.name if baby else "Baby"
        return DeviceInfo(
            identifiers={(DOMAIN, self._baby_uid)},
            name=name,
            manufacturer=MANUFACTURER,
            model=MODEL,
            configuration_url="https://babydaybook.app",
        )

    def _freshness_attributes(self) -> dict[str, Any]:
        """Say whether this baby's payload came from this poll or an earlier one.

        A read that fails for one baby only affects that baby: the payload it
        already had stays published so the other babies are not held back, and
        the update as a whole still succeeds. Without these attributes nothing
        downstream could tell a held reading from a fresh one.
        """
        baby = self.baby
        if baby is None:
            return {}
        held_since = payload_held_since(baby)
        return {
            "data_stale": held_since is not None,
            "data_stale_since": held_since.isoformat() if held_since else None,
        }

    def _prediction_attributes(self) -> dict[str, Any]:
        """Extra attributes shared by the prediction entities."""
        summary = self.summary
        if summary is None:
            return {}
        attributes: dict[str, Any] = dict(summary.sleep_schedule_attributes)
        if summary.prediction_error:
            attributes["reason"] = summary.prediction_error
        return attributes
