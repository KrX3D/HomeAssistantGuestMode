"""Global guest WiFi handling."""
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
    OFFICE,
    install_recorder,
    make_entry,
    seed_storage,
    setup_entry,
    switch,
)

WIFI = "switch.guest_wifi"
PENDING_KEY = f"guest_mode_{ENTRY_ID}_pending_restores"
LIVING_SWITCH = "switch.guest_mode_living"
OFFICE_SWITCH = "switch.guest_mode_office"

pytestmark = pytest.mark.usefixtures("entities")


def _wifi_calls(calls, service: str) -> list[str]:
    return [e for e in calls.entity_ids("homeassistant", service) if e == WIFI]


@pytest.mark.parametrize(
    ("mode", "on_activate", "on_deactivate"),
    [("on", "turn_on", "turn_off"), ("off", "turn_off", "turn_on")],
)
async def test_wifi_follows_mode(
    hass: HomeAssistant, mode: str, on_activate: str, on_deactivate: str
) -> None:
    calls = await setup_entry(hass, make_entry(global_wifi={"entity": WIFI, "mode": mode}))

    await switch(hass, LIVING_SWITCH, True)
    assert _wifi_calls(calls, on_activate) == [WIFI]
    calls.clear()

    await switch(hass, LIVING_SWITCH, False)
    assert _wifi_calls(calls, on_deactivate) == [WIFI]


async def test_wifi_only_toggles_on_first_and_last_zone(hass: HomeAssistant) -> None:
    entry = make_entry(
        {"living": dict(LIVING), "office": dict(OFFICE)},
        global_wifi={"entity": WIFI, "mode": "on"},
    )
    calls = await setup_entry(hass, entry)

    await switch(hass, LIVING_SWITCH, True)
    await switch(hass, OFFICE_SWITCH, True)
    assert _wifi_calls(calls, "turn_on") == [WIFI]
    calls.clear()

    await switch(hass, LIVING_SWITCH, False)
    assert _wifi_calls(calls, "turn_off") == []

    await switch(hass, OFFICE_SWITCH, False)
    assert _wifi_calls(calls, "turn_off") == [WIFI]


async def test_no_wifi_configured(hass: HomeAssistant) -> None:
    calls = await setup_entry(hass, make_entry(global_wifi={}))
    await switch(hass, LIVING_SWITCH, True)
    await switch(hass, LIVING_SWITCH, False)

    assert WIFI not in calls.entity_ids("homeassistant", "turn_on")
    assert WIFI not in calls.entity_ids("homeassistant", "turn_off")


async def test_missing_wifi_entity_is_ignored(hass: HomeAssistant) -> None:
    hass.states.async_remove(WIFI)
    calls = await setup_entry(hass, make_entry(global_wifi={"entity": WIFI, "mode": "on"}))

    await switch(hass, LIVING_SWITCH, True)

    assert hass.states.get(LIVING_SWITCH).state == "on"
    assert WIFI not in calls.entity_ids("homeassistant", "turn_on")


async def _set(hass: HomeAssistant, state: str) -> None:
    hass.states.async_set(WIFI, state)
    await hass.async_block_till_done()


async def _end_with_wifi(hass: HomeAssistant, entry, wifi_state: str, guest_state: str = "on"):
    """End guest mode while the WiFi entity is in the given state."""
    calls = await setup_entry(hass, entry)
    await switch(hass, LIVING_SWITCH, True)
    await _set(hass, guest_state)
    await _set(hass, wifi_state)
    calls.clear()
    await switch(hass, LIVING_SWITCH, False)
    return calls


@pytest.mark.parametrize(
    ("mode", "guest_state", "service"), [("on", "on", "turn_off"), ("off", "off", "turn_on")]
)
async def test_offline_wifi_is_switched_back_later(
    hass: HomeAssistant, hass_storage, mode: str, guest_state: str, service: str
) -> None:
    entry = make_entry(global_wifi={"entity": WIFI, "mode": mode})
    calls = await _end_with_wifi(hass, entry, "unavailable", guest_state)
    assert hass.states.get(LIVING_SWITCH).state == "off"
    assert _wifi_calls(calls, service) == []

    await _set(hass, guest_state)

    assert _wifi_calls(calls, service) == [WIFI]
    assert hass_storage[PENDING_KEY]["data"] == {}


async def test_removed_wifi_entity_is_switched_back_when_it_returns(hass: HomeAssistant) -> None:
    calls = await setup_entry(hass, make_entry(global_wifi={"entity": WIFI, "mode": "on"}))
    await switch(hass, LIVING_SWITCH, True)
    hass.states.async_remove(WIFI)
    await switch(hass, LIVING_SWITCH, False)
    assert _wifi_calls(calls, "turn_off") == []

    await _set(hass, "on")

    assert _wifi_calls(calls, "turn_off") == [WIFI]


async def test_offline_wifi_back_in_normal_state_is_left_alone(
    hass: HomeAssistant, hass_storage
) -> None:
    entry = make_entry(global_wifi={"entity": WIFI, "mode": "on"})
    calls = await _end_with_wifi(hass, entry, "unavailable")

    await _set(hass, "off")
    await _set(hass, "on")  # switched on by hand

    assert _wifi_calls(calls, "turn_off") == []
    assert hass_storage[PENDING_KEY]["data"] == {}


async def test_failed_wifi_call_is_retried(hass: HomeAssistant, hass_storage) -> None:
    await setup_entry(hass, make_entry(global_wifi={"entity": WIFI, "mode": "on"}))
    await switch(hass, LIVING_SWITCH, True)
    await _set(hass, "on")

    async def _fail(call: ServiceCall) -> None:
        raise HomeAssistantError("no response")

    hass.services.async_register("homeassistant", "turn_off", _fail)
    await switch(hass, LIVING_SWITCH, False)
    assert list(hass_storage[PENDING_KEY]["data"]) == [WIFI]
    calls = install_recorder(hass)

    async_fire_time_changed(hass, dt_util.utcnow() + timedelta(minutes=16))
    await hass.async_block_till_done()

    assert _wifi_calls(calls, "turn_off") == [WIFI]
    assert hass_storage[PENDING_KEY]["data"] == {}


async def test_new_guest_mode_cancels_switching_wifi_back(
    hass: HomeAssistant, hass_storage
) -> None:
    entry = make_entry(global_wifi={"entity": WIFI, "mode": "on"})
    calls = await _end_with_wifi(hass, entry, "unavailable")

    await switch(hass, LIVING_SWITCH, True)
    assert hass_storage[PENDING_KEY]["data"] == {}
    await _set(hass, "on")

    assert _wifi_calls(calls, "turn_off") == []


async def test_pending_wifi_is_dropped_while_a_zone_is_active(
    hass: HomeAssistant, hass_storage
) -> None:
    """Both can only be stored after a crash between the two saves."""
    seed_storage(hass_storage, {"living": {"entities": {}, "since": None, "until": None}})
    hass_storage[PENDING_KEY] = {
        "version": 1,
        "minor_version": 1,
        "key": PENDING_KEY,
        "data": {
            WIFI: {
                "state": "off",
                "attributes": {},
                "expires": (dt_util.utcnow() + timedelta(hours=1)).isoformat(),
                "guest": None,
                "guest_on": True,
            }
        },
    }
    hass.states.async_set(WIFI, "unavailable")
    calls = await setup_entry(hass, make_entry(global_wifi={"entity": WIFI, "mode": "on"}))

    await _set(hass, "on")

    assert _wifi_calls(calls, "turn_off") == []


async def test_wifi_setting_wins_over_zone_listing_it(hass: HomeAssistant, hass_storage) -> None:
    """The zone saved "on" as original, but without guests the WiFi must be off."""
    hass.states.async_set(WIFI, "on")
    zone = {**LIVING, "entities_on": [WIFI]}
    entry = make_entry({"living": zone}, global_wifi={"entity": WIFI, "mode": "on"})
    calls = await _end_with_wifi(hass, entry, "unavailable")
    assert hass_storage[PENDING_KEY]["data"][WIFI]["state"] == "off"

    await _set(hass, "on")

    assert _wifi_calls(calls, "turn_off") == [WIFI]


async def test_wifi_entity_of_any_domain_is_only_switched(hass: HomeAssistant) -> None:
    """The WiFi setting accepts every entity; only on/off is ever applied."""
    wifi = "remote.router"
    hass.states.async_set(wifi, "on")
    calls = await setup_entry(hass, make_entry(global_wifi={"entity": wifi, "mode": "on"}))

    await switch(hass, LIVING_SWITCH, True)
    await switch(hass, LIVING_SWITCH, False)
    assert calls.entity_ids("homeassistant", "turn_off").count(wifi) == 1

    await switch(hass, LIVING_SWITCH, True)
    hass.states.async_set(wifi, "unavailable")
    await switch(hass, LIVING_SWITCH, False)
    calls.clear()
    hass.states.async_set(wifi, "on")
    await hass.async_block_till_done()
    assert calls.entity_ids("homeassistant", "turn_off") == [wifi]
    assert calls.of("scene", "apply") == []
