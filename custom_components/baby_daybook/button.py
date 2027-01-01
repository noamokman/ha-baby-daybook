"""The diaper buttons: the app's own one-tap actions, as a press.

The app's diaper card is three buttons — wet, dirty, both — and that is what these
are: one press logs the change at the moment it is pressed. They exist only for an
account that has switched writing on, and they go through the same write the
`baby_daybook.log_diaper` service does, so the two can never disagree.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import TYPE_CHECKING

from homeassistant.components.button import ButtonEntity, ButtonEntityDescription
from homeassistant.core import HomeAssistant, callback
from homeassistant.helpers.entity_platform import AddConfigEntryEntitiesCallback

from . import scope_matches_entry
from .coordinator import BabyDaybookCoordinator
from .entity import BabyDaybookEntity
from .services import async_log_diaper, writes_enabled

if TYPE_CHECKING:
    from . import BabyDaybookConfigEntry


@dataclass(frozen=True, kw_only=True)
class DiaperButtonDescription(ButtonEntityDescription):
    """A button that logs one kind of diaper."""

    kind: str


# The three the app shows, in the order it shows them. The kinds are the app's own
# names, and `mixed` is both flags rather than a third kind.
BUTTONS: tuple[DiaperButtonDescription, ...] = (
    DiaperButtonDescription(key="log_diaper_wet", kind="wet", icon="mdi:water"),
    DiaperButtonDescription(key="log_diaper_dirty", kind="dirty", icon="mdi:emoticon-poop"),
    DiaperButtonDescription(key="log_diaper_mixed", kind="mixed", icon="mdi:water-plus"),
)


class BabyDaybookDiaperButton(BabyDaybookEntity, ButtonEntity):
    """One press logs one diaper change, now."""

    entity_description: DiaperButtonDescription

    def __init__(
        self,
        coordinator: BabyDaybookCoordinator,
        entry_id: str,
        baby_uid: str,
        description: DiaperButtonDescription,
    ) -> None:
        # Set before the base class runs: it derives the unique id, and the object
        # id, from the translation key.
        self._attr_translation_key = description.translation_key or description.key
        super().__init__(coordinator, entry_id, baby_uid)
        self.entity_description = description

    async def async_press(self) -> None:
        """Log the change at this moment."""
        entry = self.platform.config_entry
        assert entry is not None  # a platform entity always has its entry
        await async_log_diaper(entry, self._baby_uid, self.entity_description.kind)


async def async_setup_entry(
    hass: HomeAssistant,
    entry: BabyDaybookConfigEntry,
    async_add_entities: AddConfigEntryEntitiesCallback,
) -> None:
    """Create the buttons for every baby — only when this account writes."""
    if not writes_enabled(entry):
        # Nothing to press: read-only is the default, and the switch that changes
        # that rebuilds this platform (it is part of the entry's setup snapshot).
        return
    if not scope_matches_entry(entry):
        # A save landed while the platforms were going up; the reload it scheduled
        # sets this up again from what the entry now asks for.
        return

    coordinator = entry.runtime_data.coordinator
    seen: set[str] = set()

    @callback
    def _add_new_babies() -> None:
        """Add buttons for a baby the payload did not have at setup."""
        if not writes_enabled(entry) or not scope_matches_entry(entry):
            return
        new_uids = [uid for uid in coordinator.data.babies if uid not in seen]
        if not new_uids:
            return
        seen.update(new_uids)
        async_add_entities(
            BabyDaybookDiaperButton(coordinator, entry.entry_id, uid, description)
            for uid in new_uids
            for description in BUTTONS
        )

    _add_new_babies()
    entry.async_on_unload(coordinator.async_add_listener(_add_new_babies))
