"""Rules that were switched off, late players and the ``check`` action."""

from __future__ import annotations

from datetime import timedelta

from freezegun.api import FrozenDateTimeFactory
from homeassistant.components.media_player import MediaPlayerEntityFeature
from homeassistant.core import HomeAssistant, ServiceCall
from homeassistant.helpers import issue_registry as ir
from pytest_homeassistant_custom_component.common import async_fire_time_changed

from custom_components.media_content_guard.const import CONF_AUTO_ENABLE_HOURS, DOMAIN

from .conftest import OTHER_PLAYER, PLAYER, play, setup_rule

SWITCH = "switch.content_guard_living_room_active"


async def _switch(hass: HomeAssistant, action: str) -> None:
    await hass.services.async_call("switch", action, {"entity_id": SWITCH}, blocking=True)


async def _pass_time(hass: HomeAssistant, freezer: FrozenDateTimeFactory, **delta) -> None:
    freezer.tick(timedelta(**delta))
    async_fire_time_changed(hass)
    await hass.async_block_till_done()


async def _set_hours(hass: HomeAssistant, entry, hours: int) -> None:
    hass.config_entries.async_update_entry(
        entry, options={**entry.data, CONF_AUTO_ENABLE_HOURS: hours}
    )
    await hass.async_block_till_done()


async def test_switches_itself_on_again(hass: HomeAssistant, speaker, freezer):
    entry = await setup_rule(hass)
    await _set_hours(hass, entry, 2)
    await _switch(hass, "turn_off")
    play(hass, media_title="Lego City")
    await _pass_time(hass, freezer, hours=1)
    state = hass.states.get(SWITCH)
    assert state.state == "off"
    assert state.attributes["turns_on_at"] - state.attributes["off_since"] == timedelta(hours=2)

    # The deadline survives a restart / reload.
    await hass.config_entries.async_reload(entry.entry_id)
    await hass.async_block_till_done()
    assert hass.states.get(SWITCH).state == "off"
    await _pass_time(hass, freezer, hours=1, minutes=1)
    assert hass.states.get(SWITCH).state == "on"
    assert hass.states.get(SWITCH).attributes["turns_on_at"] is None
    await hass.async_block_till_done(wait_background_tasks=True)
    assert speaker.stops(PLAYER) == 1


async def test_stays_off_by_default_but_reminds(hass: HomeAssistant, speaker, freezer):
    entry = await setup_rule(hass)
    issue_id = f"switched_off_{entry.entry_id}"
    await _switch(hass, "turn_off")
    await _pass_time(hass, freezer, days=6)
    assert ir.async_get(hass).async_get_issue(DOMAIN, issue_id) is None
    # Switching off again must not restart the clock.
    await _switch(hass, "turn_off")
    await _pass_time(hass, freezer, days=1, minutes=1)
    assert hass.states.get(SWITCH).state == "off"
    assert ir.async_get(hass).async_get_issue(DOMAIN, issue_id) is not None
    await _switch(hass, "turn_on")
    assert ir.async_get(hass).async_get_issue(DOMAIN, issue_id) is None


async def test_late_player_clears_the_issue(hass: HomeAssistant, speaker, freezer):
    entry = await setup_rule(hass)
    issue_id = f"missing_players_{entry.entry_id}"
    assert ir.async_get(hass).async_get_issue(DOMAIN, issue_id) is not None
    play(hass, state="idle")
    await _pass_time(hass, freezer, seconds=31)
    assert ir.async_get(hass).async_get_issue(DOMAIN, issue_id) is None
    hass.states.async_remove(PLAYER)
    await _pass_time(hass, freezer, seconds=31)
    assert ir.async_get(hass).async_get_issue(DOMAIN, issue_id) is not None


async def test_turn_off_as_last_resort(hass: HomeAssistant, speaker):
    calls: list[ServiceCall] = []

    async def _turn_off(call: ServiceCall) -> None:
        calls.append(call)
        hass.states.async_set(PLAYER, "off")

    hass.services.async_register("media_player", "turn_off", _turn_off)
    await setup_rule(hass)
    play(hass, media_title="Lego City", supported_features=int(MediaPlayerEntityFeature.TURN_OFF))
    await hass.async_block_till_done(wait_background_tasks=True)
    assert len(calls) == 1
    assert not speaker.calls


async def test_check_explains_the_rule(hass: HomeAssistant, speaker):
    entry = await setup_rule(hass, players=[PLAYER, OTHER_PLAYER, "media_player.gone"])
    await _switch(hass, "turn_off")
    play(hass, media_title="Folge 1", media_album_name="TKKG")
    play(hass, OTHER_PLAYER, media_title="Harmless")
    response = await hass.services.async_call(
        DOMAIN,
        "check",
        {"config_entry_id": entry.entry_id},
        blocking=True,
        return_response=True,
    )
    assert response["active"] is False
    blocked, harmless, gone = response["players"]
    assert blocked["result"] == "blocked"
    assert (blocked["matched_keyword"], blocked["matched_field"]) == ("TKKG", "media_album_name")
    assert blocked["searched"]["media_title"] == "Folge 1"
    assert harmless["result"] == "no_match"
    assert gone["result"] == "missing"
    assert not speaker.calls
