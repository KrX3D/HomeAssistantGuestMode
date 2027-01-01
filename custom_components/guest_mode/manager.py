"""Runtime state and logic shared by all Guest Mode switches."""
from __future__ import annotations

import asyncio
import logging
from datetime import datetime, timedelta
from typing import Any

from homeassistant.config_entries import ConfigEntry
from homeassistant.const import STATE_UNAVAILABLE, STATE_UNKNOWN
from homeassistant.core import (
    CALLBACK_TYPE,
    Context,
    Event,
    EventStateChangedData,
    HomeAssistant,
    State,
    callback,
)
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers import entity_registry as er
from homeassistant.helpers import issue_registry as ir
from homeassistant.helpers.dispatcher import async_dispatcher_send
from homeassistant.helpers.event import (
    async_track_point_in_utc_time,
    async_track_state_change_event,
    async_track_time_interval,
)
from homeassistant.helpers.start import async_at_started
from homeassistant.helpers.storage import Store
from homeassistant.util import dt as dt_util

from .const import (
    CONF_AUTO_OFF_HOURS,
    CONF_AUTOMATIONS_OFF,
    CONF_AUTOMATIONS_ON,
    CONF_ENTITIES_OFF,
    CONF_ENTITIES_ON,
    CONF_SCRIPTS_OFF,
    CONF_SCRIPTS_ON,
    DOMAIN,
    PENDING_MAX_AGE,
    PENDING_RETRY_INTERVAL,
    ZONE_LIST_KEYS,
)

_LOGGER = logging.getLogger(__name__)

# Domains that are restored with a plain turn_on / turn_off. Everything else
# (lights, climate, covers, media players, ...) is restored with scene.apply so
# brightness, setpoints, positions etc. come back too.
SIMPLE_DOMAINS = {"automation", "script", "switch", "input_boolean"}

# States a device can be in after it was turned off.
OFF_STATES = {"off", "closed", "standby"}

# Attributes somebody sets on purpose. Others (temperatures measured, playback
# position, ...) change on their own and say nothing about a manual change.
SETTING_ATTRIBUTES = (
    "brightness", "color_temp_kelvin", "hs_color", "effect",
    "temperature", "target_temp_high", "target_temp_low", "operation_mode",
    "preset_mode", "fan_mode", "swing_mode", "humidity", "mode",
    "percentage", "oscillating", "direction",
    "current_position", "current_tilt_position",
    "volume_level", "is_volume_muted", "source",
)


def _has_value(state: State | None) -> bool:
    return state is not None and state.state not in (STATE_UNAVAILABLE, STATE_UNKNOWN)


def _snapshot(state: State | None) -> dict[str, Any] | None:
    """Return what to compare later to notice a manual change (JSON-safe)."""
    if not _has_value(state):
        return None
    return {
        "state": state.state,
        "attributes": {
            key: list(value) if isinstance(value, tuple) else value
            for key in SETTING_ATTRIBUTES
            if (value := state.attributes.get(key)) is not None
        },
    }


def _still_in_guest_state(rec: dict[str, Any], state: State) -> bool:
    """Whether nobody changed the device since its zone ended.

    A device that was offline has no known state from back then; it must at least
    be on or off the way the zone left it.
    """
    if rec["guest"] is not None:
        return _snapshot(state) == rec["guest"]
    return (state.state not in OFF_STATES) == rec["guest_on"]


def _normalize_records(raw: dict[str, Any]) -> dict[str, dict[str, Any]]:
    """Upgrade records saved by older versions (zone -> {entity: "on"})."""
    records: dict[str, dict[str, Any]] = {}
    for zone_id, value in raw.items():
        if isinstance(value, dict) and isinstance(value.get("entities"), dict):
            records[zone_id] = value
            for entity_id, rec in value["entities"].items():
                if isinstance(rec, str):
                    value["entities"][entity_id] = {"state": rec, "attributes": {}}
            continue
        records[zone_id] = {
            "entities": {
                entity_id: {"state": state, "attributes": {}}
                for entity_id, state in (value or {}).items()
            },
            "since": None,
            "until": None,
        }
    return records


class GuestModeManager:
    """Owns the active-zone records and applies / reverts zone changes.

    A zone is "on" exactly when it has a record here. The records are persisted,
    so the on/off state of every zone survives restarts and reloads.

    Entities (including the WiFi) that could not be restored when their zone ended
    are kept as "pending" (also persisted) and restored once reachable again.
    """

    def __init__(
        self, hass: HomeAssistant, entry: ConfigEntry, store: Store, pending_store: Store
    ) -> None:
        self.hass = hass
        self.entry = entry
        self._store = store
        self._pending_store = pending_store
        self._records: dict[str, dict[str, Any]] = {}
        self._lock = asyncio.Lock()
        self._timers: dict[str, CALLBACK_TYPE] = {}
        self._pending: dict[str, dict[str, Any]] = {}
        self._pending_unsubs: list[CALLBACK_TYPE] = []
        self._started = False

    async def async_load(self) -> None:
        self._records = _normalize_records(await self._store.async_load() or {})
        # An active zone restores its entities itself. Both can only exist after
        # a crash between the two saves.
        self._pending = {
            entity_id: rec
            for entity_id, rec in (await self._pending_store.async_load() or {}).items()
            if not any(entity_id in r["entities"] for r in self._records.values())
        }
        if self._records and self._wifi_entity:
            self._pending.pop(self._wifi_entity, None)

    # ------------------------------------------------------------------
    # Properties / queries
    # ------------------------------------------------------------------

    @property
    def signal(self) -> str:
        return f"{DOMAIN}_update_{self.entry.entry_id}"

    @property
    def zones(self) -> dict[str, dict[str, Any]]:
        return self.entry.data.get("zones", {})

    @property
    def _wifi_entity(self) -> str | None:
        return self.entry.data.get("global_wifi", {}).get("entity")

    @property
    def active_zone_ids(self) -> list[str]:
        return [z for z in self.zones if z in self._records]

    def is_active(self, zone_id: str) -> bool:
        return zone_id in self._records

    def record(self, zone_id: str) -> dict[str, Any] | None:
        return self._records.get(zone_id)

    @callback
    def _notify(self) -> None:
        async_dispatcher_send(self.hass, self.signal)

    def _held_original(self, entity_id: str, *, exclude: str) -> dict[str, Any] | None:
        """Return the original state another active zone saved for an entity."""
        for zone_id, record in self._records.items():
            if zone_id != exclude and entity_id in record["entities"]:
                return record["entities"][entity_id]
        return None

    async def _async_save(self) -> None:
        await self._store.async_save(self._records)

    # ------------------------------------------------------------------
    # Lifecycle
    # ------------------------------------------------------------------

    def async_start(self) -> CALLBACK_TYPE | None:
        """Run start-up housekeeping once Home Assistant has fully started."""
        return async_at_started(self.hass, self._async_started)

    async def _async_started(self, hass: HomeAssistant) -> None:
        self._started = True
        self._cleanup_issues()
        await self.async_restore_pending()
        # Zones deleted while active: put everything back the way it was.
        for zone_id in [z for z in self._records if z not in self.zones]:
            await self.async_deactivate_zone(zone_id)
        now = dt_util.utcnow()
        for zone_id, record in list(self._records.items()):
            until = dt_util.parse_datetime(record["until"]) if record.get("until") else None
            if until and until <= now:
                await self.async_deactivate_zone(zone_id)
            else:
                self._arm_timer(zone_id)
        for zone_id, zone in self.zones.items():
            _, missing = self.resolve(zone)
            self._update_issue(zone_id, zone, missing)

    @callback
    def async_stop(self) -> None:
        for cancel in self._timers.values():
            cancel()
        self._timers.clear()
        self._started = False
        self._track_pending()

    async def async_wait_idle(self) -> None:
        """Wait until a running activation or restore has finished."""
        async with self._lock:
            pass

    # ------------------------------------------------------------------
    # Public actions
    # ------------------------------------------------------------------

    async def async_activate_zone(self, zone_id: str, context: Context | None = None) -> None:
        async with self._lock:
            zone = self.zones.get(zone_id)
            # Already active: do nothing, otherwise the saved *original* states
            # would be overwritten with the guest-mode ones.
            if zone is None or zone_id in self._records:
                return

            valid, missing = self.resolve(zone)
            self._update_issue(zone_id, zone, missing)
            if missing:
                _LOGGER.warning(
                    "Zone '%s': %d configured entities no longer exist and were skipped",
                    zone["name"], len(missing),
                )

            saved: dict[str, dict[str, Any]] = {}
            for key in ZONE_LIST_KEYS:
                for entity_id in valid[key]:
                    if entity_id in saved:
                        continue
                    # Already changed by another active zone: its current state
                    # is the guest-mode one, so take over the saved original.
                    if held := self._held_original(entity_id, exclude=zone_id):
                        saved[entity_id] = held
                        continue
                    state = self.hass.states.get(entity_id)
                    # Not restored yet since the last zone ended: same here.
                    if (rec := self._pending.get(entity_id)) and (
                        not _has_value(state) or _still_in_guest_state(rec, state)
                    ):
                        saved[entity_id] = {
                            "state": rec["state"], "attributes": rec["attributes"]
                        }
                        continue
                    if state:
                        saved[entity_id] = {
                            "state": state.state,
                            "attributes": (
                                {}
                                if entity_id.split(".", 1)[0] in SIMPLE_DOMAINS
                                else dict(state.attributes)
                            ),
                        }

            now = dt_util.utcnow()
            hours = float(zone.get(CONF_AUTO_OFF_HOURS) or 0)
            self._records[zone_id] = {
                "entities": saved,
                "turned_on": [
                    entity_id
                    for key in (CONF_AUTOMATIONS_ON, CONF_SCRIPTS_ON, CONF_ENTITIES_ON)
                    for entity_id in valid[key]
                ],
                "since": now.isoformat(),
                "until": (now + timedelta(hours=hours)).isoformat() if hours > 0 else None,
            }
            await self._async_save()
            # The WiFi is in guest mode again, so it must not be switched back either.
            if obsolete := self._pending.keys() & {*saved, self._wifi_entity}:
                for entity_id in obsolete:
                    del self._pending[entity_id]
                await self._async_pending_changed()
            self._notify()

            for key, domain, service in (
                (CONF_AUTOMATIONS_OFF, "automation", "turn_off"),
                (CONF_AUTOMATIONS_ON, "automation", "turn_on"),
                (CONF_SCRIPTS_OFF, "script", "turn_off"),
                (CONF_SCRIPTS_ON, "script", "turn_on"),
                (CONF_ENTITIES_OFF, "homeassistant", "turn_off"),
                (CONF_ENTITIES_ON, "homeassistant", "turn_on"),
            ):
                for entity_id in valid[key]:
                    await self._call(domain, service, {"entity_id": entity_id}, context)

            if len(self._records) == 1:
                await self._apply_guest_wifi(context)

            self._arm_timer(zone_id)
            self._notify()

    async def async_deactivate_zone(self, zone_id: str, context: Context | None = None) -> None:
        async with self._lock:
            record = self._records.get(zone_id)
            if record is None:
                return

            # Entities another active zone still uses stay in guest mode; that
            # zone holds the same original and restores it when it ends.
            unrestored = await self._restore(
                {
                    entity_id: rec
                    for entity_id, rec in record["entities"].items()
                    if self._held_original(entity_id, exclude=zone_id) is None
                },
                context,
            )
            wifi_entity = self._wifi_entity
            wifi_failed = False
            if len(self._records) == 1 and wifi_entity:
                wifi = {
                    "state": self._wifi_state(guest_active=False),
                    "attributes": {},
                    "on_off_only": True,
                }
                wifi_failed = bool(await self._restore({wifi_entity: wifi}, context))
                # The WiFi setting wins over a zone that lists the same entity.
                unrestored = [e for e in unrestored if e != wifi_entity]

            if unrestored:
                self._add_pending(record, unrestored)
            if wifi_failed:
                self._add_pending(
                    {
                        "entities": {wifi_entity: wifi},
                        "turned_on": [wifi_entity] if wifi["state"] == "off" else [],
                    },
                    [wifi_entity],
                )
            if unrestored or wifi_failed:
                await self._async_pending_changed()

            # Drop the record last, so an interrupted restore can be repeated.
            self._records.pop(zone_id)
            self._cancel_timer(zone_id)
            await self._async_save()
            self._notify()

    async def async_activate_all(self, context: Context | None = None) -> None:
        for zone_id in list(self.zones):
            await self.async_activate_zone(zone_id, context)

    async def async_deactivate_all(self, context: Context | None = None) -> None:
        for zone_id in list(self._records):
            await self.async_deactivate_zone(zone_id, context)

    # ------------------------------------------------------------------
    # Helpers
    # ------------------------------------------------------------------

    def resolve(self, zone: dict[str, Any]) -> tuple[dict[str, list[str]], list[str]]:
        """Split a zone's configured entities into (existing, missing).

        Guest Mode's own entities are skipped so a zone can never switch itself.
        """
        registry = er.async_get(self.hass)
        valid: dict[str, list[str]] = {}
        missing: list[str] = []
        for key in ZONE_LIST_KEYS:
            valid[key] = []
            for entity_id in dict.fromkeys(zone.get(key, [])):
                reg_entry = registry.async_get(entity_id)
                if reg_entry and reg_entry.platform == DOMAIN:
                    continue
                if self.hass.states.get(entity_id):
                    valid[key].append(entity_id)
                else:
                    missing.append(entity_id)
        return valid, missing

    async def _call(
        self, domain: str, service: str, data: dict[str, Any], context: Context | None = None
    ) -> bool:
        """Call a service; one failing entity must not abort the whole zone.

        The caller is linked as parent only, like automations do. With their user
        ID the zone would be applied partly if they may not control every entity.
        """
        try:
            await self.hass.services.async_call(
                domain,
                service,
                data,
                blocking=True,
                context=Context(parent_id=context.id) if context else None,
            )
        except HomeAssistantError as err:
            _LOGGER.warning("Calling %s.%s with %s failed: %s", domain, service, data, err)
            return False
        except Exception:
            _LOGGER.exception("Unexpected error calling %s.%s with %s", domain, service, data)
            return False
        return True

    async def _restore(
        self, saved: dict[str, Any], context: Context | None = None
    ) -> list[str]:
        """Restore entities; return those that are offline or whose call failed."""
        unrestored: list[str] = []
        rich: dict[str, dict[str, Any]] = {}
        for entity_id, rec in saved.items():
            state = rec["state"]
            if state in (STATE_UNAVAILABLE, STATE_UNKNOWN):
                continue
            domain = entity_id.split(".", 1)[0]
            if domain in SIMPLE_DOMAINS and state not in ("on", "off"):
                continue
            if domain == "lock" and state != "locked":
                # Never open a door unattended, e.g. from the auto-off timer.
                _LOGGER.info("Not restoring '%s' to '%s'", entity_id, state)
                continue
            current = self.hass.states.get(entity_id)
            if current is None or current.state == STATE_UNAVAILABLE:
                # Home Assistant silently ignores service calls for these.
                unrestored.append(entity_id)
            elif domain in SIMPLE_DOMAINS or rec.get("on_off_only"):
                svc_domain = domain if domain in ("automation", "script") else "homeassistant"
                if not await self._call(
                    svc_domain,
                    "turn_on" if state == "on" else "turn_off",
                    {"entity_id": entity_id},
                    context,
                ):
                    unrestored.append(entity_id)
            else:
                rich[entity_id] = {**rec.get("attributes", {}), "state": state}
        if rich and not await self._call("scene", "apply", {"entities": rich}, context):
            # One bad entity can fail the whole scene: retry them one by one.
            for entity_id, target in rich.items():
                if len(rich) == 1 or not await self._call(
                    "scene", "apply", {"entities": {entity_id: target}}, context
                ):
                    unrestored.append(entity_id)
        return unrestored

    # --- pending restores ------------------------------------------------

    def _add_pending(self, record: dict[str, Any], entity_ids: list[str]) -> None:
        """Keep the originals of entities that could not be restored."""
        _LOGGER.info("Restoring later, once reachable: %s", ", ".join(entity_ids))
        expires = (dt_util.utcnow() + PENDING_MAX_AGE).isoformat()
        turned_on = record.get("turned_on")
        for entity_id in entity_ids:
            rec = record["entities"][entity_id]
            self._pending[entity_id] = {
                "state": rec["state"],
                "attributes": rec.get("attributes", {}),
                "on_off_only": rec.get("on_off_only", False),
                "expires": expires,
                "guest": _snapshot(self.hass.states.get(entity_id)),
                "guest_on": (
                    entity_id in turned_on
                    if turned_on is not None
                    # Saved by an older version: assume the zone changed it.
                    else rec["state"] in OFF_STATES
                ),
            }

    async def async_restore_pending(self, entity_ids: list[str] | None = None) -> None:
        """Restore pending entities that are back; forget changed and expired ones."""
        async with self._lock:
            if not self._pending and entity_ids is None:
                return
            now = dt_util.utcnow()
            due: dict[str, dict[str, Any]] = {}
            for entity_id in list(self._pending) if entity_ids is None else entity_ids:
                if (rec := self._pending.get(entity_id)) is None:
                    continue
                state = self.hass.states.get(entity_id)
                if dt_util.parse_datetime(rec["expires"]) <= now:
                    _LOGGER.warning("'%s' was not back in time and is not restored", entity_id)
                    del self._pending[entity_id]
                elif not _has_value(state):
                    continue
                elif _still_in_guest_state(rec, state):
                    due[entity_id] = rec
                else:
                    del self._pending[entity_id]

            unrestored = await self._restore(due)
            for entity_id, rec in due.items():
                if entity_id not in unrestored:
                    self._pending.pop(entity_id, None)
                elif guest := _snapshot(self.hass.states.get(entity_id)):
                    rec["guest"] = guest
            await self._async_pending_changed()

    async def _async_pending_changed(self) -> None:
        await self._pending_store.async_save(self._pending)
        self._track_pending()

    @callback
    def _track_pending(self) -> None:
        """Watch the pending entities, if there are any and the entry is loaded."""
        while self._pending_unsubs:
            self._pending_unsubs.pop()()
        if not self._started or not self._pending:
            return

        @callback
        def _state_changed(event: Event[EventStateChangedData]) -> None:
            entity_id = event.data["entity_id"]
            state = event.data["new_state"]
            rec = self._pending.get(entity_id)
            if rec is None or not _has_value(state):
                return
            # Decide now: a change that is undone again still counts as one.
            if not _still_in_guest_state(rec, state):
                del self._pending[entity_id]
            elif _has_value(event.data["old_state"]):
                return  # Only an unrelated attribute; the timer does the retries.
            self.hass.async_create_task(self.async_restore_pending([entity_id]))

        async def _retry(_now: datetime) -> None:
            await self.async_restore_pending()

        self._pending_unsubs = [
            async_track_state_change_event(self.hass, list(self._pending), _state_changed),
            async_track_time_interval(
                self.hass, _retry, PENDING_RETRY_INTERVAL, cancel_on_shutdown=True
            ),
        ]

    def _wifi_state(self, *, guest_active: bool) -> str:
        """Return the configured WiFi state, or its inverse without guests."""
        on_when_guest = self.entry.data["global_wifi"].get("mode", "off") == "on"
        return "on" if on_when_guest == guest_active else "off"

    async def _apply_guest_wifi(self, context: Context | None = None) -> None:
        """Set the WiFi entity to its state for guest mode."""
        if not (wifi_entity := self._wifi_entity):
            return
        if not self.hass.states.get(wifi_entity):
            _LOGGER.warning("Configured WiFi entity '%s' no longer exists", wifi_entity)
            return
        await self._call(
            "homeassistant",
            f"turn_{self._wifi_state(guest_active=True)}",
            {"entity_id": wifi_entity},
            context,
        )

    # --- auto-off timers -------------------------------------------------

    def _cancel_timer(self, zone_id: str) -> None:
        if cancel := self._timers.pop(zone_id, None):
            cancel()

    def _arm_timer(self, zone_id: str) -> None:
        self._cancel_timer(zone_id)
        record = self._records.get(zone_id)
        until = dt_util.parse_datetime(record["until"]) if record and record.get("until") else None
        if until is None:
            return

        @callback
        def _expired(_now: datetime) -> None:
            self._timers.pop(zone_id, None)
            self.hass.async_create_task(self.async_deactivate_zone(zone_id))

        self._timers[zone_id] = async_track_point_in_utc_time(self.hass, _expired, until)

    # --- repair issues ---------------------------------------------------

    def _issue_id(self, zone_id: str) -> str:
        return f"missing_entities_{self.entry.entry_id}_{zone_id}"

    def _update_issue(self, zone_id: str, zone: dict[str, Any], missing: list[str]) -> None:
        if missing:
            ir.async_create_issue(
                self.hass,
                DOMAIN,
                self._issue_id(zone_id),
                is_fixable=False,
                severity=ir.IssueSeverity.WARNING,
                translation_key="missing_entities",
                translation_placeholders={
                    "zone": zone["name"],
                    "entities": ", ".join(missing),
                },
            )
        else:
            ir.async_delete_issue(self.hass, DOMAIN, self._issue_id(zone_id))

    def _cleanup_issues(self) -> None:
        """Drop issues that belong to zones which no longer exist."""
        prefix = f"missing_entities_{self.entry.entry_id}_"
        wanted = {self._issue_id(z) for z in self.zones}
        for domain, issue_id in list(ir.async_get(self.hass).issues):
            if domain == DOMAIN and issue_id.startswith(prefix) and issue_id not in wanted:
                ir.async_delete_issue(self.hass, DOMAIN, issue_id)
