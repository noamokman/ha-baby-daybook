"""Sensor entities for Baby Daybook."""

from __future__ import annotations

import logging
from collections.abc import Callable
from dataclasses import dataclass
from datetime import datetime

from homeassistant.components.sensor import (
    SensorDeviceClass,
    SensorEntity,
    SensorEntityDescription,
    SensorStateClass,
)
from homeassistant.const import (
    UnitOfLength,
    UnitOfMass,
    UnitOfTemperature,
    UnitOfTime,
    UnitOfVolume,
)
from homeassistant.core import HomeAssistant, callback
from homeassistant.helpers.entity_platform import AddConfigEntryEntitiesCallback
from homeassistant.helpers.typing import StateType

from . import BabyDaybookConfigEntry, scope_matches_entry
from .entity import BabyDaybookEntity
from .summary import BabySummary, note_preview

_LOGGER = logging.getLogger(__name__)


@dataclass(frozen=True, kw_only=True)
class BabyDaybookSensorDescription(SensorEntityDescription):
    """Adds a value extractor and a prediction requirement to a description."""

    value_fn: Callable[[BabySummary], StateType | datetime]
    requires_prediction: bool = False


SENSORS: tuple[BabyDaybookSensorDescription, ...] = (
    # --- sleep -----------------------------------------------------------------
    BabyDaybookSensorDescription(
        key="last_sleep_started",
        device_class=SensorDeviceClass.TIMESTAMP,
        value_fn=lambda s: s.last_sleep_started,
    ),
    BabyDaybookSensorDescription(
        key="last_sleep_duration",
        device_class=SensorDeviceClass.DURATION,
        native_unit_of_measurement=UnitOfTime.MINUTES,
        state_class=SensorStateClass.MEASUREMENT,
        value_fn=lambda s: s.last_sleep_duration_minutes,
    ),
    BabyDaybookSensorDescription(
        key="sleep_today",
        device_class=SensorDeviceClass.DURATION,
        native_unit_of_measurement=UnitOfTime.HOURS,
        state_class=SensorStateClass.MEASUREMENT,
        suggested_display_precision=2,
        value_fn=lambda s: s.sleep_today_hours,
    ),
    BabyDaybookSensorDescription(
        key="naps_today",
        state_class=SensorStateClass.MEASUREMENT,
        icon="mdi:sleep",
        value_fn=lambda s: s.naps_today,
    ),
    # --- sleep prediction ------------------------------------------------------
    BabyDaybookSensorDescription(
        key="next_nap_starts",
        device_class=SensorDeviceClass.TIMESTAMP,
        requires_prediction=True,
        value_fn=lambda s: s.next_nap_start,
    ),
    BabyDaybookSensorDescription(
        key="next_nap_wake_up",
        device_class=SensorDeviceClass.TIMESTAMP,
        requires_prediction=True,
        value_fn=lambda s: s.next_nap_end,
    ),
    BabyDaybookSensorDescription(
        key="predicted_bedtime",
        device_class=SensorDeviceClass.TIMESTAMP,
        requires_prediction=True,
        value_fn=lambda s: s.predicted_bedtime,
    ),
    BabyDaybookSensorDescription(
        key="predicted_morning_wake_up",
        device_class=SensorDeviceClass.TIMESTAMP,
        requires_prediction=True,
        value_fn=lambda s: s.predicted_morning_wake_up,
    ),
    # --- age -------------------------------------------------------------------
    BabyDaybookSensorDescription(
        key="age_months",
        native_unit_of_measurement="mo",
        icon="mdi:calendar-month",
        value_fn=lambda s: s.age_months,
    ),
    BabyDaybookSensorDescription(
        key="age_days",
        native_unit_of_measurement=UnitOfTime.DAYS,
        icon="mdi:calendar-today",
        value_fn=lambda s: s.age_days,
    ),
    # --- feeding ---------------------------------------------------------------
    BabyDaybookSensorDescription(
        key="last_feeding",
        device_class=SensorDeviceClass.TIMESTAMP,
        icon="mdi:baby-bottle-outline",
        value_fn=lambda s: s.last_feeding,
    ),
    BabyDaybookSensorDescription(
        key="feeds_today",
        state_class=SensorStateClass.MEASUREMENT,
        icon="mdi:counter",
        value_fn=lambda s: s.feeds_today,
    ),
    BabyDaybookSensorDescription(
        key="bottle_volume_today",
        device_class=SensorDeviceClass.VOLUME,
        native_unit_of_measurement=UnitOfVolume.MILLILITERS,
        # Not TOTAL_INCREASING: the value is recomputed from today's records and
        # a correction (120 mL -> 90 mL) makes it go down. Home Assistant reads
        # a decrease of a TOTAL_INCREASING sensor as a meter reset and adds the
        # new value to the running sum; TOTAL treats it as a correction.
        state_class=SensorStateClass.TOTAL,
        icon="mdi:baby-bottle-outline",
        value_fn=lambda s: s.bottle_volume_today_ml,
    ),
    # --- diapers ---------------------------------------------------------------
    BabyDaybookSensorDescription(
        key="last_diaper",
        device_class=SensorDeviceClass.TIMESTAMP,
        icon="mdi:paper-roll-outline",
        value_fn=lambda s: s.last_diaper,
    ),
    BabyDaybookSensorDescription(
        key="diapers_today_wet",
        state_class=SensorStateClass.MEASUREMENT,
        icon="mdi:water",
        value_fn=lambda s: s.diapers_today_wet,
    ),
    BabyDaybookSensorDescription(
        key="diapers_today_dirty",
        state_class=SensorStateClass.MEASUREMENT,
        icon="mdi:emoticon-poop",
        value_fn=lambda s: s.diapers_today_dirty,
    ),
    # --- health ----------------------------------------------------------------
    BabyDaybookSensorDescription(
        key="last_temperature",
        device_class=SensorDeviceClass.TEMPERATURE,
        native_unit_of_measurement=UnitOfTemperature.CELSIUS,
        state_class=SensorStateClass.MEASUREMENT,
        value_fn=lambda s: s.last_temperature,
    ),
    BabyDaybookSensorDescription(
        key="last_medication",
        device_class=SensorDeviceClass.TIMESTAMP,
        icon="mdi:pill",
        value_fn=lambda s: s.last_medication_time,
    ),
    # --- growth ----------------------------------------------------------------
    BabyDaybookSensorDescription(
        key="weight",
        device_class=SensorDeviceClass.WEIGHT,
        native_unit_of_measurement=UnitOfMass.KILOGRAMS,
        state_class=SensorStateClass.MEASUREMENT,
        suggested_display_precision=3,
        value_fn=lambda s: s.weight_kg,
    ),
    BabyDaybookSensorDescription(
        key="height",
        native_unit_of_measurement=UnitOfLength.CENTIMETERS,
        state_class=SensorStateClass.MEASUREMENT,
        suggested_display_precision=1,
        value_fn=lambda s: s.height_cm,
    ),
    BabyDaybookSensorDescription(
        key="head_circumference",
        native_unit_of_measurement=UnitOfLength.CENTIMETERS,
        state_class=SensorStateClass.MEASUREMENT,
        suggested_display_precision=1,
        value_fn=lambda s: s.head_circumference_cm,
    ),
    # --- teething + notes ------------------------------------------------------
    BabyDaybookSensorDescription(
        key="teeth_erupted",
        state_class=SensorStateClass.MEASUREMENT,
        icon="mdi:tooth-outline",
        value_fn=lambda s: s.teeth_erupted,
    ),
    BabyDaybookSensorDescription(
        key="last_daily_note",
        icon="mdi:note-text-outline",
        # Home Assistant drops a state longer than 255 characters to "unknown";
        # the sensor shows a preview and keeps the whole note as an attribute.
        value_fn=lambda s: note_preview(s.last_daily_note),
    ),
)


async def async_setup_entry(
    hass: HomeAssistant,
    entry: BabyDaybookConfigEntry,
    async_add_entities: AddConfigEntryEntitiesCallback,
) -> None:
    """Set up the sensors for every baby, including a baby found after setup."""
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
        """Add entities for babies the payload did not have at setup.

        A later poll can publish a baby the first one did not have — one whose
        profile could not be read at setup, or a new sibling — and entities are
        registered per baby, so without this the baby would stay invisible until
        someone reloaded the entry.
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
            BabyDaybookSensor(coordinator, entry.entry_id, uid, description)
            for uid in new_uids
            for description in SENSORS
        )

    _add_new_babies()
    entry.async_on_unload(coordinator.async_add_listener(_add_new_babies))


class BabyDaybookSensor(BabyDaybookEntity, SensorEntity):
    """One sensor row per (baby, description)."""

    entity_description: BabyDaybookSensorDescription

    def __init__(
        self,
        coordinator,
        entry_id: str,
        baby_uid: str,
        description: BabyDaybookSensorDescription,
    ) -> None:
        self.entity_description = description
        # Set the translation key before the base __init__ builds the unique_id,
        # which reads self.translation_key -> this attribute.
        self._attr_translation_key = description.key
        super().__init__(coordinator, entry_id, baby_uid)

    @property
    def available(self) -> bool:
        if not super().available:
            return False
        if self.entity_description.requires_prediction:
            summary = self.summary
            return bool(summary and summary.prediction_available)
        return True

    @property
    def native_value(self) -> StateType | datetime:
        summary = self.summary
        if summary is None:
            return None
        return self.entity_description.value_fn(summary)

    @property
    def last_reset(self) -> datetime | None:
        """The local day the daily total belongs to, for Home Assistant statistics.

        The value is recomputed from that day's records, so without a reset
        timestamp Home Assistant reads the drop at midnight as a negative
        adjustment and the long-term sum loses the previous day's volume. It
        comes from the summary rather than the wall clock: a poll that is still
        running across midnight publishes the previous day's total.
        """
        if self.entity_description.state_class != SensorStateClass.TOTAL:
            return None
        summary = self.summary
        return summary.day_start if summary else None

    @property
    def extra_state_attributes(self) -> dict | None:
        summary = self.summary
        if summary is None:
            return None
        # Freshness is reported on every reading, not only the ones that already
        # carry attributes: an automation needs it wherever it reads a value.
        return {**(self._reading_attributes() or {}), **self._freshness_attributes()}

    def _reading_attributes(self) -> dict | None:
        summary = self.summary
        if summary is None:
            return None
        if self.entity_description.requires_prediction:
            return self._prediction_attributes()
        if self.entity_description.key == "last_daily_note":
            return {
                "date": summary.last_daily_note_date.isoformat()
                if summary.last_daily_note_date
                else None,
                "full_note": summary.last_daily_note,
            }
        if self.entity_description.key == "last_feeding":
            return {"type": summary.last_feeding_type}
        if self.entity_description.key == "last_diaper":
            return {"kind": summary.last_diaper_kind}
        if self.entity_description.key == "last_medication":
            return {"name": summary.last_medication_name}
        if self.entity_description.key in ("weight", "height", "head_circumference"):
            dates = {
                "weight": summary.weight_date,
                "height": summary.height_date,
                "head_circumference": summary.head_circumference_date,
            }
            measured = dates[self.entity_description.key]
            return {"measured_at": measured.isoformat() if measured else None}
        return None
