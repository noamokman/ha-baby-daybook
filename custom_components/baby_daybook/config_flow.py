"""Config flow: email + password, then pick the baby (or babies)."""

from __future__ import annotations

import logging
from datetime import UTC, datetime
from typing import Any

import voluptuous as vol
from homeassistant.config_entries import ConfigEntry, ConfigFlow, ConfigFlowResult, OptionsFlow
from homeassistant.core import HomeAssistant, callback
from homeassistant.helpers import selector
from homeassistant.helpers.aiohttp_client import async_get_clientsession

from .api import BabyDaybookApi, BabyDaybookAuthError, BabyDaybookError, BabyDaybookSession
from .const import (
    CONF_ALL_BABIES,
    CONF_BABIES,
    CONF_EMAIL,
    CONF_ENABLE_WRITES,
    CONF_NAP_COUNT,
    CONF_PASSWORD,
    CONF_POLL_INTERVAL,
    CONF_REFRESH_TOKEN,
    CONF_USER_ID,
    DEFAULT_ENABLE_WRITES,
    DEFAULT_POLL_INTERVAL,
    DOMAIN,
    MAX_POLL_INTERVAL,
    MIN_POLL_INTERVAL,
)
from .sleep import PREDICTION_MAX_AGE_MONTHS, PREDICTION_MIN_AGE_MONTHS

_LOGGER = logging.getLogger(__name__)


def _credentials_schema(default_email: str = "") -> vol.Schema:
    return vol.Schema(
        {
            vol.Required(CONF_EMAIL, default=default_email): selector.TextSelector(
                selector.TextSelectorConfig(type=selector.TextSelectorType.EMAIL)
            ),
            vol.Required(CONF_PASSWORD): selector.TextSelector(
                selector.TextSelectorConfig(type=selector.TextSelectorType.PASSWORD)
            ),
        }
    )


async def _async_fetch_babies(
    hass: HomeAssistant, email: str, password: str
) -> tuple[dict[str, Any], list[dict[str, Any]]]:
    """Sign in and return (sign-in payload, babies)."""
    api = BabyDaybookApi(async_get_clientsession(hass))
    session = await api.async_sign_in(email, password)
    babies = await api.async_list_babies(session)
    return {"session": session, "babies": babies}, babies


def _baby_label(baby: dict[str, Any]) -> str:
    name = str(baby.get("name") or "Baby")
    birthday = baby.get("birthdayMillis")
    if not birthday:
        return name
    born = datetime.fromtimestamp(int(birthday) / 1000, tz=UTC)
    return f"{name} ({born:%Y-%m-%d})"


class BabyDaybookConfigFlow(ConfigFlow, domain=DOMAIN):
    """Handle a config flow for Baby Daybook."""

    VERSION = 1

    def __init__(self) -> None:
        self._email = ""
        self._password = ""
        self._session = None
        self._babies: list[dict[str, Any]] = []

    async def async_step_user(self, user_input: dict[str, Any] | None = None) -> ConfigFlowResult:
        """Ask for the account credentials."""
        errors: dict[str, str] = {}
        if user_input is not None:
            self._email = str(user_input[CONF_EMAIL]).strip()
            self._password = str(user_input[CONF_PASSWORD])
            try:
                result, babies = await _async_fetch_babies(self.hass, self._email, self._password)
            except BabyDaybookAuthError as err:
                errors["base"] = "invalid_auth"
                _LOGGER.debug("Baby Daybook sign-in rejected: %s", err)
            except BabyDaybookError:
                errors["base"] = "cannot_connect"
            else:
                self._session = result["session"]
                self._babies = babies
                if not babies:
                    errors["base"] = "no_babies"
                else:
                    await self.async_set_unique_id(self._session.user_id)
                    self._abort_if_unique_id_configured()
                    if len(babies) == 1:
                        return self.async_create_entry(
                            title=self._email,
                            data=self._entry_data([str(babies[0]["uid"])]),
                        )
                    return await self.async_step_babies()

        return self.async_show_form(
            step_id="user",
            data_schema=_credentials_schema(self._email),
            errors=errors,
        )

    async def async_step_babies(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Pick which babies to expose (only shown when the account has several)."""
        errors: dict[str, str] = {}
        if user_input is not None:
            all_babies = bool(user_input.get(CONF_ALL_BABIES))
            selected = list(user_input.get(CONF_BABIES) or [])
            if not all_babies and not selected:
                # An empty list is not "every baby": that would widen what is
                # published from a form that says it narrows it.
                errors[CONF_BABIES] = "select_at_least_one"
            else:
                return self.async_create_entry(
                    title=self._email, data=self._entry_data(selected, all_babies)
                )

        options = [
            selector.SelectOptionDict(value=str(baby["uid"]), label=_baby_label(baby))
            for baby in self._babies
        ]
        return self.async_show_form(
            step_id="babies",
            data_schema=vol.Schema(
                {
                    vol.Required(CONF_ALL_BABIES, default=False): selector.BooleanSelector(),
                    vol.Optional(CONF_BABIES, default=[option["value"] for option in options]):
                        selector.SelectSelector(
                            selector.SelectSelectorConfig(
                                options=options, multiple=True, mode=selector.SelectSelectorMode.LIST
                            )
                        ),
                }
            ),
            errors=errors,
        )

    async def async_step_reauth(self, entry_data: dict[str, Any]) -> ConfigFlowResult:
        """Recover a session the backend has revoked."""
        # The title is the account email, so an entry that predates storing it
        # still prefills the form instead of asking for a blank one.
        self._email = str(
            entry_data.get(CONF_EMAIL) or self._get_reauth_entry().title or ""
        )
        return await self.async_step_reauth_confirm()

    async def async_step_reauth_confirm(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        entry = self._get_reauth_entry()
        errors: dict[str, str] = {}
        if user_input is not None:
            try:
                result, _babies = await _async_fetch_babies(
                    self.hass, str(user_input[CONF_EMAIL]).strip(), str(user_input[CONF_PASSWORD])
                )
            except BabyDaybookAuthError:
                errors["base"] = "invalid_auth"
            except BabyDaybookError:
                errors["base"] = "cannot_connect"
            else:
                self._session = result["session"]
                # Valid credentials for a *different* account would otherwise
                # overwrite this entry's token while its unique id and saved
                # baby selection still belong to the original one.
                await self.async_set_unique_id(self._session.user_id)
                if entry.unique_id is not None:
                    self._abort_if_unique_id_mismatch(reason="wrong_account")
                return self.async_update_reload_and_abort(
                    entry,
                    data_updates={
                        CONF_REFRESH_TOKEN: self._session.refresh_token,
                        CONF_USER_ID: self._session.user_id,
                        CONF_EMAIL: str(user_input[CONF_EMAIL]).strip(),
                    },
                )

        return self.async_show_form(
            step_id="reauth_confirm",
            data_schema=_credentials_schema(self._email),
            errors=errors,
            description_placeholders={"email": self._email},
        )

    @staticmethod
    @callback
    def async_get_options_flow(config_entry: ConfigEntry) -> OptionsFlow:
        return BabyDaybookOptionsFlow()

    def _entry_data(
        self, baby_uids: list[str], all_babies: bool = False
    ) -> dict[str, Any]:
        """Everything a fresh entry is built from."""
        return {
            # Reauthentication reads the email back to prefill its form, so it
            # has to be stored — only the password is never kept.
            CONF_EMAIL: self._email,
            CONF_REFRESH_TOKEN: self._session.refresh_token,
            CONF_USER_ID: self._session.user_id,
            CONF_BABIES: baby_uids,
            CONF_ALL_BABIES: all_babies,
        }


class BabyDaybookOptionsFlow(OptionsFlow):
    """Reconcile interval, nap-count override, and which babies to expose."""

    async def async_step_init(self, user_input: dict[str, Any] | None = None) -> ConfigFlowResult:
        entry = self.config_entry

        errors: dict[str, str] = {}
        if user_input is not None:
            # The baby fields are only offered when the account listed profiles,
            # so their absence means the editor was not shown — not that the user
            # chose nothing. Saving poll interval or nap count must still work.
            offered = CONF_BABIES in user_input or CONF_ALL_BABIES in user_input
            all_babies = bool(
                user_input.pop(CONF_ALL_BABIES, entry.data.get(CONF_ALL_BABIES, False))
            )
            selected = list(
                user_input.pop(CONF_BABIES, entry.data.get(CONF_BABIES, [])) or []
            )
            if offered and not all_babies and not selected:
                errors[CONF_BABIES] = "select_at_least_one"
            else:
                if all_babies != bool(entry.data.get(CONF_ALL_BABIES, False)) or list(
                    selected
                ) != list(entry.data.get(CONF_BABIES, [])):
                    self.hass.config_entries.async_update_entry(
                        entry,
                        data={
                            **entry.data,
                            CONF_BABIES: selected,
                            CONF_ALL_BABIES: all_babies,
                        },
                    )
                return self.async_create_entry(title="", data=_clean_options(user_input))

        babies = await self._async_account_babies(entry)
        baby_options = [
            selector.SelectOptionDict(value=uid, label=_baby_label(profile))
            for uid, profile in babies.items()
        ]

        schema: dict[Any, Any] = {
            # The headline setting, and the only one that can change the baby's
            # real log: read-only is what this integration does unless someone
            # deliberately turns this on. A plain default, not a suggested value —
            # an untouched checkbox submitting False is exactly right here.
            vol.Optional(
                CONF_ENABLE_WRITES,
                default=entry.options.get(
                    CONF_ENABLE_WRITES, DEFAULT_ENABLE_WRITES
                ),
            ): selector.BooleanSelector(),
            vol.Optional(
                CONF_POLL_INTERVAL,
                default=entry.options.get(CONF_POLL_INTERVAL, DEFAULT_POLL_INTERVAL),
            ): vol.All(vol.Coerce(int), vol.Range(min=MIN_POLL_INTERVAL, max=MAX_POLL_INTERVAL)),
            vol.Optional(
                CONF_NAP_COUNT,
                # A suggested value, not a default: a default is applied to the
                # submitted form even when the field is left alone, and the
                # number selector rejects the None that "no override saved"
                # would then insert — saving the form would fail. It also lets
                # the field be cleared, which a default would restore.
                description={"suggested_value": entry.options.get(CONF_NAP_COUNT)},
            ): selector.NumberSelector(
                selector.NumberSelectorConfig(
                    min=0,
                    max=6,
                    step=1,
                    mode=selector.NumberSelectorMode.BOX,
                )
            ),
        }
        if baby_options:
            # An entry written before the switch existed follows every baby with
            # an empty list, so the form shows that rather than a switch that is
            # off while the coordinator follows all of them.
            follows_every_baby = bool(entry.data.get(CONF_ALL_BABIES)) or not entry.data.get(
                CONF_BABIES
            )
            schema[vol.Required(CONF_ALL_BABIES, default=follows_every_baby)] = (
                selector.BooleanSelector()
            )
            schema[
                vol.Optional(CONF_BABIES, default=list(entry.data.get(CONF_BABIES, [])))
            ] = selector.SelectSelector(
                selector.SelectSelectorConfig(
                    options=baby_options, multiple=True, mode=selector.SelectSelectorMode.LIST
                )
            )
        return self.async_show_form(
            step_id="init",
            data_schema=vol.Schema(schema),
            errors=errors,
            description_placeholders={
                "min_age": str(PREDICTION_MIN_AGE_MONTHS),
                "max_age": str(PREDICTION_MAX_AGE_MONTHS),
            },
        )

    async def _async_account_babies(self, entry: ConfigEntry) -> dict[str, dict[str, Any]]:
        """Every baby on the account, so a deselected baby can be offered again.

        Read on demand rather than from the coordinator's payload: a poll only
        loads the babies this entry is set up for, and this form has to work when
        the entry is *not* running — which is exactly when a selection that no
        longer matches the account needs fixing.
        """
        runtime = getattr(entry, "runtime_data", None)
        profiles: list[dict[str, Any]] = []
        try:
            if runtime is not None:
                profiles = await runtime.api.async_list_babies(runtime.session)
            else:
                api = BabyDaybookApi(async_get_clientsession(self.hass))
                session = BabyDaybookSession(
                    entry.data[CONF_REFRESH_TOKEN],
                    user_id=str(entry.data.get(CONF_USER_ID, "")),
                )
                profiles = await api.async_list_babies(session)
        except (BabyDaybookError, KeyError) as err:
            _LOGGER.debug("Baby Daybook: could not list the account's babies: %s", err)

        babies = {str(profile.get("uid")): profile for profile in profiles}
        if babies:
            return babies

        # Offline or rejected: offer what the coordinator already holds.
        coordinator = getattr(runtime, "coordinator", None)
        data = getattr(coordinator, "data", None)
        return {uid: baby.profile for uid, baby in (data.babies if data else {}).items()}


def _clean_options(user_input: dict[str, Any]) -> dict[str, Any]:
    options = dict(user_input)
    nap_count = options.get(CONF_NAP_COUNT)
    if nap_count in (None, ""):
        options.pop(CONF_NAP_COUNT, None)
    else:
        options[CONF_NAP_COUNT] = int(nap_count)
    return options
