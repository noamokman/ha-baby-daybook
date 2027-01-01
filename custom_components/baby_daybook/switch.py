"""The timer switches: the app's two running timers, as something you can flip.

Three switches per baby — sleep, feed left, feed right — matching the app's own
timer card. On starts the timer, off ends it, and the *state* is read from the log
we hold, so a timer started on the phone shows up here as soon as the payload
reaches us (a push, usually seconds).

What the state is read from and what the write does are deliberately different
questions: the state comes from the held payload because it is rendered constantly,
while the write re-reads the server — the guard that stops a phone-started timer
being duplicated. The core writes are shared with the services, so a flip and a
service call cannot diverge.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import TYPE_CHECKING, Any

from homeassistant.components.switch import SwitchEntity, SwitchEntityDescription
from homeassistant.core import HomeAssistant, callback
from homeassistant.helpers.entity_platform import AddConfigEntryEntitiesCallback

from . import scope_matches_entry
from .activities import is_feeding, is_running, is_sleep, normalize_activity
from .coordinator import BabyDaybookCoordinator
from .entity import BabyDaybookEntity
from .services import (
    async_fell_asleep,
    async_stop_feeding,
    async_switch_feeding_side,
    async_woke_up,
    writes_enabled,
)

if TYPE_CHECKING:
    from . import BabyDaybookConfigEntry

SLEEP = "sleep"
FEEDING = "feeding"


@dataclass(frozen=True, kw_only=True)
class TimerSwitchDescription(SwitchEntityDescription):
    """A switch that runs one of the app's timers."""

    kind: str
    side: str = ""


SWITCHES: tuple[TimerSwitchDescription, ...] = (
    TimerSwitchDescription(key="sleep", kind=SLEEP, icon="mdi:sleep"),
    TimerSwitchDescription(
        key="feeding_left", kind=FEEDING, side="left", icon="mdi:mother-nurse"
    ),
    TimerSwitchDescription(
        key="feeding_right", kind=FEEDING, side="right", icon="mdi:mother-nurse"
    ),
)


class BabyDaybookTimerSwitch(BabyDaybookEntity, SwitchEntity):
    """One of the app's timers, on while it runs."""

    entity_description: TimerSwitchDescription

    def __init__(
        self,
        coordinator: BabyDaybookCoordinator,
        entry_id: str,
        baby_uid: str,
        description: TimerSwitchDescription,
    ) -> None:
        self._attr_translation_key = description.translation_key or description.key
        super().__init__(coordinator, entry_id, baby_uid)
        self.entity_description = description

    def _running(self) -> dict[str, Any] | None:
        """The running record this switch stands for, out of the held payload.

        Read from what we already hold rather than fetched: a state read happens on
        every render, and a listing per render would be a read cost per glance. The
        payload is at worst one push behind, which is the right trade — the *write*
        is where the server gets re-read, because that is where acting on a stale
        view does damage.

        The **raw** row comes back, not the normalized one: normalising is a reading
        view and drops ``side``, which is exactly the field that says which of the
        feeding switches is on.
        """
        baby = self.baby
        if baby is None:
            return None
        matches = is_sleep if self.entity_description.kind == SLEEP else is_feeding
        for row in baby.activities:
            normalized = normalize_activity(row)
            if normalized is None or not matches(normalized) or not is_running(normalized):
                continue
            return dict(row)
        return None

    @property
    def is_on(self) -> bool:
        """On while the timer runs — for this side, or on both for a `both` feed."""
        running = self._running()
        if running is None:
            return False
        if self.entity_description.kind == SLEEP:
            return True
        side = str(running.get("side") or "")
        return side == self.entity_description.side or side == "both"

    @property
    def extra_state_attributes(self) -> dict[str, Any]:
        """When it started, and what it is credited with so far."""
        running = self._running()
        if running is None:
            return {}
        return {
            "started": running.get("startMillis"),
            "side": running.get("side") or None,
        }

    async def async_turn_on(self, **kwargs: Any) -> None:
        """Start the timer, or put the running feed on this switch's side."""
        entry = self.platform.config_entry
        assert entry is not None  # a platform entity always has its entry
        if self.entity_description.kind == SLEEP:
            await async_fell_asleep(entry, self._baby_uid)
        else:
            await async_switch_feeding_side(
                entry, self._baby_uid, self.entity_description.side
            )

    async def async_turn_off(self, **kwargs: Any) -> None:
        """End the timer this switch stands for."""
        entry = self.platform.config_entry
        assert entry is not None  # a platform entity always has its entry
        if self.entity_description.kind == SLEEP:
            await async_woke_up(entry, self._baby_uid)
        else:
            await async_stop_feeding(entry, self._baby_uid)


async def async_setup_entry(
    hass: HomeAssistant,
    entry: BabyDaybookConfigEntry,
    async_add_entities: AddConfigEntryEntitiesCallback,
) -> None:
    """Create the switches for every baby — only when this account writes."""
    if not writes_enabled(entry):
        # Read-only is the default: a switch that refuses every flip is worse than
        # no switch. Turning the option on rebuilds this platform.
        return
    if not scope_matches_entry(entry):
        return

    coordinator = entry.runtime_data.coordinator
    seen: set[str] = set()

    @callback
    def _add_new_babies() -> None:
        """Add switches for a baby the payload did not have at setup."""
        if not writes_enabled(entry) or not scope_matches_entry(entry):
            return
        new_uids = [uid for uid in coordinator.data.babies if uid not in seen]
        if not new_uids:
            return
        seen.update(new_uids)
        async_add_entities(
            BabyDaybookTimerSwitch(coordinator, entry.entry_id, uid, description)
            for uid in new_uids
            for description in SWITCHES
        )

    _add_new_babies()
    entry.async_on_unload(coordinator.async_add_listener(_add_new_babies))
