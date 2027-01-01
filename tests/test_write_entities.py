"""The write entities: the buttons that log, and the switches that run the timers.

These are the half of the write layer a person actually touches, so what is tested
here is what a *press* does — through the real `button`/`switch` services, not by
calling the entity methods — and that they exist exactly when the account has
switched writing on.
"""

from __future__ import annotations

from typing import ClassVar

import pytest
from homeassistant.core import HomeAssistant

from custom_components.baby_daybook.const import CONF_ENABLE_WRITES

from .test_init import (
    ADAM,
    OREN,
    FakeApi,
    after_everything_held,
    setup_entry,
    with_svt,
)
from .test_services import BOTTLE, DIAPER, NIGHT_SLEEP, RUNNING_FEED, RUNNING_SLEEP, RowsApi

BUTTONS = [
    "button.adam_log_diaper_dirty",
    "button.adam_log_diaper_mixed",
    "button.adam_log_diaper_wet",
]
SWITCHES = [
    "switch.adam_feeding_left",
    "switch.adam_feeding_right",
    "switch.adam_sleep",
]


@pytest.fixture
def rows(monkeypatch):
    """The log the service tests use: a night's sleep, one diaper, one bottle.

    Defined here rather than imported: a fixture only exists in the file that
    declares it (unless conftest holds it), and the shared `rows` fixture lives in
    `test_services.py`.
    """
    the_rows = with_svt([dict(NIGHT_SLEEP), dict(DIAPER), dict(BOTTLE)])
    monkeypatch.setattr(RowsApi, "rows", the_rows)
    return the_rows


def _commits() -> list:
    """Every write the fake API was asked to make, oldest first."""
    return RowsApi.instances[-1].commits


async def _press(hass: HomeAssistant, entity_id: str) -> None:
    await hass.services.async_call(
        "button", "press", {"entity_id": entity_id}, blocking=True
    )


async def _flip(hass: HomeAssistant, entity_id: str, on: bool) -> None:
    await hass.services.async_call(
        "switch", "turn_on" if on else "turn_off", {"entity_id": entity_id}, blocking=True
    )


async def test_no_write_entities_while_read_only(hass, monkeypatch, rows):
    """Read-only means no buttons and no switches — not disabled ones.

    An entity that refuses every press is worse than an absent one: it reads as a
    fault. The account that has not switched writing on simply has none, and the
    services are still there to refuse with an explanation.
    """
    await setup_entry(hass, monkeypatch, api_class=RowsApi)

    assert hass.states.async_entity_ids("button") == []
    assert hass.states.async_entity_ids("switch") == []


async def test_the_buttons_and_switches_appear_when_writes_are_on(
    hass, monkeypatch, rows
):
    await setup_entry(
        hass, monkeypatch, api_class=RowsApi, options={CONF_ENABLE_WRITES: True}
    )

    assert sorted(hass.states.async_entity_ids("button")) == BUTTONS
    assert sorted(hass.states.async_entity_ids("switch")) == SWITCHES


async def test_turning_writes_off_puts_the_entities_out_of_service(
    hass, monkeypatch, rows
):
    """The gate's other half: what it built stops being served.

    Home Assistant keeps a registry-backed entity's state when its platform stops
    serving it and marks it *unavailable* (rather than removing it) — the same way
    this integration already behaves when a baby is dropped from the selection. So
    the assertion is not "the entities are gone" but "they are out of service and
    cannot write": the reload rebuilt the platform with nothing to add, and a press
    now refuses without reaching the log.
    """
    entry = await setup_entry(
        hass, monkeypatch, api_class=RowsApi, options={CONF_ENABLE_WRITES: True}
    )
    assert sorted(hass.states.async_entity_ids("button")) == BUTTONS

    hass.config_entries.async_update_entry(entry, options={CONF_ENABLE_WRITES: False})
    await hass.async_block_till_done()

    for entity_id in [*BUTTONS, *SWITCHES]:
        assert hass.states.get(entity_id).state == "unavailable", entity_id

    # The press is the point: whichever layer stops it — Home Assistant's own
    # "not available", or the gate behind the entity — the log must not be touched.
    await _press(hass, "button.adam_log_diaper_wet")
    assert _commits() == []


async def test_pressing_the_wet_button_logs_a_wet_diaper(hass, monkeypatch, rows):
    await setup_entry(
        hass, monkeypatch, api_class=RowsApi, options={CONF_ENABLE_WRITES: True}
    )

    await _press(hass, "button.adam_log_diaper_wet")

    assert len(_commits()) == 1
    path, write = _commits()[0]
    fields = write["fields"]
    assert path.startswith(f"babyData/babyUid_{ADAM['uid']}/dailyActions/")
    assert fields["type"] == "diaper_change"
    assert fields["pee"] is True
    assert fields["poo"] is False


async def test_pressing_the_both_button_logs_both_flags(hass, monkeypatch, rows):
    await setup_entry(
        hass, monkeypatch, api_class=RowsApi, options={CONF_ENABLE_WRITES: True}
    )

    await _press(hass, "button.adam_log_diaper_mixed")

    fields = _commits()[0][1]["fields"]
    assert (fields["pee"], fields["poo"]) == (True, True)


async def test_the_sleep_switch_starts_the_timer(hass, monkeypatch, rows):
    await setup_entry(
        hass, monkeypatch, api_class=RowsApi, options={CONF_ENABLE_WRITES: True}
    )
    assert hass.states.get("switch.adam_sleep").state == "off"

    await _flip(hass, "switch.adam_sleep", True)

    fields = _commits()[0][1]["fields"]
    assert fields["type"] == "sleeping"
    assert fields["inProgress"] is True


async def test_the_sleep_switch_reads_on_and_ends_the_timer(hass, monkeypatch, rows):
    """State from what we hold; the write re-reads the server.

    The running sleep is put on the server with a *fresh* write time — a phone that
    started the timer a moment ago, which is the case this pair of rules exists for
    — and it reaches us on the next incremental read. The switch then reads "on",
    and the turn-off has to end that same row rather than starting anything.
    """
    entry = await setup_entry(
        hass, monkeypatch, api_class=RowsApi, options={CONF_ENABLE_WRITES: True}
    )
    running = {**RUNNING_SLEEP, "svt": after_everything_held(rows)}
    monkeypatch.setattr(RowsApi, "rows", [*rows, running])
    await entry.runtime_data.coordinator.async_refresh()
    await hass.async_block_till_done()

    assert hass.states.get("switch.adam_sleep").state == "on"
    assert (
        hass.states.get("switch.adam_sleep").attributes["started"]
        == RUNNING_SLEEP["startMillis"]
    )

    await _flip(hass, "switch.adam_sleep", False)

    assert len(_commits()) == 1
    path, write = _commits()[0]
    assert path.endswith(RUNNING_SLEEP["uid"])
    assert write["fields"]["inProgress"] is False
    assert write["merge"] is True


async def test_turning_on_a_feeding_switch_starts_that_side(hass, monkeypatch, rows):
    await setup_entry(
        hass, monkeypatch, api_class=RowsApi, options={CONF_ENABLE_WRITES: True}
    )

    await _flip(hass, "switch.adam_feeding_right", True)

    fields = _commits()[0][1]["fields"]
    assert fields["type"] == "breastfeeding"
    assert fields["side"] == "right"
    assert fields["inProgress"] is True


async def test_turning_on_the_side_already_feeding_writes_nothing(
    hass, monkeypatch, rows
):
    """A UI calls `turn_on` on a switch that is already on, and a write here would
    stamp the row and cost a read for nothing — so it is a no-op, not a switch."""
    entry = await setup_entry(
        hass, monkeypatch, api_class=RowsApi, options={CONF_ENABLE_WRITES: True}
    )
    running = {**RUNNING_FEED, "svt": after_everything_held(rows)}
    monkeypatch.setattr(RowsApi, "rows", [*rows, running])
    await entry.runtime_data.coordinator.async_refresh()
    await hass.async_block_till_done()

    assert hass.states.get("switch.adam_feeding_left").state == "on"

    await _flip(hass, "switch.adam_feeding_left", True)

    assert _commits() == []


async def test_turning_on_the_other_side_switches_the_running_session(
    hass, monkeypatch, rows
):
    """The phone's own side buttons: a feed running on the left moves to the right,
    with the stretch it already fed credited to the left."""
    entry = await setup_entry(
        hass, monkeypatch, api_class=RowsApi, options={CONF_ENABLE_WRITES: True}
    )
    running = {**RUNNING_FEED, "svt": after_everything_held(rows)}
    monkeypatch.setattr(RowsApi, "rows", [*rows, running])
    await entry.runtime_data.coordinator.async_refresh()
    await hass.async_block_till_done()

    assert hass.states.get("switch.adam_feeding_left").state == "on"
    assert hass.states.get("switch.adam_feeding_right").state == "off"

    await _flip(hass, "switch.adam_feeding_right", True)

    assert len(_commits()) == 1
    path, write = _commits()[0]
    fields = write["fields"]
    assert path.endswith(RUNNING_FEED["uid"])
    assert fields["side"] == "right"
    # The side being left is credited, and the session keeps running.
    assert fields["leftDuration"] > 0
    assert "endMillis" not in fields
    assert write["merge"] is True


async def test_turning_the_other_feeding_switch_off_ends_the_session(
    hass, monkeypatch, rows
):
    await setup_entry(
        hass, monkeypatch, api_class=RowsApi, options={CONF_ENABLE_WRITES: True}
    )
    monkeypatch.setattr(RowsApi, "rows", with_svt([dict(RUNNING_FEED)]))
    # Nothing was refreshed into the payload here: the switch state is the held
    # log's, and the *write* is what has to find the session.
    await _flip(hass, "switch.adam_feeding_right", False)

    assert len(_commits()) == 1
    fields = _commits()[0][1]["fields"]
    assert fields["inProgress"] is False
    assert fields["leftDuration"] > 0


async def test_a_flip_with_no_log_to_act_on_refuses_loudly(hass, monkeypatch, rows):
    """A refused flip raises; it must not look like it worked."""
    await setup_entry(
        hass, monkeypatch, api_class=RowsApi, options={CONF_ENABLE_WRITES: True}
    )

    with pytest.raises(Exception, match="not asleep"):
        await _flip(hass, "switch.adam_sleep", False)


async def test_a_button_exists_for_each_baby(hass, monkeypatch, rows):
    """Two babies, two sets — the entities are per baby, like every other entity."""

    class TwoBabiesApi(FakeApi):
        babies: ClassVar[list[dict]] = [dict(ADAM), dict(OREN)]

    await setup_entry(
        hass,
        monkeypatch,
        api_class=TwoBabiesApi,
        options={CONF_ENABLE_WRITES: True},
        all_babies=True,
    )

    buttons = hass.states.async_entity_ids("button")
    assert "button.adam_log_diaper_wet" in buttons
    assert "button.oren_log_diaper_wet" in buttons
