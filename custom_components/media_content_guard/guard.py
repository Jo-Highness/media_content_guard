"""Runtime of one Media Content Guard rule: watch players, stop blocked content."""

from __future__ import annotations

import asyncio
from collections.abc import Callable
from datetime import datetime, timedelta
import logging
from typing import Any

from homeassistant.components.media_player import (
    DOMAIN as MEDIA_PLAYER_DOMAIN,
    SERVICE_MEDIA_PAUSE,
    SERVICE_MEDIA_STOP,
    MediaPlayerEntityFeature,
)
from homeassistant.config_entries import ConfigEntry
from homeassistant.const import ATTR_ENTITY_ID, ATTR_SUPPORTED_FEATURES, SERVICE_TURN_OFF
from homeassistant.core import (
    CALLBACK_TYPE,
    Context,
    Event,
    EventStateChangedData,
    HomeAssistant,
    State,
    callback,
)
from homeassistant.exceptions import HomeAssistantError, Unauthorized
from homeassistant.helpers import issue_registry as ir
from homeassistant.helpers.event import (
    async_track_state_change_event,
    async_track_time_interval,
)
from homeassistant.helpers.storage import Store
from homeassistant.util import dt as dt_util, slugify

from . import const
from .const import (
    ACTION_TURN_OFF,
    ACTION_TURN_ON,
    ATTR_BLOCKED_AT,
    ATTR_ENTRY_ID,
    ATTR_MATCHED_FIELD,
    ATTR_MATCHED_KEYWORD,
    ATTR_MEDIA_ALBUM,
    ATTR_MEDIA_ARTIST,
    ATTR_MEDIA_TITLE,
    ATTR_PLAYER,
    ATTR_RULE_NAME,
    CONF_ALLOWED_USERS,
    CONF_AUTO_ENABLE_HOURS,
    CONF_FIELDS,
    CONF_KEYWORDS,
    CONF_NAME,
    CONF_PLAYERS,
    CONF_RESTRICT_CHANGES,
    DEFAULT_FIELDS,
    DOMAIN,
    EVENT_BLOCKED,
    OFF_REMINDER_AFTER,
    POLL_INTERVAL,
    RESULT_BLOCKED,
    RESULT_MISSING,
    RESULT_NO_MATCH,
    RESULT_NOT_PLAYING,
    SAVE_DELAY,
    STATE_PLAYING,
    STORAGE_KEY_PREFIX,
    STORAGE_VERSION,
)
from .matching import Match, find_match, parse_keywords

_LOGGER = logging.getLogger(__name__)


def missing_players_issue_id(entry_id: str) -> str:
    """Return the repair issue id for missing players of an entry."""
    return f"missing_players_{entry_id}"


def switched_off_issue_id(entry_id: str) -> str:
    """Return the repair issue id for a rule that has been off for long."""
    return f"switched_off_{entry_id}"


class ContentGuard:
    """Watch the players of one rule and stop content that matches a keyword.

    Robustness, carried over from the original YAML automation and extended:

    * checked when a player starts ``playing`` **and** whenever one of the
      searched attributes changes while it plays (next track, new album, …);
    * blocked content is stopped in a loop (every 2 s) for as long as the
      player keeps playing it - each round re-reads the current state, so the
      loop ends as soon as harmless content plays or the guard is switched off;
    * at most one loop per player; further triggers while it runs are absorbed;
    * extra safety net: a check after Home Assistant has started, when the
      guard is switched on, after a reload and every 30 s.
    """

    def __init__(self, hass: HomeAssistant, entry: ConfigEntry) -> None:
        self.hass = hass
        self.entry = entry
        conf = {**entry.data, **entry.options}
        self.name: str = conf.get(CONF_NAME) or entry.title
        self.slug: str = slugify(self.name) or entry.entry_id[:8]
        self.players: list[str] = list(conf.get(CONF_PLAYERS, []))
        self.keywords: list[str] = parse_keywords(conf.get(CONF_KEYWORDS, []))
        self.fields: list[str] = list(conf.get(CONF_FIELDS) or DEFAULT_FIELDS)
        self.restrict_changes = bool(conf.get(CONF_RESTRICT_CHANGES, False))
        self.allowed_users: frozenset[str] = frozenset(conf.get(CONF_ALLOWED_USERS) or ())

        self.auto_enable_after = timedelta(hours=float(conf.get(CONF_AUTO_ENABLE_HOURS) or 0))

        self.enabled = True
        self.off_since: datetime | None = None
        self.block_count = 0
        self.last_block: dict[str, Any] | None = None

        self._store: Store[dict[str, Any]] = Store(
            hass, STORAGE_VERSION, f"{STORAGE_KEY_PREFIX}{entry.entry_id}"
        )
        self._tasks: dict[str, asyncio.Task[None]] = {}
        self._listeners: list[CALLBACK_TYPE] = []
        self._unloaded = False
        self._missing: list[str] | None = None

    # ------------------------------------------------------------------
    # Lifecycle
    # ------------------------------------------------------------------
    async def async_setup(self) -> None:
        """Restore the saved state and start watching the players."""
        stored = await self._store.async_load() or {}
        self.enabled = bool(stored.get("enabled", True))
        if not self.enabled:
            # Stores written before this field existed: count from now on.
            off_since = dt_util.parse_datetime(stored.get("off_since") or "")
            self.off_since = off_since or dt_util.utcnow()
        self.block_count = int(stored.get("block_count", 0))
        self.last_block = stored.get("last_block")

        if self.players:
            self.entry.async_on_unload(
                async_track_state_change_event(self.hass, self.players, self._async_on_state)
            )
        self.entry.async_on_unload(
            async_track_time_interval(
                self.hass, self._async_poll, POLL_INTERVAL, name=f"{DOMAIN} {self.name} check"
            )
        )
        self.entry.async_on_unload(self._async_shutdown)

    async def _async_shutdown(self) -> None:
        """Stop running loops and write the state on unload.

        Saved right away (not delayed) so a reload directly afterwards - e.g.
        after editing the blocklist - reads the current switch state.
        """
        self._unloaded = True
        for task in list(self._tasks.values()):
            task.cancel()
        self._tasks.clear()
        await self._store.async_save(self._data_to_save())

    @callback
    def async_check_missing_players(self) -> None:
        """Raise (or clear) a repair issue for players that no longer exist.

        Repeated with every poll: a player that loads late clears the issue, and
        one that is removed while Home Assistant runs is reported.
        """
        if not self.hass.is_running:
            return
        missing = [p for p in self.players if self.hass.states.get(p) is None]
        if missing == self._missing:
            return
        self._missing = missing
        issue_id = missing_players_issue_id(self.entry.entry_id)
        if not missing:
            ir.async_delete_issue(self.hass, DOMAIN, issue_id)
            return
        ir.async_create_issue(
            self.hass,
            DOMAIN,
            issue_id,
            is_fixable=False,
            severity=ir.IssueSeverity.WARNING,
            translation_key="missing_players",
            translation_placeholders={"name": self.name, "entities": ", ".join(missing)},
        )

    # ------------------------------------------------------------------
    # Listeners for entities
    # ------------------------------------------------------------------
    @callback
    def async_add_listener(self, update_callback: CALLBACK_TYPE) -> Callable[[], None]:
        """Register an entity callback; returns a function to remove it."""
        self._listeners.append(update_callback)

        def _remove() -> None:
            if update_callback in self._listeners:
                self._listeners.remove(update_callback)

        return _remove

    @callback
    def _async_notify(self) -> None:
        for update_callback in list(self._listeners):
            update_callback()

    # ------------------------------------------------------------------
    # Access control
    # ------------------------------------------------------------------
    async def async_check_permission(self, context: Context, action: str) -> None:
        """Raise :class:`Unauthorized` if ``context`` may not change this rule.

        With ``restrict_changes`` enabled only these callers are allowed:
        calls without a user (automations, the system), active admins and the
        active users listed in ``allowed_users``. Unknown or inactive users
        are refused (fail closed). Admins are always allowed because they can
        switch the restriction off anyway.
        """
        if not self.restrict_changes:
            return
        user_id = context.user_id
        if user_id is None:
            return
        user = await self.hass.auth.async_get_user(user_id)
        if user is not None and user.is_active and (user.is_admin or user_id in self.allowed_users):
            return
        _LOGGER.warning(
            "%s: %s refused for user %s (%s) - not allowed to change this rule",
            self.name,
            action,
            user.name if user is not None else "<unknown>",
            user_id,
        )
        raise Unauthorized(
            context=context,
            user_id=user_id,
            config_entry_id=self.entry.entry_id,
            permission=action,
        )

    # ------------------------------------------------------------------
    # Public actions
    # ------------------------------------------------------------------
    async def async_set_enabled(self, enabled: bool, *, context: Context) -> None:
        """Switch the guard on or off. Switching on checks right away.

        ``context`` is mandatory so no caller can skip the permission check,
        which runs before any state is touched.
        """
        await self.async_check_permission(context, ACTION_TURN_ON if enabled else ACTION_TURN_OFF)
        self._async_apply_enabled(enabled)

    @callback
    def _async_apply_enabled(self, enabled: bool) -> None:
        if enabled:
            self.off_since = None
        elif self.enabled or self.off_since is None:
            self.off_since = dt_util.utcnow()
        self.enabled = enabled
        self._store.async_delay_save(self._data_to_save, SAVE_DELAY)
        self._async_notify()
        if enabled:
            ir.async_delete_issue(self.hass, DOMAIN, switched_off_issue_id(self.entry.entry_id))
            self.async_check_all()

    @property
    def turns_on_at(self) -> datetime | None:
        """When the rule switches itself on again (``None`` = it does not)."""
        if self.off_since is None or not self.auto_enable_after:
            return None
        return self.off_since + self.auto_enable_after

    @callback
    def async_check_switched_off(self) -> None:
        """Switch on again when due, or remind of a rule that was left off."""
        if self.enabled or self.off_since is None:
            return
        now = dt_util.utcnow()
        if self.turns_on_at is not None:
            if now >= self.turns_on_at:
                _LOGGER.info("%s: switched on again automatically", self.name)
                self._async_apply_enabled(True)
            return
        if now - self.off_since < OFF_REMINDER_AFTER:
            return
        ir.async_create_issue(
            self.hass,
            DOMAIN,
            switched_off_issue_id(self.entry.entry_id),
            is_fixable=False,
            severity=ir.IssueSeverity.WARNING,
            translation_key="switched_off",
            translation_placeholders={
                "name": self.name,
                "date": dt_util.as_local(self.off_since).date().isoformat(),
            },
        )

    def match_state(self, state: State | None) -> Match | None:
        """Return the keyword match for a player state (``None`` = harmless)."""
        if state is None or not self.keywords:
            return None
        return find_match(state.attributes, self.keywords, self.fields)

    def explain(self) -> dict[str, Any]:
        """Tell for every player whether this rule would stop it, and why (not)."""
        players = []
        for entity_id in self.players:
            state = self.hass.states.get(entity_id)
            match = self.match_state(state)
            if state is None:
                result = RESULT_MISSING
            elif state.state != STATE_PLAYING:
                result = RESULT_NOT_PLAYING
            else:
                result = RESULT_BLOCKED if match else RESULT_NO_MATCH
            players.append(
                {
                    ATTR_ENTITY_ID: entity_id,
                    "state": state.state if state else None,
                    "result": result,
                    ATTR_MATCHED_KEYWORD: match.keyword if match else None,
                    ATTR_MATCHED_FIELD: match.field if match else None,
                    "searched": {
                        field: state.attributes.get(field) if state else None
                        for field in self.fields
                    },
                }
            )
        return {ATTR_RULE_NAME: self.name, "active": self.enabled, "players": players}

    @callback
    def async_check_all(self) -> None:
        """Check every player of this rule."""
        for entity_id in self.players:
            self._async_check(self.hass.states.get(entity_id))

    # ------------------------------------------------------------------
    # Triggers
    # ------------------------------------------------------------------
    @callback
    def _async_on_state(self, event: Event[EventStateChangedData]) -> None:
        new_state = event.data["new_state"]
        if new_state is None or new_state.state != STATE_PLAYING:
            return
        old_state = event.data["old_state"]
        if (
            old_state is not None
            and old_state.state == STATE_PLAYING
            and all(
                old_state.attributes.get(field) == new_state.attributes.get(field)
                for field in self.fields
            )
        ):
            # Only position/volume changed - nothing new to look at. The poll
            # still covers this player.
            return
        self._async_check(new_state)

    @callback
    def _async_poll(self, _now: datetime) -> None:
        self.async_check_missing_players()
        self.async_check_switched_off()
        self.async_check_all()

    @callback
    def _async_check(self, state: State | None) -> None:
        """Start an enforcement loop if ``state`` plays blocked content."""
        if self._unloaded or not self.enabled or state is None:
            return
        if state.state != STATE_PLAYING:
            return
        entity_id = state.entity_id
        running = self._tasks.get(entity_id)
        if running is not None and not running.done():
            return  # the running loop re-checks on every round
        if self.match_state(state) is None:
            return
        self._tasks[entity_id] = self.entry.async_create_background_task(
            self.hass,
            self._async_enforce(entity_id),
            name=f"{DOMAIN} stop {entity_id}",
        )

    # ------------------------------------------------------------------
    # Enforcement
    # ------------------------------------------------------------------
    async def _async_enforce(self, entity_id: str) -> None:
        """Stop the player until it no longer plays blocked content."""
        try:
            for attempt in range(const.MAX_STOP_ATTEMPTS):
                state = self.hass.states.get(entity_id)
                # Fresh evaluation in every round (never trust a stale match).
                if self._unloaded or not self.enabled or state is None:
                    return
                if state.state != STATE_PLAYING:
                    return
                match = self.match_state(state)
                if match is None:
                    return
                if attempt == 0:
                    self._async_record_block(state, match)
                await self._async_stop(state)
                await asyncio.sleep(const.STOP_RETRY_DELAY)
            _LOGGER.warning(
                "%s: %s still plays blocked content after %s stop attempts; "
                "will try again with the next check",
                self.name,
                entity_id,
                const.MAX_STOP_ATTEMPTS,
            )
        finally:
            if self._tasks.get(entity_id) is asyncio.current_task():
                self._tasks.pop(entity_id, None)

    async def _async_stop(self, state: State) -> None:
        """Stop the player; fall back to pause, then to turning it off."""
        features = int(state.attributes.get(ATTR_SUPPORTED_FEATURES) or 0)
        service = SERVICE_MEDIA_STOP
        if not features & MediaPlayerEntityFeature.STOP:
            if features & MediaPlayerEntityFeature.PAUSE:
                service = SERVICE_MEDIA_PAUSE
            elif features & MediaPlayerEntityFeature.TURN_OFF:
                service = SERVICE_TURN_OFF
        try:
            async with asyncio.timeout(const.STOP_CALL_TIMEOUT):
                await self.hass.services.async_call(
                    MEDIA_PLAYER_DOMAIN,
                    service,
                    {ATTR_ENTITY_ID: state.entity_id},
                    blocking=True,
                )
        except (HomeAssistantError, TimeoutError) as err:
            _LOGGER.warning(
                "%s: could not %s %s: %s",
                self.name,
                service.removeprefix("media_"),
                state.entity_id,
                err or type(err).__name__,
            )

    @callback
    def _async_record_block(self, state: State, match: Match) -> None:
        """Remember the block, fire the event and update the entities."""
        now = dt_util.utcnow()
        self.block_count += 1
        self.last_block = {
            ATTR_BLOCKED_AT: now.isoformat(),
            ATTR_PLAYER: state.entity_id,
            ATTR_MATCHED_KEYWORD: match.keyword,
            ATTR_MATCHED_FIELD: match.field,
            ATTR_MEDIA_TITLE: state.attributes.get(ATTR_MEDIA_TITLE),
            ATTR_MEDIA_ARTIST: state.attributes.get(ATTR_MEDIA_ARTIST),
            ATTR_MEDIA_ALBUM: state.attributes.get(ATTR_MEDIA_ALBUM),
        }
        _LOGGER.info(
            "%s: stopping %s - keyword %r found in %s",
            self.name,
            state.entity_id,
            match.keyword,
            match.field,
        )
        self.hass.bus.async_fire(
            EVENT_BLOCKED,
            {
                ATTR_ENTRY_ID: self.entry.entry_id,
                ATTR_RULE_NAME: self.name,
                **{
                    k: v
                    for k, v in self.last_block.items()
                    if k not in (ATTR_BLOCKED_AT, ATTR_PLAYER)
                },
                ATTR_ENTITY_ID: state.entity_id,
            },
        )
        self._store.async_delay_save(self._data_to_save, SAVE_DELAY)
        self._async_notify()

    @callback
    def _data_to_save(self) -> dict[str, Any]:
        return {
            "enabled": self.enabled,
            "off_since": self.off_since.isoformat() if self.off_since else None,
            "block_count": self.block_count,
            "last_block": self.last_block,
        }
