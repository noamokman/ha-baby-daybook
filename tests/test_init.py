"""End-to-end setup: coordinator, devices and entities."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from typing import ClassVar
from zoneinfo import ZoneInfo

from homeassistant.config_entries import ConfigEntryState
from homeassistant.const import EVENT_STATE_CHANGED
from homeassistant.core import Event, callback
from homeassistant.data_entry_flow import FlowResultType
from homeassistant.helpers import issue_registry as ir
from homeassistant.util import dt as dt_util
from pytest_homeassistant_custom_component.common import MockConfigEntry

from custom_components.baby_daybook.api import (
    ActionPage,
    ActionPosition,
    BabyDaybookAuthError,
    BabyDaybookConnectionError,
    BabyDaybookPermissionError,
    BabyDaybookSession,
)
from custom_components.baby_daybook.const import (
    CONF_ALL_BABIES,
    CONF_BABIES,
    CONF_EMAIL,
    CONF_POLL_INTERVAL,
    CONF_REFRESH_TOKEN,
    CONF_USER_ID,
    DOMAIN,
    QUERY_PAGE_SIZE,
    SVT_CURSOR_OVERLAP,
)
from custom_components.baby_daybook.coordinator import (
    BabyData,
    BabyDaybookCoordinator,
)
from custom_components.baby_daybook.diagnostics import (
    async_get_config_entry_diagnostics,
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


def _svt(millis_value: int) -> datetime:
    """A row's server write time, taken from its start so fixtures stay fixed."""
    return datetime.fromtimestamp(millis_value / 1000, tz=UTC)


def _row_path(baby_uid: str, row: dict) -> str:
    """Where a fixture row lives in the collection, as the client sees it."""
    return f"babyData/babyUid_{baby_uid}/dailyActions/{row['uid']}"


def _position_of(baby_uid: str, row: dict) -> ActionPosition:
    return ActionPosition(svt=row["svt"], path=_row_path(baby_uid, row))


def change_page(rows, baby_uid, since, position, limit=None):
    """The client's incremental read, at fake scale.

    The same two modes it has: a time anchor starts a walk, a position continues
    one. A fake that only ever filters by time cannot show what a position buys —
    rows a bulk rewrite shares one ``svt`` with would look like they arrive on
    every poll, which is exactly the cost this models.
    """
    ordered = sorted(rows, key=lambda row: (row["svt"], _row_path(baby_uid, row)))
    if position is not None:
        wanted = [
            row
            for row in ordered
            if (row["svt"], _row_path(baby_uid, row)) > (position.svt, position.path)
        ]
    else:
        wanted = [row for row in ordered if row["svt"] > since]
    page = wanted if limit is None else wanted[:limit]
    return ActionPage(
        [dict(row) for row in page],
        _position_of(baby_uid, page[-1]) if page else position,
    )


def with_svt(rows: list[dict]) -> list[dict]:
    """Rows as the backend stores them: each carries `svt`, its last write time."""
    return [{**row, "svt": _svt(int(row["startMillis"]))} for row in rows]


def after_everything_held(rows: list[dict]) -> datetime:
    """A write timestamp newer than every row the test is already holding."""
    return max(row["svt"] for row in rows) + timedelta(minutes=1)


def soft_delete(rows: list[dict], uid: str) -> None:
    """Delete a row the way the app does: kept in the collection, flagged, with a
    new write time — which is what lets a poll notice the removal at all."""
    stamp = after_everything_held(rows)
    for row in rows:
        if row["uid"] == uid:
            row["deleted"] = 1
            row["svt"] = stamp


def cannot_read_key(uid: str, user_id: str = "user-123") -> str:
    """The repair notice's issue id: one per account AND baby."""
    return f"cannot_read_baby_{user_id}_{uid}"


ACTIVITIES = with_svt(
    [
        {"uid": "a1", "type": "sleeping", "startMillis": millis(9, 0), "endMillis": millis(10, 30)},
        {"uid": "a2", "type": "bottle", "startMillis": millis(11, 0), "endMillis": millis(11, 15),
         "amount": 150, "amountUnit": "ml"},
        {"uid": "a3", "type": "diaper_change", "startMillis": millis(11, 30),
         "endMillis": millis(11, 31), "pee": 1, "poo": 0},
    ]
)


class FakeApi:
    """Stands in for BabyDaybookApi: no HTTP, deterministic rows.

    It models the two reads the coordinator makes — one full listing of the log
    per baby, then `svt` increments — so a test can tell them apart.
    """

    instances: ClassVar[list[FakeApi]] = []
    # The babies on the account. Membership discovery and profile reads are the
    # two halves the coordinator uses, so the fake models both.
    babies: ClassVar[list[dict]] = [dict(ADAM)]

    def __init__(self, *args, **kwargs):
        self.listing_calls: list[str] = []
        self.changed_calls: list[tuple[str, datetime | None]] = []
        self.changed_positions: list = []
        self.changed_row_counts: list[int] = []
        self.growth_calls = 0
        self.collection_calls = 0
        self.profile_calls: list[str] = []
        # Every write this fake was asked to make: the document path, the fields,
        # and whether it was masked or asserted to be a create. A refusal that
        # still wrote would show up here, which is why the tests assert on this
        # rather than only on the end state.
        self.commits: list[tuple[str, dict]] = []
        FakeApi.instances.append(self)

    async def async_commit(
        self, session, document_path, record, *, merge=True, exists=None
    ):
        """Record a write rather than sending it."""
        self.commits.append(
            (document_path, {"fields": dict(record), "merge": merge, "exists": exists})
        )
        return {"writeResults": [{"updateTime": "2026-12-31T00:00:00Z"}]}

    async def async_list_baby_uids(self, session):
        return [str(baby["uid"]) for baby in self.babies]

    async def async_get_baby(self, session, baby_uid):
        self.profile_calls.append(baby_uid)
        for baby in self.babies:
            if str(baby["uid"]) == baby_uid:
                return dict(baby)
        return None

    async def async_list_babies(self, session):
        self.collection_calls += 1
        return [dict(baby) for baby in self.babies]

    async def async_list_actions(self, session, baby_uid):
        self.listing_calls.append(baby_uid)
        return [dict(row) for row in ACTIVITIES]

    async def async_list_actions_changed_since(
        self, session, baby_uid, since=None, *, position=None, limit=None
    ):
        self.changed_calls.append((baby_uid, since))
        self.changed_positions.append(position)
        page = change_page(ACTIVITIES, baby_uid, since, position, limit)
        self.changed_row_counts.append(len(page.rows))
        return page

    async def async_list_growth(self, session, baby_uid):
        self.growth_calls += 1
        return [{"uid": "g1", "dateMillis": millis(8, 0), "weight": 9.8, "height": 78.5}]

    async def async_list_collection(self, session, path):
        self.collection_calls += 1
        if path.endswith("teething"):
            return [{"id": "t1", "data": {"uid": "t1", "erupted": 1}}]
        if path.endswith("dailyNotes"):
            return [{"id": "20261225", "data": {"uid": "20261225", "note": "all good"}}]
        return []


async def setup_entry(
    hass, monkeypatch, api_class=FakeApi, *, options=None, **data_overrides
):
    # The integration derives "today" and the sleep schedule from Home
    # Assistant's configured time zone (see sleep.py's module docstring). The
    # fixture data is Jerusalem-local, so configure HA to match.
    await hass.config.async_set_time_zone("Asia/Jerusalem")
    monkeypatch.setattr("custom_components.baby_daybook.BabyDaybookApi", api_class)
    entry = MockConfigEntry(
        domain=DOMAIN,
        title="noam@example.com",
        data={
            CONF_REFRESH_TOKEN: "refresh-token",
            CONF_USER_ID: "user-123",
            CONF_BABIES: [ADAM["uid"]],
            **data_overrides,
        },
        # Options the entry starts with — `enable_writes` lives here, not in the
        # data, so a test that wants writes has to say so explicitly. That is the
        # point of the gate: the default entry cannot write.
        options=dict(options or {}),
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


async def test_a_stale_selection_serves_nothing_rather_than_widening(hass, monkeypatch):
    """An unknown selection is not "every baby", and not a failed poll either.

    Committing the empty set is what keeps the last payload from surviving: a
    failed update leaves Home Assistant — and a diagnostics download — holding the
    child the account no longer lists.
    """
    FakeApi.instances.clear()
    await hass.config.async_set_time_zone("Asia/Jerusalem")
    monkeypatch.setattr("custom_components.baby_daybook.BabyDaybookApi", FakeApi)
    entry = MockConfigEntry(
        domain=DOMAIN,
        title="noam@example.com",
        data={CONF_REFRESH_TOKEN: "r", CONF_USER_ID: "user-123", CONF_BABIES: ["someone-else"]},
    )
    entry.add_to_hass(hass)

    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()
    assert entry.runtime_data.coordinator.data.babies == {}
    # Nobody else's data was collected on the way.
    api = FakeApi.instances[-1]
    assert api.listing_calls == [] and api.changed_calls == []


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
        async def async_list_actions(self, session, baby_uid):
            return [dict(running)]

    # The fixture rows are Jerusalem-local; HA's own time zone decides which day
    # they fall in, so it has to match (setup_entry does the same).
    await hass.config.async_set_time_zone("Asia/Jerusalem")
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
    # Personal data goes too: identifiers, names and free-text notes must not
    # end up in a file that gets attached to a public issue.
    assert "adam0001" not in dumped
    assert "Adam" not in dumped
    assert diagnostics["entry"]["selected_babies"] == "**REDACTED**"
    # The prediction input/output is the point of the dump.
    baby = diagnostics["babies"][0]
    assert baby["baby_uid"] == "**REDACTED**"
    assert baby["profile"]["name"] == "**REDACTED**"
    assert baby["prediction_input"]["sleepPredictionNapCount"] == 1
    assert baby["prediction_output"]["ageMonths"] is not None
    assert baby["prediction_output"]["sleeps"]


async def test_the_log_is_listed_once_and_then_followed_by_svt(hass, monkeypatch):
    """The first read lists the collection; later polls only ask for writes."""
    FakeApi.instances.clear()
    entry = await setup_entry(hass, monkeypatch)
    api = FakeApi.instances[-1]
    assert api.listing_calls == [ADAM["uid"]]
    assert api.changed_calls == []

    await _refresh(entry, hass)

    # The collection is not listed again on a plain poll, and the incremental
    # read reaches back a little from the newest write held rather than from
    # epoch or from a start-time cursor.
    assert api.listing_calls == [ADAM["uid"]]
    assert len(api.changed_calls) == 1
    baby_uid, since = api.changed_calls[0]
    newest = max(row["svt"] for row in ACTIVITIES)
    assert baby_uid == ADAM["uid"]
    assert newest - SVT_CURSOR_OVERLAP <= since <= newest


async def test_polling_keeps_the_cursor_and_the_metadata_cache(hass, monkeypatch):
    """A poll must continue from the last one, not start over every time."""
    FakeApi.instances.clear()
    entry = await setup_entry(hass, monkeypatch)
    coordinator = entry.runtime_data.coordinator
    api = FakeApi.instances[-1]
    metadata_calls = (api.growth_calls, api.collection_calls)

    await coordinator.async_refresh()
    await hass.async_block_till_done()

    assert len(api.changed_calls) == 1
    # The incremental read only asks for writes since the newest row held, rewound
    # a little: the 9:00 sleep is not re-read by an 11:30 poll.
    assert api.changed_row_counts[0] < len(ACTIVITIES)
    # Growth, teething and daily notes are cached between metadata refreshes.
    assert (api.growth_calls, api.collection_calls) == metadata_calls


async def test_token_rotation_does_not_reload_the_entry(hass, monkeypatch):
    """Persisting a rotated refresh token is not a configuration change."""
    entry = await setup_entry(hass, monkeypatch)
    coordinator = entry.runtime_data.coordinator

    hass.config_entries.async_update_entry(
        entry, data={**entry.data, CONF_REFRESH_TOKEN: "rotated-token"}
    )
    await hass.async_block_till_done()

    assert entry.data[CONF_REFRESH_TOKEN] == "rotated-token"
    # Same objects: no reload tore the integration down.
    assert entry.runtime_data.coordinator is coordinator


async def test_changed_options_do_reload_the_entry(hass, monkeypatch):
    entry = await setup_entry(hass, monkeypatch)
    coordinator = entry.runtime_data.coordinator

    hass.config_entries.async_update_entry(entry, options={CONF_POLL_INTERVAL: 120})
    await hass.async_block_till_done()

    assert entry.runtime_data.coordinator is not coordinator
    assert entry.runtime_data.coordinator.update_interval.total_seconds() == 120


async def test_long_daily_note_keeps_the_state_bounded(hass, monkeypatch):
    long_note = "note-" * 80  # 400 characters: past Home Assistant's 255 limit

    class NoteApi(FakeApi):
        async def async_list_collection(self, session, path):
            if path.endswith("dailyNotes"):
                return [{"id": "20261225", "data": {"uid": "20261225", "note": long_note}}]
            return await super().async_list_collection(session, path)

    await setup_entry(hass, monkeypatch, api_class=NoteApi)

    state = hass.states.get("sensor.adam_last_daily_note")
    assert state.state != "unknown"
    assert len(state.state) <= 255
    assert state.attributes["full_note"] == long_note


async def test_options_flow_offers_every_baby_on_the_account(hass, monkeypatch):
    class TwoBabyApi(FakeApi):
        babies: ClassVar[list[dict]] = [dict(ADAM), dict(OREN)]

    entry = await setup_entry(hass, monkeypatch, api_class=TwoBabyApi)
    assert list(entry.runtime_data.coordinator.data.babies) == [ADAM["uid"]]

    result = await hass.config_entries.options.async_init(entry.entry_id)
    values = {
        option["value"]
        for option in _selector(result["data_schema"], CONF_BABIES).config["options"]
    }
    assert values == {ADAM["uid"], OREN["uid"]}


def _selector(schema, key):
    return next(value for marker, value in schema.schema.items() if str(marker) == key)


class MutableApi(FakeApi):
    """FakeApi whose log the test can edit, soft-delete or extend between polls."""

    rows: ClassVar[list[dict]] = []

    async def async_list_actions(self, session, baby_uid):
        self.listing_calls.append(baby_uid)
        return [dict(row) for row in self.rows]

    async def async_list_actions_changed_since(
        self, session, baby_uid, since=None, *, position=None, limit=None
    ):
        self.changed_calls.append((baby_uid, since))
        self.changed_positions.append(position)
        page = change_page(self.rows, baby_uid, since, position, limit)
        self.changed_row_counts.append(len(page.rows))
        return page


async def _refresh(entry, hass):
    await entry.runtime_data.coordinator.async_refresh()
    await hass.async_block_till_done()


async def test_a_row_deleted_in_the_app_leaves_the_summaries(hass, monkeypatch):
    """A soft delete must reach HA on the next poll, not on the next reload."""
    MutableApi.rows[:] = [dict(row) for row in ACTIVITIES]
    entry = await setup_entry(hass, monkeypatch, api_class=MutableApi)
    assert hass.states.get("sensor.adam_bottle_volume_today").state == "150.0"

    # The app deletes the bottle: the row stays in the collection, flagged
    # deleted, with a write time an `svt` poll picks up — the old start-time
    # cursor could never have asked for a row this old again.
    soft_delete(MutableApi.rows, "a2")
    await _refresh(entry, hass)

    babies = entry.runtime_data.coordinator.data.babies
    assert [row["uid"] for row in babies[ADAM["uid"]].activities] == ["a1", "a3"]
    assert hass.states.get("sensor.adam_bottle_volume_today").state in ("0.0", "0")


async def test_a_row_edited_in_the_app_replaces_the_held_one(hass, monkeypatch):
    """A corrected end time arrives with a new write time, whatever its start."""
    MutableApi.rows[:] = [dict(row) for row in ACTIVITIES]
    entry = await setup_entry(hass, monkeypatch, api_class=MutableApi)
    before = hass.states.get("sensor.adam_sleep_today").state

    stamp = after_everything_held(MutableApi.rows)
    for row in MutableApi.rows:
        if row["uid"] == "a1":
            row["endMillis"] = millis(11, 0)  # the nap was 30 minutes longer
            row["svt"] = stamp
    await _refresh(entry, hass)

    assert hass.states.get("sensor.adam_sleep_today").state != before
    held = entry.runtime_data.coordinator.data.babies[ADAM["uid"]].activities
    assert next(row for row in held if row["uid"] == "a1")["endMillis"] == millis(11, 0)


async def test_a_log_emptied_in_the_app_clears_the_held_rows(hass, monkeypatch):
    """Every row soft-deleted at once leaves nothing held."""
    MutableApi.rows[:] = [dict(row) for row in ACTIVITIES]
    entry = await setup_entry(hass, monkeypatch, api_class=MutableApi)
    assert entry.runtime_data.coordinator.data.babies[ADAM["uid"]].activities

    stamp = after_everything_held(MutableApi.rows)
    for row in MutableApi.rows:
        row["deleted"] = 1
        row["svt"] = stamp
    await _refresh(entry, hass)

    assert entry.runtime_data.coordinator.data.babies[ADAM["uid"]].activities == []


async def test_the_daily_re_list_catches_a_row_that_left_without_a_write(hass, monkeypatch):
    """The once-a-day listing is the safety net for a row that vanishes silently."""
    MutableApi.rows[:] = [dict(row) for row in ACTIVITIES]
    entry = await setup_entry(hass, monkeypatch, api_class=MutableApi)
    coordinator = entry.runtime_data.coordinator
    api = MutableApi.instances[-1]
    assert api.listing_calls == [ADAM["uid"]]

    MutableApi.rows[:] = [row for row in MutableApi.rows if row["uid"] != "a2"]
    await _refresh(entry, hass)
    # Nothing announced the removal, so the incremental read cannot see it yet,
    # and the daily listing does not run early.
    assert [row["uid"] for row in coordinator.data.babies[ADAM["uid"]].activities] == [
        "a1", "a2", "a3",
    ]
    assert api.listing_calls == [ADAM["uid"]]

    coordinator.data.babies[ADAM["uid"]].log_listed_at -= timedelta(hours=25)
    await _refresh(entry, hass)

    assert api.listing_calls == [ADAM["uid"], ADAM["uid"]]
    assert [row["uid"] for row in coordinator.data.babies[ADAM["uid"]].activities] == ["a1", "a3"]


async def test_rows_older_than_the_retention_window_are_not_held(hass, monkeypatch):
    """The held log is bounded: the app's whole history is not kept in memory."""
    MutableApi.rows[:] = with_svt(
        [
            {
                "uid": "old",
                "type": "bottle",
                "startMillis": millis(9, 0) - 30 * 86_400_000,
                "endMillis": millis(9, 15) - 30 * 86_400_000,
                "amount": 100,
                "amountUnit": "ml",
            },
            *ACTIVITIES,
        ]
    )
    entry = await setup_entry(hass, monkeypatch, api_class=MutableApi)

    uids = [row["uid"] for row in entry.runtime_data.coordinator.data.babies[ADAM["uid"]].activities]
    assert "old" not in uids
    assert uids == ["a1", "a2", "a3"]


async def test_bottle_volume_declares_its_daily_reset(hass, monkeypatch):
    """A daily total needs its reset time, or statistics read midnight as a drop."""
    await setup_entry(hass, monkeypatch)

    state = hass.states.get("sensor.adam_bottle_volume_today")
    assert state.attributes["state_class"] == "total"
    reset = datetime.fromisoformat(state.attributes["last_reset"])
    assert (reset.hour, reset.minute, reset.second) == (0, 0, 0)
    assert reset.date() == datetime.now(TZ).date()


async def test_daily_reset_follows_the_day_the_total_was_computed_for(hass, monkeypatch):
    """A refresh that crosses midnight still publishes the day it started in."""
    frozen = (datetime.now(TZ) - timedelta(days=1)).replace(
        hour=23, minute=59, second=30, microsecond=0
    )

    class FrozenTime:
        """Only the coordinator's view of the clock: yesterday, 30s before midnight."""

        DEFAULT_TIME_ZONE = dt_util.DEFAULT_TIME_ZONE

        @staticmethod
        def now() -> datetime:
            return frozen

    monkeypatch.setattr(
        "custom_components.baby_daybook.coordinator.dt_util", FrozenTime
    )
    await setup_entry(hass, monkeypatch)

    state = hass.states.get("sensor.adam_bottle_volume_today")
    # Home Assistant serializes the attribute with its own offset, so compare the
    # instant in the local zone: it must be the frozen day's midnight, and with a
    # clock-based reset it would be today's.
    reset = datetime.fromisoformat(state.attributes["last_reset"])
    assert reset.astimezone(TZ) == frozen.replace(hour=0, minute=0, second=0, microsecond=0)
    assert reset.astimezone(TZ).date() != datetime.now(TZ).date()


async def test_options_saved_during_setup_are_not_lost(hass, monkeypatch):
    """Options saved while the first refresh is in flight must still take effect."""
    saved: list[bool] = []

    class SavingApi(FakeApi):
        async def async_list_baby_uids(self, session):
            # Same effect as the options dialog saving mid-setup: an update that
            # lands before the entry registered its update listener.
            if not saved:
                saved.append(True)
                hass.config_entries.async_update_entry(entry, options={CONF_POLL_INTERVAL: 120})
            return await super().async_list_baby_uids(session)

    await hass.config.async_set_time_zone("Asia/Jerusalem")
    monkeypatch.setattr("custom_components.baby_daybook.BabyDaybookApi", SavingApi)
    entry = MockConfigEntry(
        domain=DOMAIN,
        title="noam@example.com",
        data={CONF_REFRESH_TOKEN: "r", CONF_USER_ID: "u", CONF_BABIES: [ADAM["uid"]]},
    )
    entry.add_to_hass(hass)
    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()

    assert entry.options[CONF_POLL_INTERVAL] == 120
    # The reload ran: the coordinator now runs the options the entry holds.
    assert entry.runtime_data.coordinator.update_interval.total_seconds() == 120


TALIA = {
    "uid": "talia0003",
    "name": "Talia",
    "birthdayMillis": int(datetime(2025, 12, 1, tzinfo=TZ).timestamp() * 1000),
    "isPremature": False,
    "sleepPredictionNapCount": 3,
}

OREN = {
    "uid": "oren0002",
    "name": "Oren",
    "birthdayMillis": int(datetime(2025, 12, 1, tzinfo=TZ).timestamp() * 1000),
}


async def test_only_the_selected_babies_profiles_are_read(hass, monkeypatch):
    """An unselected baby's profile is never read, so it cannot fail the poll."""

    class TwoBabyApi(FakeApi):
        babies: ClassVar[list[dict]] = [dict(ADAM), dict(OREN)]

    FakeApi.instances.clear()
    await setup_entry(hass, monkeypatch, api_class=TwoBabyApi)
    api = TwoBabyApi.instances[-1]

    assert api.profile_calls == [ADAM["uid"]]


async def test_a_baby_the_account_cannot_read_is_dropped_not_cached(hass, monkeypatch):
    """A permission denial is final: the cached payload is not served for it."""

    class DeniedApi(FakeApi):
        babies: ClassVar[list[dict]] = [dict(ADAM), dict(OREN)]
        denied = False

        async def async_get_baby(self, session, baby_uid):
            if self.denied and baby_uid == OREN["uid"]:
                raise BabyDaybookPermissionError(
                    "Firestore said no", status=403, code="PERMISSION_DENIED"
                )
            return await super().async_get_baby(session, baby_uid)

    entry = await setup_entry(hass, monkeypatch, api_class=DeniedApi, **{CONF_BABIES: []})
    assert hass.states.get("sensor.oren_age_months").state != "unavailable"

    DeniedApi.denied = True
    await _refresh(entry, hass)

    coordinator = entry.runtime_data.coordinator
    assert coordinator.last_update_success is True
    assert set(coordinator.data.babies) == {ADAM["uid"]}
    # Gone unavailable rather than serving a reading the app will not confirm.
    assert hass.states.get("sensor.oren_age_months").state == "unavailable"
    assert hass.states.get("sensor.adam_bottle_volume_today").state == "150.0"

    # ...and it comes back by itself once the account may read it again.
    DeniedApi.denied = False
    await _refresh(entry, hass)
    assert hass.states.get("sensor.oren_age_months").state != "unavailable"


async def test_a_metadata_failure_keeps_the_activities_already_reconciled(hass, monkeypatch):
    """A row the app deleted must not come back when the metadata read fails."""

    class MutableMetadataApi(MutableApi):
        metadata_broken = False

        async def async_list_growth(self, session, baby_uid):
            if self.metadata_broken:
                raise BabyDaybookConnectionError("Firestore is unhappy")
            return await super().async_list_growth(session, baby_uid)

    MutableApi.rows[:] = [dict(row) for row in ACTIVITIES]
    entry = await setup_entry(hass, monkeypatch, api_class=MutableMetadataApi, **{CONF_BABIES: []})
    assert hass.states.get("sensor.adam_bottle_volume_today").state == "150.0"

    # The metadata cache is due again, and the app has deleted the bottle.
    baby = entry.runtime_data.coordinator.data.babies[ADAM["uid"]]
    baby.metadata_fetched_at = None
    MutableMetadataApi.metadata_broken = True
    soft_delete(MutableApi.rows, "a2")
    await _refresh(entry, hass)

    coordinator = entry.runtime_data.coordinator
    adam = hass.states.get("sensor.adam_bottle_volume_today")
    assert coordinator.last_update_success is True
    # The deletion landed even though the metadata read failed...
    assert [row["uid"] for row in coordinator.data.babies[ADAM["uid"]].activities] == ["a1", "a3"]
    assert adam.state in ("0.0", "0")
    # ...and the payload says the half that was kept is behind.
    assert adam.attributes["data_stale"] is True


async def test_a_first_refresh_that_reads_no_baby_at_all_is_retried(hass, monkeypatch):
    """Nothing readable means the entry has no devices to offer: retry."""

    class BrokenApi(FakeApi):
        async def async_get_baby(self, session, baby_uid):
            raise BabyDaybookConnectionError("Firestore is unhappy")

    await hass.config.async_set_time_zone("Asia/Jerusalem")
    monkeypatch.setattr("custom_components.baby_daybook.BabyDaybookApi", BrokenApi)
    entry = MockConfigEntry(
        domain=DOMAIN,
        title="noam@example.com",
        data={CONF_REFRESH_TOKEN: "r", CONF_USER_ID: "u", CONF_BABIES: [ADAM["uid"]]},
    )
    entry.add_to_hass(hass)

    assert await hass.config_entries.async_setup(entry.entry_id) is False
    await hass.async_block_till_done()
    assert entry.state is ConfigEntryState.SETUP_RETRY


async def test_a_baby_whose_read_fails_is_served_when_it_recovers(hass, monkeypatch):
    """A child that cannot be read is not a reason to withhold the other child.

    Both platforms register the babies they are handed, so the child that only
    becomes readable later gets its entities on the poll that reads it.
    """

    class RecoveringApi(FakeApi):
        babies: ClassVar[list[dict]] = [dict(ADAM), dict(OREN)]
        broken = True

        async def async_get_baby(self, session, baby_uid):
            if self.broken and baby_uid == OREN["uid"]:
                raise BabyDaybookConnectionError("Firestore is unhappy")
            return await super().async_get_baby(session, baby_uid)

    entry = await setup_entry(hass, monkeypatch, api_class=RecoveringApi, **{CONF_BABIES: []})

    assert hass.states.get("sensor.adam_bottle_volume_today").state == "150.0"
    assert hass.states.get("sensor.oren_age_months") is None

    RecoveringApi.broken = False
    await _refresh(entry, hass)

    assert hass.states.get("sensor.oren_age_months").state != "unavailable"
    assert hass.states.get("binary_sensor.oren_sleeping_now").state != "unavailable"


async def test_a_failed_child_read_does_not_withhold_the_other_children(hass, monkeypatch):
    """A read that fails for one baby must not freeze the other baby's data."""

    class HalfBrokenRowsApi(FakeApi):
        babies: ClassVar[list[dict]] = [dict(ADAM), dict(OREN)]
        broken = False
        rows: ClassVar[list[dict]] = ACTIVITIES

        async def async_list_actions(self, session, baby_uid):
            if self.broken and baby_uid == OREN["uid"]:
                raise BabyDaybookConnectionError("Firestore is unhappy")
            self.listing_calls.append(baby_uid)
            return [dict(row) for row in self.rows]

        async def async_list_actions_changed_since(
            self, session, baby_uid, since=None, *, position=None, limit=None
        ):
            if self.broken and baby_uid == OREN["uid"]:
                raise BabyDaybookConnectionError("Firestore is unhappy")
            self.changed_calls.append((baby_uid, since))
            self.changed_positions.append(position)
            page = change_page(self.rows, baby_uid, since, position, limit)
            self.changed_row_counts.append(len(page.rows))
            return page

    entry = await setup_entry(
        hass, monkeypatch, api_class=HalfBrokenRowsApi, **{CONF_BABIES: []}
    )
    assert hass.states.get("sensor.adam_bottle_volume_today").state == "150.0"
    assert hass.states.get("sensor.oren_bottle_volume_today").state == "150.0"

    HalfBrokenRowsApi.rows = with_svt(
        [
            *ACTIVITIES,
            {"uid": "a4", "type": "bottle", "startMillis": millis(12, 0), "endMillis": millis(12, 10),
             "amount": 30, "amountUnit": "ml"},
        ]
    )
    HalfBrokenRowsApi.broken = True
    await _refresh(entry, hass)

    assert entry.runtime_data.coordinator.last_update_success is True
    # The readable child got the new row; the unreadable one keeps what it had.
    adam = hass.states.get("sensor.adam_bottle_volume_today")
    oren = hass.states.get("sensor.oren_bottle_volume_today")
    assert adam.state == "180.0"
    assert oren.state == "150.0"
    # ...and says so: a held payload must not look like a fresh reading.
    assert adam.attributes["data_stale"] is False
    assert adam.attributes["data_stale_since"] is None
    assert oren.attributes["data_stale"] is True
    assert oren.attributes["data_stale_since"] is not None
    assert hass.states.get("binary_sensor.oren_sleeping_now").attributes["data_stale"] is True

    # A second failed poll does not restart the clock: the timestamp says when
    # the held payload *started* being held.
    held_since = oren.attributes["data_stale_since"]
    await _refresh(entry, hass)
    oren = hass.states.get("sensor.oren_bottle_volume_today")
    assert oren.attributes["data_stale"] is True
    assert oren.attributes["data_stale_since"] == held_since
    assert oren.state == "150.0"

    # The flag clears as soon as a poll reads the child again.
    HalfBrokenRowsApi.broken = False
    await _refresh(entry, hass)
    oren = hass.states.get("sensor.oren_bottle_volume_today")
    assert oren.state == "180.0"
    assert oren.attributes["data_stale"] is False
    assert oren.attributes["data_stale_since"] is None


async def test_a_failed_profile_read_keeps_the_held_baby(hass, monkeypatch):
    """A profile that cannot be read is not a removal: keep serving the baby."""

    class FlakyApi(FakeApi):
        broken = False

        async def async_get_baby(self, session, baby_uid):
            if self.broken:
                raise BabyDaybookConnectionError("Firestore is unhappy")
            return await super().async_get_baby(session, baby_uid)

    entry = await setup_entry(hass, monkeypatch, api_class=FlakyApi)
    assert hass.states.get("sensor.adam_bottle_volume_today").state == "150.0"

    FlakyApi.broken = True
    await _refresh(entry, hass)

    coordinator = entry.runtime_data.coordinator
    assert coordinator.last_update_success is True
    assert ADAM["uid"] in coordinator.data.babies
    assert coordinator.data.babies[ADAM["uid"]].name == "Adam"
    assert hass.states.get("sensor.adam_bottle_volume_today").state == "150.0"


async def test_a_baby_that_appears_later_gets_entities(hass, monkeypatch):
    """A baby published after setup must not wait for a reload to be visible."""

    class GrowingApi(FakeApi):
        babies: ClassVar[list[dict]] = [dict(ADAM)]

    entry = await setup_entry(hass, monkeypatch, api_class=GrowingApi, **{CONF_BABIES: []})
    assert hass.states.get("sensor.oren_age_months") is None

    GrowingApi.babies = [dict(ADAM), dict(OREN)]
    await _refresh(entry, hass)

    # Registered *and* served: a state that stayed unavailable would pass an
    # existence check.
    assert hass.states.get("sensor.oren_age_months").state != "unavailable"
    assert hass.states.get("binary_sensor.oren_sleeping_now").state != "unavailable"
    # The baby that was there all along keeps its entities.
    assert hass.states.get("sensor.adam_bottle_volume_today").state == "150.0"


async def test_the_options_flow_can_fix_a_stale_selection(hass, monkeypatch):
    """The picker works when the entry is not running — the case that needs it."""

    class AccountApi:
        def __init__(self, *args, **kwargs):
            pass

        async def async_list_babies(self, session):
            return [dict(ADAM), dict(OREN)]

    monkeypatch.setattr(
        "custom_components.baby_daybook.config_flow.BabyDaybookApi", AccountApi
    )
    entry = MockConfigEntry(
        domain=DOMAIN,
        unique_id="user-123",
        data={CONF_EMAIL: "noam@example.com", CONF_REFRESH_TOKEN: "r",
              CONF_USER_ID: "user-123", CONF_BABIES: ["gone0001"]},
    )
    entry.add_to_hass(hass)

    result = await hass.config_entries.options.async_init(entry.entry_id)
    assert result["type"] is FlowResultType.FORM
    values = {
        option["value"]
        for option in _selector(result["data_schema"], CONF_BABIES).config["options"]
    }
    assert values == {ADAM["uid"], OREN["uid"]}


async def test_a_denial_at_setup_serves_nothing_at_all(hass, monkeypatch):
    """A child the account refuses to confirm must not be exposed on the way in."""

    class DeniedApi(FakeApi):
        async def async_get_baby(self, session, baby_uid):
            raise BabyDaybookPermissionError("no", status=403, code="PERMISSION_DENIED")

    entry = await setup_entry(hass, monkeypatch, api_class=DeniedApi)
    coordinator = entry.runtime_data.coordinator

    assert coordinator.last_update_success is True
    assert coordinator.data.babies == {}
    assert hass.states.get("sensor.adam_bottle_volume_today") is None
    # The drop is not silent: a denial is a decision the account made, and it is
    # reported instead of leaving the integration with nothing and no reason.
    issue = ir.async_get(hass).issues[(DOMAIN, cannot_read_key(ADAM["uid"]))]
    assert issue.translation_key == "cannot_read_baby"
    assert issue.translation_placeholders["baby"] == ADAM["uid"]
    assert issue.severity == ir.IssueSeverity.ERROR


async def test_the_repair_issue_clears_when_the_baby_can_be_read_again(hass, monkeypatch):
    """Recovering clears the report, so it does not outlive the denial."""

    class DeniedUntilFixedApi(FakeApi):
        denied = True

        async def async_get_baby(self, session, baby_uid):
            if self.denied:
                raise BabyDaybookPermissionError("no", status=403, code="PERMISSION_DENIED")
            return await super().async_get_baby(session, baby_uid)

    key = (DOMAIN, cannot_read_key(ADAM["uid"]))
    entry = await setup_entry(hass, monkeypatch, api_class=DeniedUntilFixedApi)
    assert key in ir.async_get(hass).issues

    DeniedUntilFixedApi.denied = False
    await _refresh(entry, hass)

    assert key not in ir.async_get(hass).issues
    assert hass.states.get("sensor.adam_bottle_volume_today").state == "150.0"


async def test_a_denial_after_a_good_poll_stops_serving_the_cached_child(hass, monkeypatch):
    """The removal has to be published: Home Assistant keeps the old payload
    when an update fails, which would leave the denied child readable."""

    class DeniedOnDemandApi(FakeApi):
        denied = False

        async def async_get_baby(self, session, baby_uid):
            if self.denied:
                raise BabyDaybookPermissionError("no", status=403, code="PERMISSION_DENIED")
            return await super().async_get_baby(session, baby_uid)

    entry = await setup_entry(hass, monkeypatch, api_class=DeniedOnDemandApi)
    assert hass.states.get("sensor.adam_bottle_volume_today").state == "150.0"

    DeniedOnDemandApi.denied = True
    await _refresh(entry, hass)

    coordinator = entry.runtime_data.coordinator
    assert coordinator.last_update_success is True
    assert coordinator.data.babies == {}
    assert hass.states.get("sensor.adam_bottle_volume_today").state == "unavailable"

    # The account reading it again brings the child straight back.
    DeniedOnDemandApi.denied = False
    await _refresh(entry, hass)
    assert hass.states.get("sensor.adam_bottle_volume_today").state == "150.0"



async def test_following_every_baby_wins_over_a_narrow_selection(hass, monkeypatch):
    """The flag is the user's answer to "which babies", so it is not narrowed."""

    class TwoBabyApi(FakeApi):
        babies: ClassVar[list[dict]] = [dict(ADAM), dict(OREN)]

    entry = await setup_entry(
        hass,
        monkeypatch,
        api_class=TwoBabyApi,
        **{CONF_ALL_BABIES: True, CONF_BABIES: [ADAM["uid"]]},
    )

    assert set(entry.runtime_data.coordinator.data.babies) == {ADAM["uid"], OREN["uid"]}


async def test_the_last_selected_baby_leaving_membership_is_committed(hass, monkeypatch):
    """Discovery saying "not there any more" must reach the payload."""

    class LeavingApi(FakeApi):
        left = False

        async def async_list_baby_uids(self, session):
            if self.left:
                return []
            return await super().async_list_baby_uids(session)

    entry = await setup_entry(hass, monkeypatch, api_class=LeavingApi)
    assert hass.states.get("sensor.adam_bottle_volume_today").state == "150.0"

    LeavingApi.left = True
    await _refresh(entry, hass)

    coordinator = entry.runtime_data.coordinator
    assert coordinator.last_update_success is True
    assert coordinator.data.babies == {}
    assert hass.states.get("sensor.adam_bottle_volume_today").state == "unavailable"


async def test_a_failed_membership_read_still_retries(hass, monkeypatch):
    """An unanswered discovery is not a removal: the held payload survives."""

    class BlindApi(FakeApi):
        blind = False

        async def async_list_baby_uids(self, session):
            if self.blind:
                raise BabyDaybookConnectionError("Firestore is unhappy")
            return await super().async_list_baby_uids(session)

    entry = await setup_entry(hass, monkeypatch, api_class=BlindApi)

    BlindApi.blind = True
    await _refresh(entry, hass)

    coordinator = entry.runtime_data.coordinator
    assert coordinator.last_update_success is False
    assert ADAM["uid"] in coordinator.data.babies


async def test_diagnostics_report_the_effective_selection(hass, monkeypatch):
    """A legacy empty list follows every baby, and a download must say so."""
    entry = await setup_entry(hass, monkeypatch, **{CONF_BABIES: []})

    response = await async_get_config_entry_diagnostics(hass, entry)

    # The stored list is redacted; the effective answer is what matters here.
    assert response["entry"]["follow_every_baby"] is True


async def test_a_selection_narrowed_mid_setup_is_never_published(hass, monkeypatch):
    """The broader scope the first refresh ran with must not reach the platforms."""

    narrowed: list[bool] = []

    class NarrowingApi(FakeApi):
        babies: ClassVar[list[dict]] = [dict(ADAM), dict(OREN)]

        async def async_list_baby_uids(self, session):
            if not narrowed:
                narrowed.append(True)
                hass.config_entries.async_update_entry(
                    entry, data={**entry.data, CONF_BABIES: [ADAM["uid"]]}
                )
            return await super().async_list_baby_uids(session)

    # Watch publication, not just the end state: a regression that handed the
    # broad coordinator to the platforms and then reloaded with the narrower one
    # would leave the same final state behind.
    published: list[str] = []

    @callback
    def _record(event: Event) -> None:
        entity_id = str(event.data.get("entity_id", ""))
        if entity_id.startswith(("sensor.oren", "binary_sensor.oren")):
            published.append(entity_id)

    hass.bus.async_listen(EVENT_STATE_CHANGED, _record)

    await hass.config.async_set_time_zone("Asia/Jerusalem")
    monkeypatch.setattr("custom_components.baby_daybook.BabyDaybookApi", NarrowingApi)
    entry = MockConfigEntry(
        domain=DOMAIN,
        title="noam@example.com",
        data={
            CONF_REFRESH_TOKEN: "r",
            CONF_USER_ID: "u",
            CONF_BABIES: [ADAM["uid"], OREN["uid"]],
        },
    )
    entry.add_to_hass(hass)

    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()

    assert set(entry.runtime_data.coordinator.data.babies) == {ADAM["uid"]}
    # The unselected baby was never published at all, not merely removed after
    # the fact, and has no entity.
    assert published == []
    assert hass.states.get("sensor.oren_age_months") is None


async def test_a_child_the_account_dropped_is_not_kept_by_a_failed_read(hass, monkeypatch):
    """The removal is committed even when the child replacing it cannot be read."""

    class SwappedApi(FakeApi):
        babies: ClassVar[list[dict]] = [dict(ADAM), dict(OREN)]
        left = False
        broken = True

        async def async_list_baby_uids(self, session):
            # Adam left the account and Oren arrived — a child with no cache.
            return [OREN["uid"]] if self.left else [ADAM["uid"]]

        async def async_get_baby(self, session, baby_uid):
            if self.left and self.broken and baby_uid == OREN["uid"]:
                raise BabyDaybookConnectionError("Firestore is unhappy")
            return await super().async_get_baby(session, baby_uid)

    entry = await setup_entry(
        hass, monkeypatch, api_class=SwappedApi, **{CONF_ALL_BABIES: True, CONF_BABIES: []}
    )
    # A reading that does not depend on the day the suite runs: the fixture's
    # records are anchored to that day, so "today"'s bottle total is only
    # meaningful within it.
    assert hass.states.get("sensor.adam_age_months").state != "unavailable"

    SwappedApi.left = True
    await _refresh(entry, hass)

    coordinator = entry.runtime_data.coordinator
    # Adam is gone from the account, so a failed read for Oren must not hold his
    # data — or him — in place.
    assert coordinator.last_update_success is True
    assert coordinator.data.babies == {}
    assert hass.states.get("sensor.adam_bottle_volume_today").state == "unavailable"

    # The new child appears as soon as it can be read.
    SwappedApi.broken = False
    await _refresh(entry, hass)
    assert hass.states.get("sensor.oren_age_months").state != "unavailable"


async def test_a_selection_narrowed_during_forwarding_is_never_published(hass, monkeypatch):
    """A save landing while the platforms forward must create nothing for the old scope."""

    published: list[str] = []

    @callback
    def _record(event: Event) -> None:
        entity_id = str(event.data.get("entity_id", ""))
        if entity_id.startswith(("sensor.oren", "binary_sensor.oren")):
            published.append(entity_id)

    hass.bus.async_listen(EVENT_STATE_CHANGED, _record)

    class TwoBabyApi(FakeApi):
        babies: ClassVar[list[dict]] = [dict(ADAM), dict(OREN)]

    await hass.config.async_set_time_zone("Asia/Jerusalem")
    monkeypatch.setattr("custom_components.baby_daybook.BabyDaybookApi", TwoBabyApi)
    entry = MockConfigEntry(
        domain=DOMAIN,
        title="noam@example.com",
        data={
            CONF_REFRESH_TOKEN: "r",
            CONF_USER_ID: "u",
            CONF_BABIES: [ADAM["uid"], OREN["uid"]],
        },
    )
    entry.add_to_hass(hass)

    forward = hass.config_entries.async_forward_entry_setups

    async def _narrow_then_forward(target_entry, platforms):
        """The save lands exactly where the finding says it can: mid-forwarding."""
        hass.config_entries.async_update_entry(
            target_entry, data={**target_entry.data, CONF_BABIES: [ADAM["uid"]]}
        )
        return await forward(target_entry, platforms)

    monkeypatch.setattr(hass.config_entries, "async_forward_entry_setups", _narrow_then_forward)

    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()

    # The entry was saved down to Adam while the platforms were coming up, so
    # Oren was never created and never served.
    assert published == []
    assert hass.states.get("sensor.oren_age_months") is None
    assert set(entry.runtime_data.coordinator.data.babies) == {ADAM["uid"]}
    assert hass.states.get("sensor.adam_age_months").state != "unavailable"


async def test_an_entity_does_not_serve_a_scope_the_entry_dropped(hass, monkeypatch):
    """A save that has landed but not yet reloaded must not be served."""

    class TwoBabyApi(FakeApi):
        babies: ClassVar[list[dict]] = [dict(ADAM), dict(OREN)]

    entry = await setup_entry(
        hass,
        monkeypatch,
        api_class=TwoBabyApi,
        **{CONF_BABIES: [ADAM["uid"], OREN["uid"]]},
    )
    assert hass.states.get("sensor.oren_age_months").state != "unavailable"

    # Hold the reload the save schedules: this is about what is served in the
    # window before it lands, with no poll in between.
    monkeypatch.setattr(hass.config_entries, "async_schedule_reload", lambda *a, **k: None)
    hass.config_entries.async_update_entry(
        entry, data={**entry.data, CONF_BABIES: [ADAM["uid"]]}
    )
    await hass.async_block_till_done()

    assert hass.states.get("sensor.oren_age_months").state == "unavailable"
    assert hass.states.get("sensor.adam_age_months").state != "unavailable"


async def test_a_removal_is_committed_even_when_a_read_needs_authentication(hass, monkeypatch):
    """Reauthentication must not keep serving a child the account stopped listing."""

    class AuthFailingApi(FakeApi):
        babies: ClassVar[list[dict]] = [dict(ADAM), dict(OREN)]
        left = False
        denied = False

        async def async_list_baby_uids(self, session):
            return [OREN["uid"]] if self.left else [ADAM["uid"]]

        async def async_get_baby(self, session, baby_uid):
            if self.left and self.denied:
                raise BabyDaybookAuthError("the session is no longer valid")
            return await super().async_get_baby(session, baby_uid)

    entry = await setup_entry(
        hass, monkeypatch, api_class=AuthFailingApi, **{CONF_ALL_BABIES: True, CONF_BABIES: []}
    )

    AuthFailingApi.left = True
    AuthFailingApi.denied = True
    await _refresh(entry, hass)

    coordinator = entry.runtime_data.coordinator
    # The poll failed and reauthentication is starting, but Adam left the account
    # and is gone from the payload a diagnostics download would report.
    assert coordinator.last_update_success is False
    assert coordinator.data.babies == {}


async def test_a_dropped_child_is_not_kept_when_a_read_needs_authentication(hass, monkeypatch):
    """Both kinds of confirmed drop survive an authentication failure."""

    class DroppedThenDeniedApi(FakeApi):
        babies: ClassVar[list[dict]] = [dict(ADAM), dict(OREN)]
        settled = False

        async def async_list_baby_uids(self, session):
            # Oren is read first, so his drop is confirmed before Adam's read
            # fails on the session.
            return [OREN["uid"], ADAM["uid"]] if self.settled else [ADAM["uid"]]

        async def async_get_baby(self, session, baby_uid):
            if self.settled:
                if baby_uid == OREN["uid"]:
                    raise BabyDaybookPermissionError("the app will not show this baby")
                raise BabyDaybookAuthError("the session is no longer valid")
            return await super().async_get_baby(session, baby_uid)

    entry = await setup_entry(
        hass,
        monkeypatch,
        api_class=DroppedThenDeniedApi,
        **{CONF_ALL_BABIES: True, CONF_BABIES: []},
    )
    assert set(entry.runtime_data.coordinator.data.babies) == {ADAM["uid"]}
    entry.runtime_data.coordinator.data.babies[OREN["uid"]] = entry.runtime_data.coordinator.data.babies[ADAM["uid"]]

    DroppedThenDeniedApi.settled = True
    await _refresh(entry, hass)

    coordinator = entry.runtime_data.coordinator
    assert coordinator.last_update_success is False
    # Oren was dropped for a decision retrying cannot change, and Adam's read
    # needs a new session: neither may stay in the payload.
    assert set(coordinator.data.babies) == {ADAM["uid"]}


async def test_diagnostics_do_not_describe_a_child_the_entry_no_longer_selects(
    hass, monkeypatch
):
    """The export applies the entry's current selection, not the old payload."""
    from custom_components.baby_daybook.diagnostics import (
        async_get_config_entry_diagnostics,
    )

    class TwoBabyApi(FakeApi):
        babies: ClassVar[list[dict]] = [dict(ADAM), dict(OREN)]

    entry = await setup_entry(
        hass,
        monkeypatch,
        api_class=TwoBabyApi,
        **{CONF_BABIES: [ADAM["uid"], OREN["uid"]]},
    )
    assert len((await async_get_config_entry_diagnostics(hass, entry))["babies"]) == 2

    monkeypatch.setattr(hass.config_entries, "async_schedule_reload", lambda *a, **k: None)
    hass.config_entries.async_update_entry(
        entry, data={**entry.data, CONF_BABIES: [ADAM["uid"]]}
    )
    await hass.async_block_till_done()

    # The payload still holds both, and the download holds one: the entry decides.
    assert len(entry.runtime_data.coordinator.data.babies) == 2
    response = await async_get_config_entry_diagnostics(hass, entry)
    assert len(response["babies"]) == 1


async def test_a_baby_arriving_after_the_entry_moved_is_not_created(hass, monkeypatch):
    """A later poll must not add entities for a scope the entry has left."""

    class GrowingApi(FakeApi):
        babies: ClassVar[list[dict]] = [dict(ADAM)]
        grown = False

        async def async_list_baby_uids(self, session):
            uids = [ADAM["uid"], TALIA["uid"]] if self.grown else [ADAM["uid"]]
            return uids

    GrowingApi.babies = [dict(ADAM), dict(TALIA)]
    entry = await setup_entry(
        hass, monkeypatch, api_class=GrowingApi, **{CONF_ALL_BABIES: True, CONF_BABIES: []}
    )
    assert hass.states.get("sensor.talia_age_months") is None

    # The guard that would have kept the platforms from creating anything has
    # long passed, so only the callback's own recheck can catch this.
    monkeypatch.setattr(hass.config_entries, "async_schedule_reload", lambda *a, **k: None)
    hass.config_entries.async_update_entry(
        entry,
        data={**entry.data, CONF_ALL_BABIES: False, CONF_BABIES: [ADAM["uid"]]},
    )
    await hass.async_block_till_done()

    GrowingApi.grown = True
    await _refresh(entry, hass)

    assert "talia0003" in entry.runtime_data.coordinator.data.babies
    assert hass.states.get("sensor.talia_age_months") is None


async def test_a_proven_activity_removal_survives_a_later_authentication_failure(
    hass, monkeypatch
):
    """What this poll reconciled must not come back when a later read needs auth."""

    class ReconcileThenAuthApi(MutableApi):
        babies: ClassVar[list[dict]] = [dict(ADAM), dict(OREN)]
        denied = False

        async def async_list_baby_uids(self, session):
            return [ADAM["uid"], OREN["uid"]]

        async def async_get_baby(self, session, baby_uid):
            if self.denied and baby_uid == OREN["uid"]:
                raise BabyDaybookAuthError("the session is no longer valid")
            return await super().async_get_baby(session, baby_uid)

    MutableApi.rows[:] = [dict(row) for row in ACTIVITIES]
    ReconcileThenAuthApi.rows = [dict(row) for row in ACTIVITIES]
    entry = await setup_entry(
        hass,
        monkeypatch,
        api_class=ReconcileThenAuthApi,
        **{CONF_ALL_BABIES: True, CONF_BABIES: []},
    )
    assert [row["uid"] for row in entry.runtime_data.coordinator.data.babies[ADAM["uid"]].activities] == [
        "a1",
        "a2",
        "a3",
    ]

    # The app deletes the bottle, Adam's read proves it gone, and Oren's read
    # then needs a new session.
    soft_delete(ReconcileThenAuthApi.rows, "a2")
    ReconcileThenAuthApi.denied = True
    await _refresh(entry, hass)

    coordinator = entry.runtime_data.coordinator
    assert coordinator.last_update_success is False
    # Adam's reconciliation stands, and the deleted row did not come back.
    assert [row["uid"] for row in coordinator.data.babies[ADAM["uid"]].activities] == ["a1", "a3"]


async def test_a_save_during_forwarding_schedules_one_reload(hass, monkeypatch):
    """The listener and the post-setup check must not reload the same save twice."""

    class TwoBabyApi(FakeApi):
        babies: ClassVar[list[dict]] = [dict(ADAM), dict(OREN)]

    scheduled: list[str] = []
    monkeypatch.setattr(
        hass.config_entries, "async_schedule_reload", lambda entry_id: scheduled.append(entry_id)
    )
    await hass.config.async_set_time_zone("Asia/Jerusalem")
    monkeypatch.setattr("custom_components.baby_daybook.BabyDaybookApi", TwoBabyApi)
    entry = MockConfigEntry(
        domain=DOMAIN,
        title="noam@example.com",
        data={
            CONF_REFRESH_TOKEN: "r",
            CONF_USER_ID: "u",
            CONF_BABIES: [ADAM["uid"], OREN["uid"]],
        },
    )
    entry.add_to_hass(hass)

    forward = hass.config_entries.async_forward_entry_setups

    async def _narrow_then_forward(target_entry, platforms):
        hass.config_entries.async_update_entry(
            target_entry, data={**target_entry.data, CONF_BABIES: [ADAM["uid"]]}
        )
        return await forward(target_entry, platforms)

    monkeypatch.setattr(hass.config_entries, "async_forward_entry_setups", _narrow_then_forward)

    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()

    assert scheduled == [entry.entry_id]


async def test_a_reconciliation_survives_an_authentication_failure_in_the_same_baby(
    hass, monkeypatch
):
    """Activities reconciled before the metadata read needs auth are still committed."""

    class AuthOnMetadataApi(MutableApi):
        denied_metadata = False

        async def async_list_growth(self, session, baby_uid):
            if self.denied_metadata:
                raise BabyDaybookAuthError("the session is no longer valid")
            return await super().async_list_growth(session, baby_uid)

    MutableApi.rows[:] = [dict(row) for row in ACTIVITIES]
    AuthOnMetadataApi.rows = [dict(row) for row in ACTIVITIES]
    # The metadata cache has its own interval; make the refetch due this poll.
    monkeypatch.setattr("custom_components.baby_daybook.coordinator.METADATA_REFRESH_SECONDS", 0)
    entry = await setup_entry(hass, monkeypatch, api_class=AuthOnMetadataApi)
    assert [
        row["uid"] for row in entry.runtime_data.coordinator.data.babies[ADAM["uid"]].activities
    ] == ["a1", "a2", "a3"]
    # The bottle is the only feed there is, so the setup summary reports it.
    assert entry.runtime_data.coordinator.data.babies[ADAM["uid"]].summary.last_feeding_type == "bottle"

    # The app deletes the bottle, Adam's activities prove it gone, and the
    # metadata read that follows needs a new session.
    soft_delete(AuthOnMetadataApi.rows, "a2")
    AuthOnMetadataApi.denied_metadata = True
    await _refresh(entry, hass)

    coordinator = entry.runtime_data.coordinator
    assert coordinator.last_update_success is False
    # The reconciliation happened before the failure, so it stands — with the
    # summary it makes and the freshness of the metadata cache it kept.
    committed = coordinator.data.babies[ADAM["uid"]]
    assert [row["uid"] for row in committed.activities] == ["a1", "a3"]
    # Summarized from the reconciled rows rather than the held summary, which
    # still counted the deleted bottle: a `summary is not None` assertion would
    # pass either way, so this is what the commit has to answer for.
    assert committed.summary.feeds_today == 0
    assert committed.summary.bottle_volume_today_ml == 0.0
    assert committed.summary.last_feeding_type is None
    assert committed.stale_since is not None


async def test_a_denied_baby_comes_back_when_the_app_allows_him_again(hass, monkeypatch):
    """A permission denial is a decision for that poll, not for good."""

    class DeniedThenAllowedApi(FakeApi):
        babies: ClassVar[list[dict]] = [dict(ADAM), dict(OREN)]
        denied = False

        async def async_list_baby_uids(self, session):
            return [ADAM["uid"], OREN["uid"]]

        async def async_get_baby(self, session, baby_uid):
            if self.denied and baby_uid == OREN["uid"]:
                raise BabyDaybookPermissionError("the app will not show this baby")
            return await super().async_get_baby(session, baby_uid)

    entry = await setup_entry(
        hass,
        monkeypatch,
        api_class=DeniedThenAllowedApi,
        **{CONF_ALL_BABIES: True, CONF_BABIES: []},
    )
    assert hass.states.get("sensor.oren_age_months").state != "unavailable"

    DeniedThenAllowedApi.denied = True
    await _refresh(entry, hass)

    assert set(entry.runtime_data.coordinator.data.babies) == {ADAM["uid"]}
    assert hass.states.get("sensor.oren_age_months").state == "unavailable"

    # The app lets the account read him again: he is served again, no reload.
    DeniedThenAllowedApi.denied = False
    await _refresh(entry, hass)

    assert set(entry.runtime_data.coordinator.data.babies) == {ADAM["uid"], OREN["uid"]}
    assert hass.states.get("sensor.oren_age_months").state != "unavailable"


async def test_diagnostics_report_the_entrys_own_selection(hass, monkeypatch):
    """The reported scope follows the entry, not the runtime the reload will replace."""
    from custom_components.baby_daybook.diagnostics import (
        async_get_config_entry_diagnostics,
    )

    class TwoBabyApi(FakeApi):
        babies: ClassVar[list[dict]] = [dict(ADAM), dict(OREN)]

    entry = await setup_entry(
        hass, monkeypatch, api_class=TwoBabyApi, **{CONF_ALL_BABIES: True, CONF_BABIES: []}
    )
    assert (await async_get_config_entry_diagnostics(hass, entry))["entry"][
        "follow_every_baby"
    ] is True

    monkeypatch.setattr(hass.config_entries, "async_schedule_reload", lambda *a, **k: None)
    hass.config_entries.async_update_entry(
        entry,
        data={**entry.data, CONF_ALL_BABIES: False, CONF_BABIES: [ADAM["uid"]]},
    )
    await hass.async_block_till_done()

    response = await async_get_config_entry_diagnostics(hass, entry)
    assert response["entry"]["follow_every_baby"] is False
    assert len(response["babies"]) == 1


async def test_a_second_sight_of_one_save_schedules_one_reload(hass, monkeypatch):
    """The listener and the post-setup check see the same save: one reload for it."""
    from custom_components.baby_daybook import _schedule_scope_reload

    class TwoBabyApi(FakeApi):
        babies: ClassVar[list[dict]] = [dict(ADAM), dict(OREN)]

    entry = await setup_entry(
        hass,
        monkeypatch,
        api_class=TwoBabyApi,
        **{CONF_BABIES: [ADAM["uid"], OREN["uid"]]},
    )
    scheduled: list[str] = []
    monkeypatch.setattr(
        hass.config_entries, "async_schedule_reload", lambda entry_id: scheduled.append(entry_id)
    )

    hass.config_entries.async_update_entry(
        entry, data={**entry.data, CONF_BABIES: [ADAM["uid"]]}
    )
    await hass.async_block_till_done()
    assert scheduled == [entry.entry_id]
    assert hass.states.get("sensor.oren_age_months").state == "unavailable"

    # The check after setup returns sees the same save the listener already saw:
    # the reload is deduplicated, and the scope it published stays published.
    _schedule_scope_reload(hass, entry)
    await hass.async_block_till_done()

    assert scheduled == [entry.entry_id]
    assert hass.states.get("sensor.oren_age_months").state == "unavailable"


async def test_restoring_the_scope_before_the_reload_publishes_it_again(hass, monkeypatch):
    """Returning to the setup scope restores availability without a poll or reload."""

    class TwoBabyApi(FakeApi):
        babies: ClassVar[list[dict]] = [dict(ADAM), dict(OREN)]

    entry = await setup_entry(
        hass,
        monkeypatch,
        api_class=TwoBabyApi,
        **{CONF_BABIES: [ADAM["uid"], OREN["uid"]]},
    )
    monkeypatch.setattr(hass.config_entries, "async_schedule_reload", lambda *a, **k: None)

    hass.config_entries.async_update_entry(
        entry, data={**entry.data, CONF_BABIES: [ADAM["uid"]]}
    )
    await hass.async_block_till_done()
    assert hass.states.get("sensor.oren_age_months").state == "unavailable"

    # Back to the scope the coordinator was built from, before any poll or reload
    # ran: the reload is unnecessary, telling the entities is not.
    hass.config_entries.async_update_entry(
        entry, data={**entry.data, CONF_BABIES: [ADAM["uid"], OREN["uid"]]}
    )
    await hass.async_block_till_done()

    assert hass.states.get("sensor.oren_age_months").state != "unavailable"
    assert hass.states.get("sensor.adam_age_months").state != "unavailable"


async def test_a_held_payload_survives_an_authentication_failure(hass, monkeypatch):
    """A baby whose read fails before anything is reconciled keeps what was held."""

    class BrokenThenDeniedApi(FakeApi):
        broken = False
        denied = False

        async def async_get_baby(self, session, baby_uid):
            if self.denied:
                raise BabyDaybookAuthError("the session is no longer valid")
            if self.broken:
                raise BabyDaybookConnectionError("Firestore is unhappy")
            return await super().async_get_baby(session, baby_uid)

    entry = await setup_entry(hass, monkeypatch, api_class=BrokenThenDeniedApi)
    coordinator = entry.runtime_data.coordinator
    assert coordinator.data.babies[ADAM["uid"]].stale_since is None

    # A poll that cannot read the profile: the payload it already had is published
    # again, marked stale.
    BrokenThenDeniedApi.broken = True
    await _refresh(entry, hass)
    held = coordinator.data.babies[ADAM["uid"]]
    assert held.stale_since is not None
    assert held.summary is not None

    # The session then fails outright: nothing new was read, so what is held —
    # summary and freshness included — has to stay as it is.
    BrokenThenDeniedApi.denied = True
    await _refresh(entry, hass)

    assert coordinator.last_update_success is False
    kept = coordinator.data.babies[ADAM["uid"]]
    # The held payload itself, not a copy of it: the same summary, and the mark
    # that says when it went stale rather than when this poll failed.
    assert kept.summary == held.summary
    assert kept.stale_since == held.stale_since
    assert kept.stale_since is not None
    assert [row["uid"] for row in kept.activities] == [
        row["uid"] for row in held.activities
    ]


async def test_a_repair_notice_belongs_to_the_account_that_was_refused(hass, monkeypatch):
    """The account is the entry, and two entries can follow the same baby.

    A baby-only issue id would let the account that *can* read the baby delete
    the notice standing for the account that cannot — the one actionable signal
    the refused account has.
    """

    class DeniedForFirstAccountApi(FakeApi):
        async def async_get_baby(self, session, baby_uid):
            if session.user_id == "user-123":
                raise BabyDaybookPermissionError("no", status=403, code="PERMISSION_DENIED")
            return await super().async_get_baby(session, baby_uid)

    await setup_entry(hass, monkeypatch, api_class=DeniedForFirstAccountApi)
    refused = (DOMAIN, cannot_read_key(ADAM["uid"]))
    assert refused in ir.async_get(hass).issues

    # A second Baby Daybook account, following the same baby, reads it fine: its
    # own poll must not clear the first account's notice.
    monkeypatch.setattr(
        "custom_components.baby_daybook.BabyDaybookApi", DeniedForFirstAccountApi
    )
    other = MockConfigEntry(
        domain=DOMAIN,
        title="partner@example.com",
        unique_id="user-456",
        data={
            CONF_REFRESH_TOKEN: "refresh-token",
            CONF_USER_ID: "user-456",
            CONF_BABIES: [ADAM["uid"]],
        },
    )
    other.add_to_hass(hass)
    assert await hass.config_entries.async_setup(other.entry_id)
    await hass.async_block_till_done()

    assert other.runtime_data.coordinator.data.babies[ADAM["uid"]].name == "Adam"
    assert refused in ir.async_get(hass).issues
    assert (DOMAIN, cannot_read_key(ADAM["uid"], "user-456")) not in ir.async_get(hass).issues


async def test_a_repair_notice_clears_when_the_baby_leaves_the_account(hass, monkeypatch):
    """Membership removal bypasses the per-baby clear path: no poll visits it.

    The notice has to be reconciled against what this poll serves, or a baby that
    left the account keeps a repair report alive for ever.
    """

    class DeniedThenLeftApi(FakeApi):
        babies: ClassVar[list[dict]] = [dict(ADAM), dict(OREN)]
        left = False

        async def async_get_baby(self, session, baby_uid):
            if baby_uid == ADAM["uid"]:
                raise BabyDaybookPermissionError("no", status=403, code="PERMISSION_DENIED")
            return await super().async_get_baby(session, baby_uid)

        async def async_list_baby_uids(self, session):
            if self.left:
                return [OREN["uid"]]
            return await super().async_list_baby_uids(session)

    entry = await setup_entry(
        hass, monkeypatch, api_class=DeniedThenLeftApi, babies=[ADAM["uid"], OREN["uid"]]
    )
    assert (DOMAIN, cannot_read_key(ADAM["uid"])) in ir.async_get(hass).issues

    DeniedThenLeftApi.left = True
    await _refresh(entry, hass)

    assert (DOMAIN, cannot_read_key(ADAM["uid"])) not in ir.async_get(hass).issues
    assert (DOMAIN, cannot_read_key(OREN["uid"])) not in ir.async_get(hass).issues


async def test_a_repair_notice_clears_when_the_selection_drops_the_baby(hass, monkeypatch):
    """Deselecting a baby leaves no poll to clear its notice either."""

    class DeniedForAdamApi(FakeApi):
        babies: ClassVar[list[dict]] = [dict(ADAM), dict(OREN)]

        async def async_get_baby(self, session, baby_uid):
            if baby_uid == ADAM["uid"]:
                raise BabyDaybookPermissionError("no", status=403, code="PERMISSION_DENIED")
            return await super().async_get_baby(session, baby_uid)

    entry = await setup_entry(
        hass, monkeypatch, api_class=DeniedForAdamApi, babies=[ADAM["uid"], OREN["uid"]]
    )
    assert (DOMAIN, cannot_read_key(ADAM["uid"])) in ir.async_get(hass).issues

    # The operator does what the notice advises and drops the baby from the
    # options: the reload builds a coordinator that never visits him again.
    hass.config_entries.async_update_entry(
        entry, data={**entry.data, CONF_BABIES: [OREN["uid"]]}
    )
    await hass.async_block_till_done()

    assert (DOMAIN, cannot_read_key(ADAM["uid"])) not in ir.async_get(hass).issues
    assert entry.runtime_data.coordinator.data.babies[OREN["uid"]].name == "Oren"


async def test_a_failed_poll_never_clears_a_repair_notice(hass, monkeypatch):
    """Reconciliation is for a poll that read the membership, not for one that
    could not answer at all."""

    class DeniedThenBrokenApi(FakeApi):
        broken = False

        async def async_get_baby(self, session, baby_uid):
            raise BabyDaybookPermissionError("no", status=403, code="PERMISSION_DENIED")

        async def async_list_baby_uids(self, session):
            if self.broken:
                raise BabyDaybookConnectionError("offline")
            return await super().async_list_baby_uids(session)

    entry = await setup_entry(hass, monkeypatch, api_class=DeniedThenBrokenApi)
    key = (DOMAIN, cannot_read_key(ADAM["uid"]))
    assert key in ir.async_get(hass).issues

    DeniedThenBrokenApi.broken = True
    await _refresh(entry, hass)

    assert entry.runtime_data.coordinator.last_update_success is False
    assert key in ir.async_get(hass).issues


async def test_an_empty_listing_leaves_a_cursor_that_does_not_follow_the_clock(hass, monkeypatch):
    """A listing that held nothing still has to bound the next read.

    Reading ``now - 10 minutes`` on every poll instead would step over anything
    written between two polls whenever a read fails for longer than the overlap.
    """

    class EmptyLogApi:
        """A log with nothing in it yet, whose contents the test can add to."""

        def __init__(self, *args, **kwargs):
            self.changed_calls: list[tuple[str, datetime]] = []
            self.changed_positions: list = []
            self.rows: list[dict] = []

        async def async_list_actions(self, session, baby_uid):
            return [dict(row) for row in self.rows]

        async def async_list_actions_changed_since(
            self, session, baby_uid, since=None, *, position=None, limit=None
        ):
            self.changed_calls.append((baby_uid, since))
            self.changed_positions.append(position)
            return change_page(self.rows, baby_uid, since, position, limit)

    api = EmptyLogApi()
    coordinator = BabyDaybookCoordinator(
        hass,
        api=api,
        session=BabyDaybookSession("refresh-token", user_id="user-123"),
        baby_uids=[ADAM["uid"]],
    )
    baby = BabyData(uid=ADAM["uid"])
    listed_at = datetime(2026, 12, 28, 6, 0, tzinfo=UTC)
    await coordinator._async_refresh_activities(baby, listed_at)

    assert baby.last_svt is None
    assert baby.log_listed_at == listed_at

    # A row written a minute after the listing, and the next successful poll 20
    # minutes later because the ones in between failed.
    api.rows = [
        {
            "uid": "late1",
            "type": "bottle",
            "startMillis": millis(9, 0),
            "svt": listed_at + timedelta(minutes=1),
        }
    ]
    await coordinator._async_refresh_activities(baby, listed_at + timedelta(minutes=20))

    assert api.changed_calls[-1][1] == listed_at - SVT_CURSOR_OVERLAP
    assert [row["uid"] for row in baby.activities] == ["late1"]


async def test_a_bulk_rewrite_is_read_once_and_never_again(hass, monkeypatch):
    """Rows that share one write time must not come back on every poll.

    A bulk rewrite stamps thousands of rows within seconds of each other. Anchored
    on the newest write time, every later poll re-reads all of them — at the
    default interval that is millions of document reads a day — until some newer
    write arrives, which on an idle account can be hours. The position the read
    returns is what ends it.
    """

    # MutableApi reads its rows for both the listing and the increment, which is
    # what lets one burst of writes land between two polls.
    MutableApi.rows[:] = [dict(row) for row in ACTIVITIES]
    entry = await setup_entry(hass, monkeypatch, api_class=MutableApi)
    api = MutableApi.instances[-1]

    # The app rewrites 320 rows in one burst, all stamped with the same write time.
    rewritten = [
        {
            "uid": f"u{index:03d}",
            "type": "bottle",
            "startMillis": millis(9, 0),
            "amount": 10,
            "amountUnit": "ml",
            "svt": after_everything_held(ACTIVITIES),
        }
        for index in range(320)
    ]
    MutableApi.rows[:] = [dict(row) for row in ACTIVITIES] + rewritten

    await _refresh(entry, hass)
    await _refresh(entry, hass)

    # The burst is read once — with the one row that sits inside the ten-minute
    # overlap the first increment starts from — and then not again at all.
    assert api.changed_row_counts[0] == 321
    assert api.changed_row_counts[1] == 0
    assert api.changed_positions[0] is None
    assert api.changed_positions[1] is not None
    coordinator = entry.runtime_data.coordinator
    assert len(coordinator.data.babies[ADAM["uid"]].activities) == len(ACTIVITIES) + 320


async def test_removing_an_entry_clears_its_own_repair_notices(hass, monkeypatch):
    """The notice's own advice is to remove the entry, so removal must clear it.

    Nothing else can: another account's polls leave these notices alone by design,
    and an entry that never finished setting up has no coordinator left to
    reconcile it. The partner's notice, for the same baby, must survive.
    """

    class DeniedApi(FakeApi):
        async def async_get_baby(self, session, baby_uid):
            raise BabyDaybookPermissionError("no", status=403, code="PERMISSION_DENIED")

    first = await setup_entry(hass, monkeypatch, api_class=DeniedApi)
    mine = (DOMAIN, cannot_read_key(ADAM["uid"]))
    assert mine in ir.async_get(hass).issues

    monkeypatch.setattr("custom_components.baby_daybook.BabyDaybookApi", DeniedApi)
    other = MockConfigEntry(
        domain=DOMAIN,
        title="partner@example.com",
        unique_id="user-456",
        data={
            CONF_REFRESH_TOKEN: "refresh-token",
            CONF_USER_ID: "user-456",
            CONF_BABIES: [ADAM["uid"]],
        },
    )
    other.add_to_hass(hass)
    assert await hass.config_entries.async_setup(other.entry_id)
    await hass.async_block_till_done()
    theirs = (DOMAIN, cannot_read_key(ADAM["uid"], "user-456"))
    assert theirs in ir.async_get(hass).issues

    await hass.config_entries.async_remove(first.entry_id)
    await hass.async_block_till_done()

    assert mine not in ir.async_get(hass).issues
    assert theirs in ir.async_get(hass).issues


async def test_a_repair_notice_clears_even_when_no_baby_can_be_read(hass, monkeypatch):
    """Reconciliation is about the selection, and needs only the membership read.

    A notice for a baby the selection has dropped must go even when the babies
    that remain cannot be read — including an auth failure that ends the loop
    early. Otherwise the notice outlives the very action its advice recommends.
    """

    class DeniedThenBrokenApi(FakeApi):
        babies: ClassVar[list[dict]] = [dict(ADAM), dict(OREN)]
        unreadable = False
        auth_failures = 0

        async def async_get_baby(self, session, baby_uid):
            if self.unreadable:
                DeniedThenBrokenApi.auth_failures += 1
                raise BabyDaybookAuthError("the session was revoked", code="UNAUTHENTICATED")
            if baby_uid == ADAM["uid"]:
                raise BabyDaybookPermissionError("no", status=403, code="PERMISSION_DENIED")
            return await super().async_get_baby(session, baby_uid)

    entry = await setup_entry(
        hass, monkeypatch, api_class=DeniedThenBrokenApi, babies=[ADAM["uid"], OREN["uid"]]
    )
    adam_notice = (DOMAIN, cannot_read_key(ADAM["uid"]))
    assert adam_notice in ir.async_get(hass).issues

    # Adam is dropped from the selection, and now nothing that remains can be read.
    # The flag goes on the class, not the instance: the selection update reloads the
    # entry, and setup builds a fresh api that carries the class's own state.
    DeniedThenBrokenApi.unreadable = True
    hass.config_entries.async_update_entry(
        entry, data={**entry.data, CONF_BABIES: [OREN["uid"]]}
    )
    await hass.async_block_till_done()

    assert DeniedThenBrokenApi.auth_failures >= 1, "the reloaded poll never reached the auth error"
    assert adam_notice not in ir.async_get(hass).issues


async def test_a_capped_increment_is_not_published_as_current(hass, monkeypatch):
    """A walk that stopped at the page cap has not seen the whole increment.

    What it returned is real and the position advanced, so the next polls finish
    the backlog — but until one does, a row beyond the cap (an edit, a correction,
    a soft deletion) may supersede what is held, and the payload says so.
    """

    class CappedThenDoneApi(FakeApi):
        capped = True
        pages: ClassVar[list[ActionPage]] = []

        async def async_list_actions_changed_since(
            self, session, baby_uid, since, position=None, limit=QUERY_PAGE_SIZE
        ):
            self.changed_row_counts.append(0)
            if self.capped:
                return ActionPage([], position, exhausted=False)
            return ActionPage([], position)

    entry = await setup_entry(hass, monkeypatch, api_class=CappedThenDoneApi)
    api = FakeApi.instances[-1]

    # The listing at setup is the whole collection; the first poll after it is the
    # one that follows the log, and this backend answers with a page that stopped
    # at the cap.
    await _refresh(entry, hass)
    baby = entry.runtime_data.coordinator.data.babies[ADAM["uid"]]

    assert len(api.changed_row_counts) >= 1, "the baby was never followed by an increment"
    assert baby.stale_since is not None

    # The backlog drains: the next poll's read reaches the end, and the payload
    # stops being reported as held.
    api.capped = False
    await _refresh(entry, hass)

    baby = entry.runtime_data.coordinator.data.babies[ADAM["uid"]]
    assert baby.stale_since is None


async def test_a_consecutive_capped_read_keeps_the_hold_it_started(hass, monkeypatch):
    """What a held payload reports is how long it has been held.

    A second capped poll must not restart that clock: the rows have been held,
    incomplete, since the first one, and only a read that reaches the end of the
    log makes the payload current again.
    """
    clock = {"now": NOW}

    class FrozenClock:
        DEFAULT_TIME_ZONE = dt_util.DEFAULT_TIME_ZONE

        @staticmethod
        def now() -> datetime:
            return clock["now"]

    class CappedApi(FakeApi):
        """One new row and a fresh position per page, always saying it stopped at
        the cap — so the continuation the coordinator stores is visibly its own."""

        positions: ClassVar[list] = []
        returned: ClassVar[list] = []

        async def async_list_actions_changed_since(
            self, session, baby_uid, since=None, *, position=None, limit=QUERY_PAGE_SIZE
        ):
            CappedApi.positions.append(position)
            index = len(CappedApi.positions)
            started = int((clock["now"] - timedelta(minutes=index)).timestamp() * 1000)
            row = {
                "uid": f"capped{index}",
                "type": "bottle",
                "startMillis": started,
                "endMillis": started + 10 * 60 * 1000,
                "amount": 100,
                "amountUnit": "ml",
                "svt": clock["now"] - timedelta(minutes=index),
            }
            page = ActionPage([row], _position_of(baby_uid, row), exhausted=False)
            CappedApi.returned.append(page.position)
            return page

    monkeypatch.setattr("custom_components.baby_daybook.coordinator.dt_util", FrozenClock)
    entry = await setup_entry(hass, monkeypatch, api_class=CappedApi)

    clock["now"] = clock["now"] + timedelta(minutes=1)
    await _refresh(entry, hass)
    first = entry.runtime_data.coordinator.data.babies[ADAM["uid"]].stale_since
    assert first is not None

    clock["now"] = clock["now"] + timedelta(minutes=1)
    await _refresh(entry, hass)
    held = entry.runtime_data.coordinator.data.babies[ADAM["uid"]]

    assert held.stale_since == first, "the hold restarted instead of ageing"
    assert held.stale_since != clock["now"]
    # The walk continued from the position the first capped read stopped at, not
    # from the time anchor: dropping `read_position` would restart it from `None`.
    assert CappedApi.positions[0] is None
    assert CappedApi.positions[1] == CappedApi.returned[0]
    assert CappedApi.positions[1] is not None


async def test_a_held_payload_still_loses_rows_that_age_out(hass, monkeypatch):
    """The 14-day window is a promise about what is published.

    Through an outage the held payload is the only one served — and the only one a
    diagnostics download shows — so a row that ages out during it has to leave.
    """
    clock = {"now": NOW}

    class FrozenClock:
        DEFAULT_TIME_ZONE = dt_util.DEFAULT_TIME_ZONE

        @staticmethod
        def now() -> datetime:
            return clock["now"]

    class AgingApi(MutableApi):
        failing = False

        async def async_get_baby(self, session, baby_uid):
            if self.failing:
                raise BabyDaybookConnectionError("offline")
            return await super().async_get_baby(session, baby_uid)

    old_start = int((clock["now"] - timedelta(days=13)).timestamp() * 1000)
    MutableApi.rows[:] = with_svt(
        [
            *[dict(row) for row in ACTIVITIES],
            {
                "uid": "aged",
                "type": "bottle",
                "startMillis": old_start,
                "endMillis": old_start + 15 * 60 * 1000,
                "amount": 120,
                "amountUnit": "ml",
            },
        ]
    )

    monkeypatch.setattr("custom_components.baby_daybook.coordinator.dt_util", FrozenClock)
    entry = await setup_entry(hass, monkeypatch, api_class=AgingApi)
    api = FakeApi.instances[-1]
    held = entry.runtime_data.coordinator.data.babies[ADAM["uid"]].activities
    assert "aged" in {str(row.get("uid")) for row in held}

    # Three days pass with every read failing: the row is now outside the window,
    # and the payload served is the previous one.
    clock["now"] = clock["now"] + timedelta(days=3)
    api.failing = True
    await _refresh(entry, hass)

    baby = entry.runtime_data.coordinator.data.babies[ADAM["uid"]]
    assert baby.stale_since is not None
    assert "aged" not in {str(row.get("uid")) for row in baby.activities}


async def test_the_recovery_payload_after_an_auth_error_is_trimmed_too(hass, monkeypatch):
    """The other place a held payload is rebuilt: the auth-recovery path.

    It commits the previous payload before reauthentication starts, so the window
    applies there as well — that payload is what the entities keep serving until
    the flow finishes.
    """
    clock = {"now": NOW}

    class FrozenClock:
        DEFAULT_TIME_ZONE = dt_util.DEFAULT_TIME_ZONE

        @staticmethod
        def now() -> datetime:
            return clock["now"]

    class RevokedApi(MutableApi):
        revoked = False

        async def async_get_baby(self, session, baby_uid):
            if self.revoked:
                raise BabyDaybookAuthError("the session was revoked", code="UNAUTHENTICATED")
            return await super().async_get_baby(session, baby_uid)

    old_start = int((clock["now"] - timedelta(days=13)).timestamp() * 1000)
    MutableApi.rows[:] = with_svt(
        [
            *[dict(row) for row in ACTIVITIES],
            {
                "uid": "aged",
                "type": "bottle",
                "startMillis": old_start,
                "endMillis": old_start + 15 * 60 * 1000,
                "amount": 120,
                "amountUnit": "ml",
            },
        ]
    )

    monkeypatch.setattr("custom_components.baby_daybook.coordinator.dt_util", FrozenClock)
    entry = await setup_entry(hass, monkeypatch, api_class=RevokedApi)
    api = FakeApi.instances[-1]
    assert "aged" in {
        str(row.get("uid"))
        for row in entry.runtime_data.coordinator.data.babies[ADAM["uid"]].activities
    }

    clock["now"] = clock["now"] + timedelta(days=3)
    api.revoked = True
    await _refresh(entry, hass)

    recovered = entry.runtime_data.coordinator.data.babies[ADAM["uid"]]
    assert "aged" not in {str(row.get("uid")) for row in recovered.activities}


async def test_a_failed_membership_read_leaves_a_trimmed_payload(hass, monkeypatch):
    """The other early exit: discovery itself fails, so no per-baby path runs.

    The poll keeps the previous payload — and a diagnostics download exports it as
    it stands — so the retention window has to be applied on this path too.
    """
    clock = {"now": NOW}

    class FrozenClock:
        DEFAULT_TIME_ZONE = dt_util.DEFAULT_TIME_ZONE

        @staticmethod
        def now() -> datetime:
            return clock["now"]

    class OfflineApi(MutableApi):
        offline = False

        async def async_list_baby_uids(self, session):
            if self.offline:
                raise BabyDaybookConnectionError("offline")
            return await super().async_list_baby_uids(session)

    old_start = int((clock["now"] - timedelta(days=13)).timestamp() * 1000)
    MutableApi.rows[:] = with_svt(
        [
            *[dict(row) for row in ACTIVITIES],
            {
                "uid": "aged",
                "type": "bottle",
                "startMillis": old_start,
                "endMillis": old_start + 15 * 60 * 1000,
                "amount": 120,
                "amountUnit": "ml",
            },
        ]
    )

    monkeypatch.setattr("custom_components.baby_daybook.coordinator.dt_util", FrozenClock)
    entry = await setup_entry(hass, monkeypatch, api_class=OfflineApi)
    api = FakeApi.instances[-1]
    assert "aged" in {
        str(row.get("uid"))
        for row in entry.runtime_data.coordinator.data.babies[ADAM["uid"]].activities
    }

    clock["now"] = clock["now"] + timedelta(days=3)
    api.offline = True
    await _refresh(entry, hass)

    payload = entry.runtime_data.coordinator.data.babies[ADAM["uid"]]
    assert "aged" not in {str(row.get("uid")) for row in payload.activities}
    # The failure still propagates: the poll reports it and the entities go
    # unavailable, which is what tells the operator the payload is not current.
    assert entry.runtime_data.coordinator.last_update_success is False


async def test_authentication_recovery_does_not_undo_a_stream_removal(hass, monkeypatch):
    """The recovery commit is built before the reads too, so it preserves them."""
    removed = str(ACTIVITIES[-1]["uid"])

    class StreamRemovingApi(FakeApi):
        """A removal lands on the live payload while the metadata read is open."""

        coordinator: ClassVar[BabyDaybookCoordinator | None] = None
        on_fire: ClassVar[bool] = False

        async def async_list_growth(self, session, baby_uid):
            if not StreamRemovingApi.on_fire:
                return await FakeApi.async_list_growth(self, session, baby_uid)
            live = StreamRemovingApi.coordinator.data.babies[baby_uid]
            # What a stream event does: mutate the payload in place, mid-poll.
            live.activities = [
                row for row in live.activities if str(row.get("uid")) != removed
            ]
            raise BabyDaybookAuthError("the session expired")

    entry = await setup_entry(hass, monkeypatch, api_class=StreamRemovingApi)
    coordinator = entry.runtime_data.coordinator
    StreamRemovingApi.coordinator = coordinator
    baby = coordinator.data.babies[ADAM["uid"]]
    # The stream owns this baby's log, and the metadata cache is due, so the
    # metadata read is the await the removal lands in.
    baby.stream_live = True
    baby.metadata_fetched_at = None
    StreamRemovingApi.on_fire = True

    await _refresh(entry, hass)

    after = coordinator.data.babies[ADAM["uid"]]
    assert coordinator.last_update_success is False
    # The row the stream removed during the poll is still gone: the recovery
    # payload is not allowed to restore the pre-await copy of the log.
    assert removed not in {str(row.get("uid")) for row in after.activities}
    assert after.stream_live is True


async def test_diagnostics_report_a_stream_only_hold(hass, monkeypatch):
    """A hold the stream alone caused has to be visible in a support download."""
    entry = await setup_entry(hass, monkeypatch)
    baby = entry.runtime_data.coordinator.data.babies[ADAM["uid"]]
    held = dt_util.utcnow()
    baby.stream_stale_since = held
    baby.stale_since = None

    diagnostics = await async_get_config_entry_diagnostics(hass, entry)

    exported = diagnostics["babies"][0]
    assert exported["data_stale_since"] == held.isoformat()


async def test_setup_reads_the_schedule_table_off_the_event_loop(hass, monkeypatch):
    """Setup warms the prediction table, and does it off the event loop.

    Watching *which thread* does the read is what makes this observable: the table is
    cached process-wide, so the first prediction would warm it anyway (on the loop,
    which is the blocking call Home Assistant flagged on the first live install). The
    assertion is therefore not "the cache ends up filled" but "setup filled it, in an
    executor".
    """
    import threading

    from custom_components.baby_daybook import sleep as sleep_module

    threads: list[str] = []
    real = sleep_module.load_sample_schedules

    def spy(*args, **kwargs):
        threads.append(threading.current_thread().name)
        return real(*args, **kwargs)

    monkeypatch.setattr(sleep_module, "_SAMPLE_SCHEDULES", None)
    monkeypatch.setattr("custom_components.baby_daybook.load_sample_schedules", spy)

    await setup_entry(hass, monkeypatch, api_class=FakeApi)

    assert threads, "setup has to warm the table"
    assert threads[0] != "MainThread", f"the first read ran on the loop ({threads[0]})"
