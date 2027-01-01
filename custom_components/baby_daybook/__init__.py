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
from homeassistant.helpers import entity_registry as er
from homeassistant.helpers import issue_registry as ir
from homeassistant.helpers.aiohttp_client import async_get_clientsession
from homeassistant.helpers.entity_component import DATA_INSTANCES
from homeassistant.helpers.typing import ConfigType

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
from .coordinator import (
    BabyDaybookCoordinator,
    cannot_read_issue_prefix,
)
from .services import async_setup_services, async_unload_services
from .sleep import load_sample_schedules

_LOGGER = logging.getLogger(__name__)

# Every platform is forwarded whatever the options say; the two *writing* ones
# create nothing unless the account has switched writing on, which each of them
# checks for itself. Making the forwarded list depend on the option looks tidier and
# is a trap: unload would then be handed the list the option implies *after* the
# change, so a reload that turns writing off never unloads the components it built
# (and the buttons stay on the dashboard, pressing into a refusal). The gate belongs
# in the platform, where the same list is loaded and unloaded.
PLATFORMS: list[Platform] = [
    Platform.BINARY_SENSOR,
    Platform.SENSOR,
    Platform.BUTTON,
    Platform.SWITCH,
]

CONFIG_SCHEMA = cv.config_entry_only_config_schema(DOMAIN)


@dataclass(slots=True)
class BabyDaybookRuntimeData:
    """What ``entry.runtime_data`` holds."""

    api: BabyDaybookApi
    session: BabyDaybookSession
    coordinator: BabyDaybookCoordinator
    setup_snapshot: SetupSnapshot
    # The scope the entities were last published for. The same save can be noticed
    # twice (by the listener registered before the platforms go up, and again by
    # the check after setup returns), and the second time there is nothing to
    # publish and no reason to set the entry up again.
    published_for: SetupSnapshot | None = None


# A save can keep landing while setup restarts; give up rather than spin.
MAX_SETUP_ATTEMPTS = 3

type BabyDaybookConfigEntry = ConfigEntry[BabyDaybookRuntimeData]

# What a running entry was built from: the options and the selected babies.
# Anything else changing in the entry — notably the rotating refresh token — is
# not a reason to tear the integration down.
type SetupSnapshot = tuple[dict[str, Any], list[str], bool]

# PLATFORMS holds the enum members; an entity id starts with the domain they
# stand for (``"sensor"``), which is also how the entity components are keyed.
PLATFORM_DOMAINS = tuple(str(platform) for platform in PLATFORMS)


def _setup_snapshot(entry: ConfigEntry) -> SetupSnapshot:
    return (
        dict(entry.options),
        list(entry.data.get(CONF_BABIES, [])),
        bool(entry.data.get(CONF_ALL_BABIES, False)),
    )


def entry_follows_every_baby(entry: BabyDaybookConfigEntry) -> bool:
    """Whether the entry asks for every baby the account lists.

    The flag, or the legacy empty list that predates it: the same reading the
    coordinator gives the entry, so a report of the effective selection reads
    correctly before the save that changed it has been reloaded.
    """
    return bool(entry.data.get(CONF_ALL_BABIES)) or not entry.data.get(CONF_BABIES)


def baby_is_still_selected(entry: BabyDaybookConfigEntry, baby_uid: str) -> bool:
    """Whether the entry still asks for this baby.

    A save that narrows the selection reaches the entities only through the
    reload it schedules, so an entity asked for its state in between has to
    answer for itself: a reading for a baby the entry no longer selects cannot be
    undone for whoever already read it.
    """
    if entry_follows_every_baby(entry):
        return True
    return baby_uid in entry.data.get(CONF_BABIES, [])


def scope_matches_entry(entry: BabyDaybookConfigEntry) -> bool:
    """Whether the entry still asks for the scope its coordinator was built from.

    A save can land while the platforms are being set up, and the reload it
    schedules only takes the old scope away after entities have been served.
    Asking this before creating or serving one keeps that window from showing
    anything the entry no longer asks for.
    """
    return _setup_snapshot(entry) == entry.runtime_data.setup_snapshot


async def async_setup(hass: HomeAssistant, config: ConfigType) -> bool:
    """Set up the integration's domain.

    Home Assistant calls this once, before any entry: the services live on the
    domain rather than on an entry, so two accounts (two entries) share one
    registration and the handler resolves which one a call is about.
    """
    async_setup_services(hass)
    return True


async def async_setup_entry(hass: HomeAssistant, entry: BabyDaybookConfigEntry) -> bool:
    """Set up Baby Daybook from a config entry."""
    # The prediction table is read and parsed once, here, off the event loop: every
    # prediction asks for it, and a file read on the loop is a blocking call Home
    # Assistant flags (it caught exactly that on the first live install).
    await hass.async_add_executor_job(load_sample_schedules)
    # Registered here as well as in ``async_setup``: a *reload* (an options save,
    # say) tears the entry down and builds it again without re-running the
    # domain's setup, so a service removed with the last entry would otherwise
    # stay missing until Home Assistant restarted. Idempotent, so the ordinary
    # first setup is unaffected.
    async_setup_services(hass)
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
            websession=websession,
            entry=entry,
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
        # The entry changed while the first refresh ran, so this candidate is
        # thrown away and another one is built. Its streams are already running —
        # for the scope this attempt started from — and nothing else will stop
        # them: unload cleans up whatever the entry ends up holding, which is the
        # *next* coordinator. Shut it down before retrying.
        await coordinator.async_shutdown()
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
    # Registered before the platforms go up: a save landing while they are
    # forwarding has to start its reload immediately, not after they return.
    entry.async_on_unload(entry.add_update_listener(_async_update_listener))
    await hass.config_entries.async_forward_entry_setups(entry, PLATFORMS)
    # Registered again, after the forward rather than only at the top of setup:
    # another entry's unload removes the service when it finds no *other loaded*
    # entry, and an entry that is still setting up does not count as loaded. So a
    # second account being set up while the first is removed would leave the
    # service gone — with B completing setup and never putting it back. Calling it
    # here closes that window; it is idempotent, so the ordinary path is a no-op.
    async_setup_services(hass)
    # Anything saved between the last check and the listener landing is still
    # only sitting in the entry: set up again, from what it now says. The
    # listener may already have scheduled this same save, so this is deduplicated.
    _schedule_scope_reload(hass, entry)
    return True


async def async_unload_entry(hass: HomeAssistant, entry: BabyDaybookConfigEntry) -> bool:
    """Unload a config entry."""
    unloaded = await hass.config_entries.async_unload_platforms(entry, PLATFORMS)
    if unloaded:
        # The streams are background tasks of this entry; nothing else stops them.
        await entry.runtime_data.coordinator.async_shutdown()
        # The service is the domain's, so it goes when the last entry does.
        # Checked against the *other* loaded entries: this one's own state during
        # its unload is not something to build the decision on.
        remaining = [
            other
            for other in hass.config_entries.async_loaded_entries(DOMAIN)
            if other.entry_id != entry.entry_id
        ]
        if not remaining:
            async_unload_services(hass)
    return unloaded


async def async_remove_entry(hass: HomeAssistant, entry: BabyDaybookConfigEntry) -> None:
    """Clear this account's repair notices when its entry is removed.

    The notice names a baby the account cannot read and its own advice is to
    remove the entry when the baby cannot be deselected — so removal has to be
    able to clear it. Nothing else will: another account's polls leave these
    notices alone by design, and a notice created by an entry that never finished
    setting up has no coordinator to reconcile it.
    """
    prefix = cannot_read_issue_prefix(str(entry.data.get(CONF_USER_ID, "")))
    for domain, issue_id in list(ir.async_get(hass).issues):
        if domain == DOMAIN and issue_id.startswith(prefix):
            ir.async_delete_issue(hass, DOMAIN, issue_id)


async def _async_update_listener(hass: HomeAssistant, entry: BabyDaybookConfigEntry) -> None:
    """Reload the entry when the options or the baby selection change.

    Home Assistant fires this listener for *every* entry update, including the
    refresh token this integration persists whenever the backend rotates it.
    Reloading then would tear down a perfectly good session — and re-run the
    whole backfill — several times an hour for nothing.
    """
    _schedule_scope_reload(hass, entry)


def _schedule_scope_reload(hass: HomeAssistant, entry: BabyDaybookConfigEntry) -> None:
    """Publish a changed scope to the entities and schedule its one reload.

    The reload takes the excluded entities away, but until it lands whatever
    reads them is otherwise still served a reading for a baby the entry no longer
    selects — and the availability predicate on its own never writes a state.
    """
    snapshot = _setup_snapshot(entry)
    runtime = entry.runtime_data
    if snapshot == runtime.published_for:
        # Nothing about the scope changed (the refresh token rotating, say).
        return
    runtime.published_for = snapshot

    entity_components = hass.data.get(DATA_INSTANCES, {})
    registry = er.async_get(hass)
    for registered in er.async_entries_for_config_entry(registry, entry.entry_id):
        if not registered.entity_id:
            continue
        # The registry's ``platform`` is the integration that provides the entry,
        # so the entity's own domain is what says which component holds it.
        domain = registered.entity_id.partition(".")[0]
        if domain not in PLATFORM_DOMAINS:
            continue
        component = entity_components.get(domain)
        entity = component.get_entity(registered.entity_id) if component else None
        if entity is not None:
            # A write, not a forced update: these entities do not poll, so the
            # update path would look for a source that is not there.
            entity.async_write_ha_state()

    if snapshot == runtime.setup_snapshot:
        # The scope the running coordinator was built from, back again or never
        # left: the entities have been told what they need and nothing has to be
        # set up again.
        return
    # Scheduled rather than awaited: this also fires while the entry is still
    # setting up, where the reload has to wait for that setup to finish.
    hass.config_entries.async_schedule_reload(entry.entry_id)
