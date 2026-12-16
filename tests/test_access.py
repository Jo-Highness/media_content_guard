"""Access control (1.1.0): only admins, allowed users and automations may change."""

from __future__ import annotations

import asyncio
import logging

from homeassistant.auth.const import GROUP_ID_ADMIN, GROUP_ID_USER
from homeassistant.config_entries import SOURCE_USER
from homeassistant.core import Context, HomeAssistant
from homeassistant.data_entry_flow import FlowResultType
from homeassistant.exceptions import Unauthorized
from homeassistant.setup import async_setup_component
import pytest

from custom_components.media_content_guard.const import (
    CONF_ALLOWED_USERS,
    CONF_KEYWORDS,
    CONF_RESTRICT_CHANGES,
    DOMAIN,
)
from custom_components.media_content_guard.diagnostics import async_get_config_entry_diagnostics

from .conftest import build_entry_data, play, setup_rule

SWITCH = "switch.content_guard_living_room_active"

# Every mutating path. The switch starts "on", so turn_on is tested separately.
WRITE_CALLS = [
    ("switch", "turn_off", {"entity_id": SWITCH}),
    ("switch", "toggle", {"entity_id": SWITCH}),
    ("homeassistant", "turn_off", {"entity_id": SWITCH}),
    (DOMAIN, "add_keyword", {"rule": "Living room", "keyword": "Paw Patrol"}),
    (DOMAIN, "remove_keyword", {"rule": "Living room", "keyword": "Bibi"}),
]
IDS = [f"{domain}.{service}" for domain, service, _ in WRITE_CALLS]


@pytest.fixture(autouse=True)
async def _base(hass: HomeAssistant, hass_owner_user):
    """The first user becomes owner (= admin); create the owner first."""
    assert await async_setup_component(hass, "homeassistant", {})


async def _user(hass, name: str, *, admin: bool = False):
    return await hass.auth.async_create_user(
        name, group_ids=[GROUP_ID_ADMIN if admin else GROUP_ID_USER]
    )


async def _restricted(hass, allowed: list[str] | None = None, restrict: bool = True):
    entry = await setup_rule(hass)
    hass.config_entries.async_update_entry(
        entry,
        options={
            **entry.data,
            CONF_RESTRICT_CHANGES: restrict,
            CONF_ALLOWED_USERS: allowed or [],
        },
    )
    await hass.async_block_till_done()
    return entry


def _snapshot(entry) -> tuple:
    guard = entry.runtime_data
    return guard.enabled, tuple(guard.keywords)


async def _call(hass, call, user_id: str | None) -> None:
    domain, service, data = call
    await hass.services.async_call(
        domain, service, data, blocking=True, context=Context(user_id=user_id)
    )
    await hass.async_block_till_done()


@pytest.mark.parametrize("call", WRITE_CALLS, ids=IDS)
async def test_other_user_refused_without_side_effect(hass, call, caplog):
    entry = await _restricted(hass)
    tablet = await _user(hass, "Tablet")
    before = _snapshot(entry)
    caplog.set_level(logging.WARNING)
    with pytest.raises(Unauthorized):
        await _call(hass, call, tablet.id)
    await hass.async_block_till_done()
    assert _snapshot(entry) == before
    assert hass.states.get(SWITCH).state == "on"
    assert "refused for user Tablet" in caplog.text


@pytest.mark.parametrize("call", WRITE_CALLS, ids=IDS)
@pytest.mark.parametrize("who", ["admin", "allowed", "system"])
async def test_permitted_callers(hass, call, who):
    user_id = None
    if who != "system":
        user_id = (await _user(hass, "Caller", admin=who == "admin")).id
    entry = await _restricted(hass, allowed=[user_id] if who == "allowed" else [])
    before = _snapshot(entry)
    await _call(hass, call, user_id)
    assert _snapshot(entry) != before


async def test_turn_on_is_guarded_too(hass):
    entry = await _restricted(hass)
    tablet = await _user(hass, "Tablet")
    await _call(hass, ("switch", "turn_off", {"entity_id": SWITCH}), None)
    with pytest.raises(Unauthorized):
        await _call(hass, ("switch", "turn_on", {"entity_id": SWITCH}), tablet.id)
    assert entry.runtime_data.enabled is False


@pytest.mark.parametrize("kind", ["inactive", "deleted", "unknown"])
async def test_invalid_users_refused_even_if_listed(hass, kind):
    user_id = "does-not-exist"
    user = None
    if kind != "unknown":
        user = await _user(hass, "Gone")
        user_id = user.id
    entry = await _restricted(hass, allowed=[user_id])
    if kind == "inactive":
        await hass.auth.async_deactivate_user(user)
    elif kind == "deleted":
        await hass.auth.async_remove_user(user)
    with pytest.raises(Unauthorized):
        await _call(hass, WRITE_CALLS[0], user_id)
    assert entry.runtime_data.enabled is True


async def test_unrestricted_by_default(hass):
    """Entries from 1.0 have neither key: everyone may change, as before."""
    entry = await setup_rule(hass)
    assert CONF_RESTRICT_CHANGES not in entry.data
    tablet = await _user(hass, "Tablet")
    await _call(hass, WRITE_CALLS[0], tablet.id)
    assert entry.runtime_data.enabled is False


async def test_allowed_list_ignored_while_unrestricted(hass):
    entry = await _restricted(hass, restrict=False)
    tablet = await _user(hass, "Tablet")
    await _call(hass, WRITE_CALLS[0], tablet.id)
    assert entry.runtime_data.enabled is False


async def test_entity_without_context_refused(hass):
    entry = await _restricted(hass)
    entity = hass.data["entity_components"]["switch"].get_entity(SWITCH)
    entity._context = None
    with pytest.raises(Unauthorized):
        await entity.async_turn_off()
    assert entry.runtime_data.enabled is True


async def test_parallel_calls_keep_their_own_context(hass):
    """A refused call must not profit from a permitted one running alongside."""
    entry = await _restricted(hass)
    tablet = await _user(hass, "Tablet")
    admin = await _user(hass, "Mum", admin=True)
    results = await asyncio.gather(
        *(
            hass.services.async_call(
                "switch",
                service,
                {"entity_id": SWITCH},
                blocking=True,
                context=Context(user_id=user.id),
            )
            for user, service in [(admin, "turn_on"), (tablet, "turn_off")] * 3
        ),
        return_exceptions=True,
    )
    assert [type(r) for r in results] == [type(None), Unauthorized] * 3
    assert entry.runtime_data.enabled is True


async def test_websocket_call_refused(hass, hass_ws_client):
    """The path a dashboard uses."""
    entry = await _restricted(hass)
    tablet = await _user(hass, "Tablet")
    refresh = await hass.auth.async_create_refresh_token(tablet, "http://client")
    client = await hass_ws_client(hass, hass.auth.async_create_access_token(refresh))
    await client.send_json_auto_id(
        {
            "type": "call_service",
            "domain": "switch",
            "service": "turn_off",
            "target": {"entity_id": SWITCH},
        }
    )
    msg = await client.receive_json()
    assert msg["success"] is False
    assert entry.runtime_data.enabled is True


async def test_restriction_survives_keyword_change(hass, speaker):
    """add_keyword rewrites the options - the access settings must stay."""
    nanny = await _user(hass, "Nanny")
    entry = await _restricted(hass, allowed=[nanny.id])
    await _call(hass, WRITE_CALLS[3], nanny.id)
    assert "Paw Patrol" in entry.options[CONF_KEYWORDS]
    assert entry.options[CONF_RESTRICT_CHANGES] is True
    assert entry.options[CONF_ALLOWED_USERS] == [nanny.id]
    # Enforcement itself is not affected by the restriction.
    play(hass, media_title="Paw Patrol")
    await hass.async_block_till_done(wait_background_tasks=True)
    assert speaker.stops() == 1


def _marker(result, key):
    return next(m for m in result["data_schema"].schema if str(m) == key)


def _form(**extra):
    return {**build_entry_data(), CONF_KEYWORDS: "Lego", **extra}


async def test_config_flow_offers_non_admins_only(hass):
    nanny = await _user(hass, "Nanny")
    await _user(hass, "Mum", admin=True)
    gone = await _user(hass, "Gone")
    await hass.auth.async_deactivate_user(gone)
    result = await hass.config_entries.flow.async_init(DOMAIN, context={"source": SOURCE_USER})
    marker = _marker(result, CONF_ALLOWED_USERS)
    options = result["data_schema"].schema[marker].config["options"]
    assert [o["value"] for o in options] == [nanny.id]
    assert _marker(result, CONF_RESTRICT_CHANGES).default() is False

    result = await hass.config_entries.flow.async_configure(
        result["flow_id"],
        _form(**{CONF_RESTRICT_CHANGES: True, CONF_ALLOWED_USERS: [nanny.id]}),
    )
    assert result["type"] == FlowResultType.CREATE_ENTRY
    assert result["data"][CONF_RESTRICT_CHANGES] is True
    assert result["data"][CONF_ALLOWED_USERS] == [nanny.id]


async def test_options_flow_drops_deleted_users(hass):
    nanny = await _user(hass, "Nanny")
    gone = await _user(hass, "Gone")
    entry = await _restricted(hass, allowed=[nanny.id, gone.id])
    await hass.auth.async_remove_user(gone)
    result = await hass.config_entries.options.async_init(entry.entry_id)
    assert _marker(result, CONF_RESTRICT_CHANGES).default() is True
    assert _marker(result, CONF_ALLOWED_USERS).default() == [nanny.id]
    # Submitting the form unchanged works and keeps the restriction.
    result = await hass.config_entries.options.async_configure(result["flow_id"], _form())
    await hass.async_block_till_done()
    assert result["type"] == FlowResultType.CREATE_ENTRY
    assert entry.options[CONF_RESTRICT_CHANGES] is True
    assert entry.options[CONF_ALLOWED_USERS] == [nanny.id]


async def test_diagnostics_hide_user_ids(hass):
    nanny = await _user(hass, "Nanny")
    entry = await _restricted(hass, allowed=[nanny.id])
    diag = await async_get_config_entry_diagnostics(hass, entry)
    assert nanny.id not in str(diag)
    assert diag["entry"]["options"][CONF_RESTRICT_CHANGES] is True
