"""The Baby Daybook Home Assistant integration."""

from __future__ import annotations

import logging
from dataclasses import dataclass
from datetime import timedelta
from typing import Any

from homeassistant.config_entries import ConfigEntry
from homeassistant.const import Platform
from homeassistant.core import HomeAssistant
from homeassistant.exceptions import ConfigEntryAuthFailed, ConfigEntryNotReady
from homeassistant.helpers import config_validation as cv
from homeassistant.helpers.aiohttp_client import async_get_clientsession

from .api import BabyDaybookApi, BabyDaybookAuthError, BabyDaybookError, BabyDaybookSession
from .const import (
    CONF_ALL_BABIES,
    CONF_BABIES,
    CONF_NAP_COUNT,
    CONF_POLL_INTERVAL,
    CONF_REFRESH_TOKEN,
    CONF_USER_ID,
    DEFAULT_POLL_INTERVAL,
    DOMAIN,
)
from .coordinator import BabyDaybookCoordinator

_LOGGER = logging.getLogger(__name__)

PLATFORMS: list[Platform] = [Platform.BINARY_SENSOR, Platform.SENSOR]

CONFIG_SCHEMA = cv.config_entry_only_config_schema(DOMAIN)


@dataclass(slots=True)
class BabyDaybookRuntimeData:
    """What ``entry.runtime_data`` holds."""

    api: BabyDaybookApi
    session: BabyDaybookSession
    coordinator: BabyDaybookCoordinator
    setup_snapshot: SetupSnapshot


# A save can keep landing while setup restarts; give up rather than spin.
MAX_SETUP_ATTEMPTS = 3

type BabyDaybookConfigEntry = ConfigEntry[BabyDaybookRuntimeData]

# What a running entry was built from: the options and the selected babies.
# Anything else changing in the entry — notably the rotating refresh token — is
# not a reason to tear the integration down.
type SetupSnapshot = tuple[dict[str, Any], list[str], bool]


def _setup_snapshot(entry: ConfigEntry) -> SetupSnapshot:
    return (
        dict(entry.options),
        list(entry.data.get(CONF_BABIES, [])),
        bool(entry.data.get(CONF_ALL_BABIES, False)),
    )


async def async_setup_entry(hass: HomeAssistant, entry: BabyDaybookConfigEntry) -> bool:
    """Set up Baby Daybook from a config entry."""
    session = BabyDaybookSession(
        entry.data[CONF_REFRESH_TOKEN], user_id=str(entry.data.get(CONF_USER_ID, ""))
    )
    websession = async_get_clientsession(hass)

    def _persist_refresh_token(updated: BabyDaybookSession) -> None:
        """The refresh token rotates on every refresh; keep the entry current."""
        if updated.refresh_token == entry.data.get(CONF_REFRESH_TOKEN):
            return
        hass.config_entries.async_update_entry(
            entry,
            data={**entry.data, CONF_REFRESH_TOKEN: updated.refresh_token},
        )

    api = BabyDaybookApi(websession, on_token_refreshed=_persist_refresh_token)

    # Build from the scope the entry has *now*, and check again after polling:
    # an options save can land while the first refresh is in flight (no update
    # listener is registered yet), and the platforms are about to be handed
    # entities for whatever the coordinator polled. Starting again from the newer
    # entry — rather than exposing this candidate and relying on the reload at the
    # end to undo it — is what keeps a narrowed selection from being published at
    # all.
    for _ in range(MAX_SETUP_ATTEMPTS):
        options = entry.options or {}
        setup_snapshot = _setup_snapshot(entry)
        coordinator = BabyDaybookCoordinator(
            hass,
            api=api,
            session=session,
            baby_uids=list(entry.data.get(CONF_BABIES, [])),
            all_babies=bool(entry.data.get(CONF_ALL_BABIES, False)),
            nap_count_override=options.get(CONF_NAP_COUNT),
            update_interval=timedelta(
                seconds=int(options.get(CONF_POLL_INTERVAL, DEFAULT_POLL_INTERVAL))
            ),
        )

        try:
            await coordinator.async_config_entry_first_refresh()
        except ConfigEntryAuthFailed:
            raise
        except BabyDaybookAuthError as err:  # pragma: no cover - first refresh wraps it
            raise ConfigEntryAuthFailed(str(err)) from err
        except BabyDaybookError as err:
            raise ConfigEntryNotReady(str(err)) from err

        if _setup_snapshot(entry) == setup_snapshot:
            break
        _LOGGER.debug(
            "Baby Daybook: the entry changed while the first refresh ran, setting up from it"
        )
    else:
        raise ConfigEntryNotReady("The entry kept changing while setting up")

    entry.runtime_data = BabyDaybookRuntimeData(
        api=api,
        session=session,
        coordinator=coordinator,
        setup_snapshot=setup_snapshot,
    )
    await hass.config_entries.async_forward_entry_setups(entry, PLATFORMS)
    entry.async_on_unload(entry.add_update_listener(_async_update_listener))
    if _setup_snapshot(entry) != setup_snapshot:
        # Anything saved between the last check and the listener below landing is
        # still only sitting in the entry: set up again, from what it now says.
        hass.async_create_task(hass.config_entries.async_reload(entry.entry_id))
    return True


async def async_unload_entry(hass: HomeAssistant, entry: BabyDaybookConfigEntry) -> bool:
    """Unload a config entry."""
    return await hass.config_entries.async_unload_platforms(entry, PLATFORMS)


async def _async_update_listener(hass: HomeAssistant, entry: BabyDaybookConfigEntry) -> None:
    """Reload the entry when the options or the baby selection change.

    Home Assistant fires this listener for *every* entry update, including the
    refresh token this integration persists whenever the backend rotates it.
    Reloading then would tear down a perfectly good session — and re-run the
    whole backfill — several times an hour for nothing.
    """
    if _setup_snapshot(entry) == entry.runtime_data.setup_snapshot:
        return
    await hass.config_entries.async_reload(entry.entry_id)
