"""End-to-end setup: coordinator, devices and entities."""

from __future__ import annotations

from datetime import datetime
from typing import ClassVar
from zoneinfo import ZoneInfo

from pytest_homeassistant_custom_component.common import MockConfigEntry

from custom_components.baby_daybook.const import (
    CONF_BABIES,
    CONF_REFRESH_TOKEN,
    CONF_USER_ID,
    DOMAIN,
)

TZ = ZoneInfo("Asia/Jerusalem")
NOW = datetime.now(TZ)

ADAM = {
    "uid": "adam0001",
    "name": "Adam",
    "birthdayMillis": int(datetime(2025, 8, 4, tzinfo=TZ).timestamp() * 1000),
    "isPremature": False,
    "sleepPredictionNapCount": 1,
}


def millis(hour: int, minute: int) -> int:
    return int(datetime(NOW.year, NOW.month, NOW.day, hour, minute, tzinfo=TZ).timestamp() * 1000)


ACTIVITIES = [
    {"uid": "a1", "type": "sleeping", "startMillis": millis(9, 0), "endMillis": millis(10, 30)},
    {"uid": "a2", "type": "bottle", "startMillis": millis(11, 0), "endMillis": millis(11, 15),
     "amount": 150, "amountUnit": "ml"},
    {"uid": "a3", "type": "diaper_change", "startMillis": millis(11, 30),
     "endMillis": millis(11, 31), "pee": 1, "poo": 0},
]


class FakeApi:
    """Stands in for BabyDaybookApi: no HTTP, deterministic rows."""

    instances: ClassVar[list[FakeApi]] = []

    def __init__(self, *args, **kwargs):
        self.calls: list[tuple] = []
        FakeApi.instances.append(self)

    async def async_list_babies(self, session):
        return [dict(ADAM)]

    async def async_list_activities_since(self, session, baby_uid, since, limit=None):
        self.calls.append(("activities", baby_uid, since, limit))
        return [dict(row) for row in ACTIVITIES]

    async def async_list_growth(self, session, baby_uid):
        return [{"uid": "g1", "dateMillis": millis(8, 0), "weight": 9.8, "height": 78.5}]

    async def async_list_collection(self, session, path):
        if path.endswith("teething"):
            return [{"id": "t1", "data": {"uid": "t1", "erupted": 1}}]
        if path.endswith("dailyNotes"):
            return [{"id": "20261225", "data": {"uid": "20261225", "note": "all good"}}]
        return []


async def setup_entry(hass, monkeypatch, **data_overrides):
    # The integration derives "today" and the sleep schedule from Home
    # Assistant's configured time zone (see sleep.py's module docstring). The
    # fixture data is Jerusalem-local, so configure HA to match.
    await hass.config.async_set_time_zone("Asia/Jerusalem")
    monkeypatch.setattr("custom_components.baby_daybook.BabyDaybookApi", FakeApi)
    entry = MockConfigEntry(
        domain=DOMAIN,
        title="noam@example.com",
        data={
            CONF_REFRESH_TOKEN: "refresh-token",
            CONF_USER_ID: "user-123",
            CONF_BABIES: [ADAM["uid"]],
            **data_overrides,
        },
    )
    entry.add_to_hass(hass)
    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()
    return entry


async def test_setup_creates_one_device_and_all_entities(hass, monkeypatch):
    entry = await setup_entry(hass, monkeypatch)

    assert entry.runtime_data.coordinator.data.babies[ADAM["uid"]].name == "Adam"

    states = {state.entity_id for state in hass.states.async_all()}
    assert "binary_sensor.adam_sleeping_now" in states
    for entity_id in (
        "sensor.adam_last_sleep_started",
        "sensor.adam_last_sleep_duration",
        "sensor.adam_sleep_today",
        "sensor.adam_naps_today",
        "sensor.adam_next_nap_starts",
        "sensor.adam_next_nap_wake_up",
        "sensor.adam_predicted_bedtime",
        "sensor.adam_predicted_morning_wake_up",
        "sensor.adam_age_months",
        "sensor.adam_age_days",
        "sensor.adam_last_feeding",
        "sensor.adam_bottle_volume_today",
        "sensor.adam_diapers_today_wet",
        "sensor.adam_last_temperature",
        "sensor.adam_weight",
        "sensor.adam_height",
        "sensor.adam_teeth_erupted",
        "sensor.adam_last_daily_note",
    ):
        assert entity_id in states, entity_id


async def test_selected_baby_is_the_active_one(hass, monkeypatch):
    entry = await setup_entry(hass, monkeypatch)
    coordinator = entry.runtime_data.coordinator
    assert list(coordinator.data.babies) == [ADAM["uid"]]


async def test_baby_option_override_narrows_the_selection(hass, monkeypatch):
    entry = await setup_entry(hass, monkeypatch, **{CONF_BABIES: ["someone-else"]})
    # The entry selects a uid the account does not have; we fall back to all
    # babies rather than creating an entry with no devices at all.
    assert list(entry.runtime_data.coordinator.data.babies) == [ADAM["uid"]]


async def test_sensor_values_from_the_fetched_rows(hass, monkeypatch):
    await setup_entry(hass, monkeypatch)
    assert hass.states.get("sensor.adam_naps_today").state == "1"
    assert hass.states.get("sensor.adam_bottle_volume_today").state == "150.0"
    assert hass.states.get("sensor.adam_diapers_today_wet").state == "1"
    assert hass.states.get("sensor.adam_teeth_erupted").state == "1"
    assert hass.states.get("sensor.adam_last_daily_note").state == "all good"
    assert hass.states.get("sensor.adam_weight").state == "9.8"
    assert hass.states.get("binary_sensor.adam_sleeping_now").state == "off"


async def test_prediction_sensors_are_not_unavailable_for_adam(hass, monkeypatch):
    await setup_entry(hass, monkeypatch)
    for entity_id in (
        "sensor.adam_next_nap_starts",
        "sensor.adam_next_nap_wake_up",
        "sensor.adam_predicted_bedtime",
        "sensor.adam_predicted_morning_wake_up",
    ):
        state = hass.states.get(entity_id)
        assert state is not None
        assert state.state != "unavailable", entity_id


async def test_sleeping_now_turns_on_for_a_running_timer(hass, monkeypatch):
    running = {**ACTIVITIES[0], "endMillis": 0, "inProgress": 1}

    class RunningApi(FakeApi):
        async def async_list_activities_since(self, session, baby_uid, since, limit=None):
            return [dict(running)]

    monkeypatch.setattr("custom_components.baby_daybook.BabyDaybookApi", RunningApi)
    entry = MockConfigEntry(
        domain=DOMAIN,
        title="noam@example.com",
        data={CONF_REFRESH_TOKEN: "r", CONF_USER_ID: "u", CONF_BABIES: [ADAM["uid"]]},
    )
    entry.add_to_hass(hass)
    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()

    state = hass.states.get("binary_sensor.adam_sleeping_now")
    assert state.state == "on"
    assert state.attributes["sleep_kind"] in ("nap", "night")
    assert state.attributes["asleep_since"] is not None
    assert state.attributes["next_nap_wake_up"] is not None


async def test_unload_entry(hass, monkeypatch):
    entry = await setup_entry(hass, monkeypatch)
    assert await hass.config_entries.async_unload(entry.entry_id)
    await hass.async_block_till_done()
    # HA 2026.10 leaves a restored "unavailable" placeholder for an entity that
    # is still in the entity registry, instead of deleting its state outright
    # (Entity.async_remove -> registry_entry.write_unavailable_state).
    state = hass.states.get("binary_sensor.adam_sleeping_now")
    assert state is None or state.state == "unavailable"


async def test_diagnostics_redact_secrets(hass, monkeypatch):
    from custom_components.baby_daybook.diagnostics import (
        async_get_config_entry_diagnostics,
    )

    entry = await setup_entry(hass, monkeypatch)
    diagnostics = await async_get_config_entry_diagnostics(hass, entry)

    assert diagnostics["entry"]["has_refresh_token"] is True
    assert diagnostics["entry"]["email"] == "n***@example.com"
    dumped = str(diagnostics)
    assert "refresh-token" not in dumped
    assert "noam@example.com" not in dumped
    # The prediction input/output is the point of the dump.
    baby = diagnostics["babies"][0]
    assert baby["prediction_input"]["sleepPredictionNapCount"] == 1
    assert baby["prediction_output"]["ageMonths"] is not None
    assert baby["prediction_output"]["sleeps"]


async def test_activities_are_polled_with_a_backfill_cursor(hass, monkeypatch):
    FakeApi.instances.clear()
    await setup_entry(hass, monkeypatch)
    api = FakeApi.instances[-1]
    assert api.calls, "expected at least one activity query"
    _, baby_uid, since, limit = api.calls[0]
    assert baby_uid == ADAM["uid"]
    assert since > 0  # backfilled relative to now, not from epoch
    assert limit is not None
