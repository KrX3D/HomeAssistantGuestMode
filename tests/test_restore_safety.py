"""Restoring must be complete, repeatable and limited to permitted users."""
from __future__ import annotations

import asyncio

import pytest
from homeassistant.core import Context, HomeAssistant, ServiceCall
from homeassistant.exceptions import Unauthorized

from .conftest import (
    LIVING,
    STORAGE_KEY,
    install_recorder,
    make_entry,
    setup_entry,
    stored_records,
    switch,
)

ALARM = "automation.alarm"
EMPTY = {key: [] for key in LIVING if key not in ("name", "auto_off_hours")}


def _zone(name: str, **lists: list[str]) -> dict:
    return {**EMPTY, "name": name, "auto_off_hours": 0, **lists}


def _overlapping() -> dict:
    return {
        "a": _zone("A", automations_off=[ALARM]),
        "b": _zone("B", automations_off=[ALARM]),
    }


def _apply_automation_services(hass: HomeAssistant, fail: str | None = None) -> list[Context]:
    """Make automation.turn_on/off really change the state; return the contexts."""
    contexts: list[Context] = []

    def _make(state: str):
        async def _handler(call: ServiceCall) -> None:
            contexts.append(call.context)
            if state == "on" and call.data["entity_id"] == fail:
                raise TimeoutError("device timeout")
            hass.states.async_set(call.data["entity_id"], state)

        return _handler

    hass.services.async_register("automation", "turn_on", _make("on"))
    hass.services.async_register("automation", "turn_off", _make("off"))
    return contexts


async def test_overlap_main_switch_restores_original(hass: HomeAssistant) -> None:
    hass.states.async_set(ALARM, "on")
    await setup_entry(hass, make_entry(_overlapping()))
    _apply_automation_services(hass)

    await switch(hass, "switch.guest_mode", True)
    assert hass.states.get(ALARM).state == "off"
    await switch(hass, "switch.guest_mode", False)

    assert hass.states.get(ALARM).state == "on"


@pytest.mark.parametrize(("first", "last"), [("a", "b"), ("b", "a")])
async def test_overlap_restores_with_last_zone(hass: HomeAssistant, first: str, last: str) -> None:
    hass.states.async_set(ALARM, "on")
    await setup_entry(hass, make_entry(_overlapping()))
    _apply_automation_services(hass)
    await switch(hass, "switch.guest_mode_a", True)
    await switch(hass, "switch.guest_mode_b", True)

    await switch(hass, f"switch.guest_mode_{first}", False)
    assert hass.states.get(ALARM).state == "off"

    await switch(hass, f"switch.guest_mode_{last}", False)
    assert hass.states.get(ALARM).state == "on"


async def test_unexpected_error_does_not_stop_restore(hass: HomeAssistant, hass_storage) -> None:
    hass.states.async_set(ALARM, "on")
    hass.states.async_set("automation.two", "on")
    zone = _zone("A", automations_off=[ALARM, "automation.two"])
    await setup_entry(hass, make_entry({"a": zone}))
    _apply_automation_services(hass, fail=ALARM)
    await switch(hass, "switch.guest_mode_a", True)

    await switch(hass, "switch.guest_mode_a", False)

    assert hass.states.get("automation.two").state == "on"
    assert hass.states.get("switch.guest_mode_a").state == "off"
    assert stored_records(hass_storage) == {}


async def test_failed_scene_is_retried_per_entity(hass: HomeAssistant) -> None:
    hass.states.async_set("light.bad", "on")
    hass.states.async_set("light.good", "on")
    zone = _zone("A", entities_off=["light.bad", "light.good"])
    await setup_entry(hass, make_entry({"a": zone}))
    restored: list[str] = []

    async def _apply(call: ServiceCall) -> None:
        if "light.bad" in call.data["entities"]:
            raise ValueError("bad attribute")
        restored.extend(call.data["entities"])

    hass.services.async_register("scene", "apply", _apply)
    await switch(hass, "switch.guest_mode_a", True)
    await switch(hass, "switch.guest_mode_a", False)

    assert restored == ["light.good"]


async def test_record_kept_until_restored_and_unload_waits(
    hass: HomeAssistant, hass_storage
) -> None:
    hass.states.async_set(ALARM, "on")
    entry = make_entry({"a": _zone("A", automations_off=[ALARM])})
    await setup_entry(hass, entry)
    await switch(hass, "switch.guest_mode_a", True)
    started, release = asyncio.Event(), asyncio.Event()

    async def _slow(call: ServiceCall) -> None:
        started.set()
        await release.wait()

    hass.services.async_register("automation", "turn_on", _slow)
    restore = hass.async_create_task(entry.runtime_data.async_deactivate_zone("a"))
    await started.wait()
    assert "a" in stored_records(hass_storage)

    reload = hass.async_create_task(hass.config_entries.async_reload(entry.entry_id))
    for _ in range(20):
        await asyncio.sleep(0)
    assert not reload.done()

    release.set()
    await restore
    await reload
    await hass.async_block_till_done()
    assert stored_records(hass_storage) == {}
    assert hass.states.get("switch.guest_mode_a").state == "off"


async def test_removing_integration_restores_and_cleans_up(
    hass: HomeAssistant, hass_storage
) -> None:
    hass.states.async_set(ALARM, "on")
    entry = make_entry(_overlapping())
    await setup_entry(hass, entry)
    _apply_automation_services(hass)
    await switch(hass, "switch.guest_mode", True)

    await hass.config_entries.async_remove(entry.entry_id)
    await hass.async_block_till_done()

    assert hass.states.get(ALARM).state == "on"
    assert STORAGE_KEY not in hass_storage


async def test_service_needs_control_permission(
    hass: HomeAssistant, hass_read_only_user, hass_admin_user
) -> None:
    hass.states.async_set(ALARM, "on")
    await setup_entry(hass, make_entry({"a": _zone("A", automations_off=[ALARM])}))
    contexts = _apply_automation_services(hass)
    await switch(hass, "switch.guest_mode_a", True)

    async def _restore(context: Context) -> None:
        await hass.services.async_call(
            "guest_mode", "restore_zone_states", {"zone_id": "a"}, blocking=True, context=context
        )

    with pytest.raises(Unauthorized):
        await _restore(Context(user_id=hass_read_only_user.id))
    assert hass.states.get(ALARM).state == "off"

    allowed = Context(user_id=hass_admin_user.id)
    await _restore(allowed)
    assert hass.states.get(ALARM).state == "on"
    assert contexts[-1].parent_id == allowed.id


@pytest.mark.parametrize(
    ("before", "restored"), [("unlocked", False), ("open", False), ("locked", True)]
)
async def test_lock_is_never_unlocked(hass: HomeAssistant, before: str, restored: bool) -> None:
    hass.states.async_set("lock.door", before)
    await setup_entry(hass, make_entry({"a": _zone("A", entities_off=["lock.door"])}))
    calls = install_recorder(hass)
    await switch(hass, "switch.guest_mode_a", True)
    calls.clear()

    await switch(hass, "switch.guest_mode_a", False)

    assert bool(calls.of("scene", "apply")) is restored
