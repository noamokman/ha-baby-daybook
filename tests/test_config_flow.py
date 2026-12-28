"""The config flow: credentials, baby selection, reauth, options."""

from __future__ import annotations

from typing import Any

import pytest
from homeassistant import config_entries
from homeassistant.data_entry_flow import FlowResultType
from pytest_homeassistant_custom_component.common import MockConfigEntry

from custom_components.baby_daybook.const import (
    CONF_ALL_BABIES,
    CONF_BABIES,
    CONF_EMAIL,
    CONF_NAP_COUNT,
    CONF_PASSWORD,
    CONF_POLL_INTERVAL,
    CONF_REFRESH_TOKEN,
    CONF_USER_ID,
    DOMAIN,
)

ADAM = {"uid": "adam0001", "name": "Adam", "birthdayMillis": 1754262000000}
OREN = {"uid": "oren0002", "name": "Oren", "birthdayMillis": 1767225600000}


class FakeSession:
    def __init__(self, user_id: str = "user-123") -> None:
        self.user_id = user_id
        self.refresh_token = "fresh-refresh-token"
        self.id_token = "id-token"
        self.expires_at = 0.0


def _fake_fetch(babies: list[dict[str, Any]]):
    async def _fetch(hass, email, password):
        if password == "wrong":
            from custom_components.baby_daybook.api import BabyDaybookAuthError

            raise BabyDaybookAuthError("Incorrect email or password")
        return {"session": FakeSession()}, [dict(baby) for baby in babies]

    return _fetch


@pytest.fixture(name="account_babies")
def account_babies_fixture(monkeypatch):
    """Stub the account listing the *options* flow does for the baby picker."""

    def _install(babies):
        class AccountApi:
            def __init__(self, *args, **kwargs):
                pass

            async def async_list_babies(self, session):
                return [dict(baby) for baby in babies]

        monkeypatch.setattr(
            "custom_components.baby_daybook.config_flow.BabyDaybookApi", AccountApi
        )

    return _install


@pytest.fixture(name="fetch_babies")
def fetch_babies_fixture(monkeypatch):
    def _install(babies):
        monkeypatch.setattr(
            "custom_components.baby_daybook.config_flow._async_fetch_babies",
            _fake_fetch(babies),
        )

    return _install


async def test_user_flow_with_a_single_baby_creates_the_entry(hass, fetch_babies):
    fetch_babies([ADAM])
    result = await hass.config_entries.flow.async_init(DOMAIN, context={"source": config_entries.SOURCE_USER})
    assert result["type"] is FlowResultType.FORM
    assert result["step_id"] == "user"

    result = await hass.config_entries.flow.async_configure(
        result["flow_id"],
        {CONF_EMAIL: "noam@example.com", CONF_PASSWORD: "secret"},
    )
    assert result["type"] is FlowResultType.CREATE_ENTRY
    assert result["title"] == "noam@example.com"
    assert result["data"][CONF_REFRESH_TOKEN] == "fresh-refresh-token"
    assert result["data"][CONF_BABIES] == ["adam0001"]
    assert CONF_PASSWORD not in result["data"]


async def test_user_flow_asks_which_baby_when_there_are_several(hass, fetch_babies):
    fetch_babies([ADAM, OREN])
    result = await hass.config_entries.flow.async_init(DOMAIN, context={"source": config_entries.SOURCE_USER})
    result = await hass.config_entries.flow.async_configure(
        result["flow_id"], {CONF_EMAIL: "noam@example.com", CONF_PASSWORD: "secret"}
    )
    assert result["type"] is FlowResultType.FORM
    assert result["step_id"] == "babies"

    result = await hass.config_entries.flow.async_configure(
        result["flow_id"], {CONF_BABIES: ["oren0002"]}
    )
    assert result["type"] is FlowResultType.CREATE_ENTRY
    assert result["data"][CONF_BABIES] == ["oren0002"]


async def test_invalid_credentials_show_an_error(hass, fetch_babies):
    fetch_babies([ADAM])
    result = await hass.config_entries.flow.async_init(DOMAIN, context={"source": config_entries.SOURCE_USER})
    result = await hass.config_entries.flow.async_configure(
        result["flow_id"], {CONF_EMAIL: "noam@example.com", CONF_PASSWORD: "wrong"}
    )
    assert result["type"] is FlowResultType.FORM
    assert result["errors"] == {"base": "invalid_auth"}


async def test_account_without_babies_is_rejected(hass, fetch_babies):
    fetch_babies([])
    result = await hass.config_entries.flow.async_init(DOMAIN, context={"source": config_entries.SOURCE_USER})
    result = await hass.config_entries.flow.async_configure(
        result["flow_id"], {CONF_EMAIL: "noam@example.com", CONF_PASSWORD: "secret"}
    )
    assert result["errors"] == {"base": "no_babies"}


async def test_second_entry_for_the_same_account_aborts(hass, fetch_babies):
    fetch_babies([ADAM])
    entry = MockConfigEntry(
        domain=DOMAIN,
        unique_id="user-123",
        data={CONF_EMAIL: "noam@example.com", CONF_REFRESH_TOKEN: "r", CONF_USER_ID: "user-123",
              CONF_BABIES: ["adam0001"]},
    )
    entry.add_to_hass(hass)
    result = await hass.config_entries.flow.async_init(DOMAIN, context={"source": config_entries.SOURCE_USER})
    result = await hass.config_entries.flow.async_configure(
        result["flow_id"], {CONF_EMAIL: "noam@example.com", CONF_PASSWORD: "secret"}
    )
    assert result["type"] is FlowResultType.ABORT
    assert result["reason"] == "already_configured"


async def test_reauth_updates_the_refresh_token(hass, fetch_babies):
    fetch_babies([ADAM])
    entry = MockConfigEntry(
        domain=DOMAIN,
        unique_id="user-123",
        data={CONF_EMAIL: "noam@example.com", CONF_REFRESH_TOKEN: "stale", CONF_USER_ID: "user-123",
              CONF_BABIES: ["adam0001"]},
    )
    entry.add_to_hass(hass)

    result = await hass.config_entries.flow.async_init(
        DOMAIN,
        context={"source": config_entries.SOURCE_REAUTH, "entry_id": entry.entry_id},
        data=entry.data,
    )
    assert result["step_id"] == "reauth_confirm"

    result = await hass.config_entries.flow.async_configure(
        result["flow_id"], {CONF_EMAIL: "noam@example.com", CONF_PASSWORD: "secret"}
    )
    assert result["type"] is FlowResultType.ABORT
    assert result["reason"] == "reauth_successful"
    assert entry.data[CONF_REFRESH_TOKEN] == "fresh-refresh-token"


async def test_reauth_rejects_a_bad_password(hass, fetch_babies):
    fetch_babies([ADAM])
    entry = MockConfigEntry(
        domain=DOMAIN,
        unique_id="user-123",
        data={CONF_EMAIL: "noam@example.com", CONF_REFRESH_TOKEN: "stale", CONF_USER_ID: "user-123"},
    )
    entry.add_to_hass(hass)
    result = await hass.config_entries.flow.async_init(
        DOMAIN,
        context={"source": config_entries.SOURCE_REAUTH, "entry_id": entry.entry_id},
        data=entry.data,
    )
    result = await hass.config_entries.flow.async_configure(
        result["flow_id"], {CONF_EMAIL: "noam@example.com", CONF_PASSWORD: "wrong"}
    )
    assert result["errors"] == {"base": "invalid_auth"}


async def test_reauth_rejects_a_different_account(hass, monkeypatch):
    """Signing in as somebody else must not hijack the existing entry."""

    async def _fetch(hass_, email, password):
        return {"session": FakeSession("someone-else")}, [dict(ADAM)]

    monkeypatch.setattr(
        "custom_components.baby_daybook.config_flow._async_fetch_babies", _fetch
    )
    entry = MockConfigEntry(
        domain=DOMAIN,
        unique_id="user-123",
        data={CONF_EMAIL: "noam@example.com", CONF_REFRESH_TOKEN: "stale",
              CONF_USER_ID: "user-123", CONF_BABIES: ["adam0001"]},
    )
    entry.add_to_hass(hass)
    result = await hass.config_entries.flow.async_init(
        DOMAIN,
        context={"source": config_entries.SOURCE_REAUTH, "entry_id": entry.entry_id},
        data=entry.data,
    )
    result = await hass.config_entries.flow.async_configure(
        result["flow_id"], {CONF_EMAIL: "someone@example.com", CONF_PASSWORD: "secret"}
    )
    assert result["type"] is FlowResultType.ABORT
    assert result["reason"] == "wrong_account"
    # The entry keeps its own account's credentials.
    assert entry.data[CONF_REFRESH_TOKEN] == "stale"


async def test_options_flow_suggests_the_saved_nap_override(hass, account_babies):
    entry = MockConfigEntry(
        domain=DOMAIN,
        unique_id="user-123",
        data={CONF_EMAIL: "noam@example.com", CONF_REFRESH_TOKEN: "r", CONF_USER_ID: "user-123",
              CONF_BABIES: ["adam0001"]},
        options={CONF_POLL_INTERVAL: 120, CONF_NAP_COUNT: 2},
    )
    entry.add_to_hass(hass)
    account_babies([ADAM])

    result = await hass.config_entries.options.async_init(entry.entry_id)
    assert result["type"] is FlowResultType.FORM
    # Reopening the form has to show the saved override: a blank field would be
    # submitted as "no override" and silently drop it. It is a *suggested* value
    # rather than a default, so leaving the field alone clears it instead of
    # restoring it (and a default of None fails the number selector).
    assert _suggested(result["data_schema"], CONF_NAP_COUNT) == 2
    assert _default(result["data_schema"], CONF_POLL_INTERVAL) == 120


async def test_options_flow_saves_without_a_nap_override(hass, account_babies):
    """The optional nap count may be left alone, with or without a saved value."""
    entry = MockConfigEntry(
        domain=DOMAIN,
        unique_id="user-123",
        data={CONF_EMAIL: "noam@example.com", CONF_REFRESH_TOKEN: "r", CONF_USER_ID: "user-123",
              CONF_BABIES: ["adam0001"]},
    )
    entry.add_to_hass(hass)
    account_babies([ADAM])

    result = await hass.config_entries.options.async_init(entry.entry_id)
    assert result["type"] is FlowResultType.FORM
    assert _suggested(result["data_schema"], CONF_NAP_COUNT) is None
    result = await hass.config_entries.options.async_configure(
        result["flow_id"], {CONF_POLL_INTERVAL: 120}
    )
    assert result["type"] is FlowResultType.CREATE_ENTRY
    assert entry.options[CONF_POLL_INTERVAL] == 120
    assert CONF_NAP_COUNT not in entry.options


def _default(schema, key):
    marker = next(marker for marker in schema.schema if str(marker) == key)
    try:
        return marker.default()
    except TypeError:  # no default suggested for this field
        return None


def _suggested(schema, key):
    marker = next(marker for marker in schema.schema if str(marker) == key)
    return (marker.description or {}).get("suggested_value")


async def test_options_flow_stores_interval_and_nap_count(hass, account_babies):
    entry = MockConfigEntry(
        domain=DOMAIN,
        unique_id="user-123",
        data={CONF_EMAIL: "noam@example.com", CONF_REFRESH_TOKEN: "r", CONF_USER_ID: "user-123",
              CONF_BABIES: ["adam0001"]},
    )
    entry.add_to_hass(hass)
    account_babies([ADAM])

    result = await hass.config_entries.options.async_init(entry.entry_id)
    assert result["type"] is FlowResultType.FORM
    result = await hass.config_entries.options.async_configure(
        result["flow_id"], {CONF_POLL_INTERVAL: 120, CONF_NAP_COUNT: 2}
    )
    assert result["type"] is FlowResultType.CREATE_ENTRY
    assert entry.options[CONF_POLL_INTERVAL] == 120
    assert entry.options[CONF_NAP_COUNT] == 2


async def test_an_empty_baby_choice_is_rejected_rather_than_meaning_every_baby(hass, fetch_babies):
    """An empty multi-select is not a request to expose the whole account."""
    fetch_babies([ADAM, OREN])
    result = await hass.config_entries.flow.async_init(DOMAIN, context={"source": config_entries.SOURCE_USER})
    result = await hass.config_entries.flow.async_configure(
        result["flow_id"], {CONF_EMAIL: "noam@example.com", CONF_PASSWORD: "secret"}
    )

    result = await hass.config_entries.flow.async_configure(result["flow_id"], {CONF_BABIES: []})

    assert result["type"] is FlowResultType.FORM
    assert result["step_id"] == "babies"
    assert result["errors"] == {CONF_BABIES: "select_at_least_one"}


async def test_following_every_baby_is_an_explicit_choice(hass, fetch_babies):
    fetch_babies([ADAM, OREN])
    result = await hass.config_entries.flow.async_init(DOMAIN, context={"source": config_entries.SOURCE_USER})
    result = await hass.config_entries.flow.async_configure(
        result["flow_id"], {CONF_EMAIL: "noam@example.com", CONF_PASSWORD: "secret"}
    )

    result = await hass.config_entries.flow.async_configure(
        result["flow_id"], {CONF_ALL_BABIES: True, CONF_BABIES: []}
    )

    assert result["type"] is FlowResultType.CREATE_ENTRY
    assert result["data"][CONF_ALL_BABIES] is True
    assert result["data"][CONF_BABIES] == []


def _selector(schema, key):
    return next((value for marker, value in schema.schema.items() if str(marker) == key), None)


async def test_options_save_when_no_profiles_can_be_offered(hass, account_babies):
    """The baby editor being absent is not an empty selection."""
    account_babies([])  # discovery worked, the account lists no profiles
    entry = MockConfigEntry(
        domain=DOMAIN,
        unique_id="user-123",
        data={
            CONF_EMAIL: "noam@example.com",
            CONF_REFRESH_TOKEN: "r",
            CONF_USER_ID: "user-123",
            CONF_BABIES: ["adam0001"],
        },
    )
    entry.add_to_hass(hass)

    result = await hass.config_entries.options.async_init(entry.entry_id)
    assert result["type"] is FlowResultType.FORM
    assert _selector(result["data_schema"], CONF_BABIES) is None

    result = await hass.config_entries.options.async_configure(
        result["flow_id"], {CONF_POLL_INTERVAL: 120}
    )

    assert result["type"] is FlowResultType.CREATE_ENTRY
    assert entry.options[CONF_POLL_INTERVAL] == 120
    # The saved scope is left alone rather than read as "nothing".
    assert entry.data[CONF_BABIES] == ["adam0001"]


async def test_a_new_entry_keeps_the_email_reauth_needs(hass, fetch_babies):
    """Reauthentication prefills the account email from the entry."""
    fetch_babies([ADAM])
    result = await hass.config_entries.flow.async_init(DOMAIN, context={"source": config_entries.SOURCE_USER})
    result = await hass.config_entries.flow.async_configure(
        result["flow_id"], {CONF_EMAIL: "noam@example.com", CONF_PASSWORD: "secret"}
    )

    assert result["type"] is FlowResultType.CREATE_ENTRY
    assert result["data"][CONF_EMAIL] == "noam@example.com"


async def test_reauth_falls_back_to_the_entry_title(hass):
    """An entry written before the email was stored still prefills its form."""
    entry = MockConfigEntry(
        domain=DOMAIN,
        unique_id="user-123",
        title="noam@example.com",
        data={CONF_REFRESH_TOKEN: "r", CONF_USER_ID: "user-123", CONF_BABIES: ["adam0001"]},
    )
    entry.add_to_hass(hass)

    result = await entry.start_reauth_flow(hass)

    assert result["type"] is FlowResultType.FORM
    assert result["description_placeholders"]["email"] == "noam@example.com"


async def test_a_legacy_entry_can_save_options_without_touching_the_scope(
    hass, account_babies
):
    """An empty list with no flag follows every baby, so the form must show it."""
    account_babies([ADAM, OREN])
    entry = MockConfigEntry(
        domain=DOMAIN,
        unique_id="user-123",
        title="noam@example.com",
        data={
            CONF_EMAIL: "noam@example.com",
            CONF_REFRESH_TOKEN: "r",
            CONF_USER_ID: "user-123",
            CONF_BABIES: [],
        },
    )
    entry.add_to_hass(hass)

    result = await hass.config_entries.options.async_init(entry.entry_id)
    switch = next(
        marker for marker in result["data_schema"].schema if str(marker) == CONF_ALL_BABIES
    )
    # voluptuous stores a supplied default as a factory, so call it.
    assert switch.default() is True

    # Exactly what the form submits back: the switch as shown, nothing picked.
    result = await hass.config_entries.options.async_configure(
        result["flow_id"],
        {CONF_ALL_BABIES: switch.default(), CONF_BABIES: [], CONF_POLL_INTERVAL: 120},
    )

    assert result["type"] is FlowResultType.CREATE_ENTRY
    assert entry.options[CONF_POLL_INTERVAL] == 120
    # Saving made the legacy state explicit rather than dropping it.
    assert entry.data[CONF_ALL_BABIES] is True
