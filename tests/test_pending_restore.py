"""Devices that could not be restored when their zone ended are restored later."""
from __future__ import annotations

from datetime import timedelta

import pytest
from homeassistant.core import HomeAssistant, ServiceCall
from homeassistant.exceptions import HomeAssistantError
from homeassistant.util import dt as dt_util
from pytest_homeassistant_custom_component.common import async_fire_time_changed

from .conftest import (
    ENTRY_ID,
    LIVING,
    install_recorder,
    make_entry,
    seed_storage,
    setup_entry,
    stored_records,
    switch,
)

ZONE = "switch.guest_mode_a"
LAMP = "light.lamp"
PLUG = "switch.plug"
PENDING_KEY = f"guest_mode_{ENTRY_ID}_pending_restores"
EMPTY = {key: [] for key in LIVING if key not in ("name", "auto_off_hours")}


def _entry(**lists: list[str]):
    return make_entry({"a": {**EMPTY, "name": "A", "auto_off_hours": 0, **lists}})


def _pending(hass_storage) -> dict:
    return hass_storage.get(PENDING_KEY, {}).get("data", {})


async def _set(hass: HomeAssistant, entity_id: str, state: str, attrs: dict | None = None) -> None:
    hass.states.async_set(entity_id, state, attrs)
    await hass.async_block_till_done()


async def _end_with_lamp_offline(hass: HomeAssistant, entry):
    """Zone turned the lamp off, then ended while the lamp was offline."""
    hass.states.async_set(LAMP, "on", {"brightness": 120})
    hass.states.async_set(PLUG, "on")
    calls = await setup_entry(hass, entry)
    await switch(hass, ZONE, True)
    await _set(hass, LAMP, "off")
    await _set(hass, LAMP, "unavailable")
    calls.clear()
    await switch(hass, ZONE, False)
    return calls


async def _end_with_failing_plug(hass: HomeAssistant, entry) -> None:
    """Zone turned the plug off; restoring it failed although it is available."""
    hass.states.async_set(PLUG, "on")
    await setup_entry(hass, entry)
    await switch(hass, ZONE, True)
    await _set(hass, PLUG, "off")

    async def _fail(call: ServiceCall) -> None:
        raise HomeAssistantError("no response")

    hass.services.async_register("homeassistant", "turn_on", _fail)
    await switch(hass, ZONE, False)


async def test_offline_device_is_restored_when_back(hass: HomeAssistant, hass_storage) -> None:
    calls = await _end_with_lamp_offline(hass, _entry(entities_off=[LAMP, PLUG]))

    # Only the offline one is kept; the zone itself is off.
    assert calls.entity_ids("homeassistant", "turn_on") == [PLUG]
    assert calls.of("scene", "apply") == []
    assert hass.states.get(ZONE).state == "off"
    assert stored_records(hass_storage) == {}
    assert list(_pending(hass_storage)) == [LAMP]
    calls.clear()

    await _set(hass, LAMP, "unknown")
    assert calls.calls == []

    await _set(hass, LAMP, "off")
    [scene] = calls.of("scene", "apply")
    assert scene["entities"] == {LAMP: {"brightness": 120, "state": "on"}}
    assert _pending(hass_storage) == {}

    # Done once: later outages do not restore again.
    await _set(hass, LAMP, "unavailable")
    await _set(hass, LAMP, "off")
    assert len(calls.of("scene", "apply")) == 1


async def test_offline_device_changed_meanwhile_is_left_alone(
    hass: HomeAssistant, hass_storage
) -> None:
    calls = await _end_with_lamp_offline(hass, _entry(entities_off=[LAMP]))

    await _set(hass, LAMP, "on", {"brightness": 20})
    await _set(hass, LAMP, "off")

    assert calls.calls == []
    assert _pending(hass_storage) == {}


async def test_device_the_zone_turned_on(hass: HomeAssistant) -> None:
    hass.states.async_set(PLUG, "off")
    calls = await setup_entry(hass, _entry(entities_on=[PLUG]))
    await switch(hass, ZONE, True)
    await _set(hass, PLUG, "unavailable")
    await switch(hass, ZONE, False)
    assert calls.entity_ids("homeassistant", "turn_off") == []

    await _set(hass, PLUG, "on")

    assert calls.entity_ids("homeassistant", "turn_off") == [PLUG]


async def test_too_late_is_not_restored(hass: HomeAssistant, hass_storage, freezer) -> None:
    calls = await _end_with_lamp_offline(hass, _entry(entities_off=[LAMP]))

    freezer.tick(timedelta(hours=24, seconds=1))
    await _set(hass, LAMP, "off")

    assert calls.calls == []
    assert _pending(hass_storage) == {}


async def test_failed_call_is_retried(hass: HomeAssistant, hass_storage) -> None:
    await _end_with_failing_plug(hass, _entry(entities_off=[PLUG]))
    assert list(_pending(hass_storage)) == [PLUG]
    calls = install_recorder(hass)

    async_fire_time_changed(hass, dt_util.utcnow() + timedelta(minutes=16))
    await hass.async_block_till_done()

    assert calls.entity_ids("homeassistant", "turn_on") == [PLUG]
    assert _pending(hass_storage) == {}


async def test_failed_retry_stays_pending(hass: HomeAssistant, hass_storage) -> None:
    await _end_with_failing_plug(hass, _entry(entities_off=[PLUG]))
    await _set(hass, PLUG, "unavailable")
    await _set(hass, PLUG, "off")
    assert list(_pending(hass_storage)) == [PLUG]

    calls = install_recorder(hass)
    await _set(hass, PLUG, "unavailable")
    await _set(hass, PLUG, "off")
    assert calls.entity_ids("homeassistant", "turn_on") == [PLUG]


async def test_failed_device_changed_and_changed_back(hass: HomeAssistant, hass_storage) -> None:
    await _end_with_failing_plug(hass, _entry(entities_off=[PLUG]))
    calls = install_recorder(hass)

    await _set(hass, PLUG, "on")
    await _set(hass, PLUG, "off")
    async_fire_time_changed(hass, dt_util.utcnow() + timedelta(minutes=16))
    await hass.async_block_till_done()

    assert calls.calls == []
    assert _pending(hass_storage) == {}


@pytest.mark.parametrize(
    ("attrs", "kept"),
    [
        ({"temperature": 25, "current_temperature": 19}, False),
        ({"temperature": 23, "current_temperature": 20}, True),
    ],
)
async def test_only_changed_settings_count(
    hass: HomeAssistant, hass_storage, attrs: dict, kept: bool
) -> None:
    climate = "climate.room"
    hass.states.async_set(climate, "heat", {"temperature": 21, "current_temperature": 19})
    await setup_entry(hass, _entry(entities_on=[climate]))
    await switch(hass, ZONE, True)
    await _set(hass, climate, "heat", {"temperature": 23, "current_temperature": 19})

    async def _fail(call: ServiceCall) -> None:
        raise HomeAssistantError("no response")

    hass.services.async_register("scene", "apply", _fail)
    await switch(hass, ZONE, False)
    assert climate in _pending(hass_storage)

    await _set(hass, climate, "heat", attrs)

    assert (climate in _pending(hass_storage)) is kept


async def test_new_activation_takes_over_the_original(hass: HomeAssistant, hass_storage) -> None:
    calls = await _end_with_lamp_offline(hass, _entry(entities_off=[LAMP]))

    await switch(hass, ZONE, True)
    assert _pending(hass_storage) == {}
    saved = stored_records(hass_storage)["a"]["entities"][LAMP]
    assert saved == {"state": "on", "attributes": {"brightness": 120}}

    await _set(hass, LAMP, "off")
    assert calls.of("scene", "apply") == []  # guest mode is on again

    await switch(hass, ZONE, False)
    [scene] = calls.of("scene", "apply")
    assert scene["entities"][LAMP]["brightness"] == 120


async def test_pending_survives_reload(hass: HomeAssistant, hass_storage) -> None:
    entry = _entry(entities_off=[LAMP])
    calls = await _end_with_lamp_offline(hass, entry)

    assert await hass.config_entries.async_unload(entry.entry_id)
    await _set(hass, LAMP, "off")
    assert calls.calls == []  # nothing listens while unloaded

    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()
    assert len(calls.of("scene", "apply")) == 1
    assert _pending(hass_storage) == {}


async def test_record_of_older_version(hass: HomeAssistant, hass_storage) -> None:
    seed_storage(
        hass_storage,
        {"a": {"entities": {PLUG: {"state": "on", "attributes": {}}}, "since": None, "until": None}},
    )
    hass.states.async_set(PLUG, "unavailable")
    calls = await setup_entry(hass, _entry(entities_off=[PLUG]))
    await switch(hass, ZONE, False)
    assert calls.calls == []

    await _set(hass, PLUG, "off")

    assert calls.entity_ids("homeassistant", "turn_on") == [PLUG]


async def test_offline_lock_is_never_unlocked(hass: HomeAssistant, hass_storage) -> None:
    hass.states.async_set("lock.door", "unlocked")
    await setup_entry(hass, _entry(entities_off=["lock.door"]))
    await switch(hass, ZONE, True)
    await _set(hass, "lock.door", "unavailable")

    await switch(hass, ZONE, False)

    assert _pending(hass_storage) == {}


async def test_removing_integration_drops_pending(hass: HomeAssistant, hass_storage) -> None:
    entry = _entry(entities_off=[LAMP])
    calls = await _end_with_lamp_offline(hass, entry)

    await hass.config_entries.async_remove(entry.entry_id)
    await hass.async_block_till_done()
    await _set(hass, LAMP, "off")

    assert PENDING_KEY not in hass_storage
    assert calls.calls == []
