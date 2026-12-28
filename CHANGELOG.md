# Changelog

All notable changes to **Media Content Guard** will be documented in this file.

The format is based on [Keep a Changelog](https://keepachangelog.com/en/1.1.0/),
and this project adheres to [Semantic Versioning](https://semver.org/spec/v2.0.0.html).

## [Unreleased]

### Changed

- The integration manifest now names its Home Assistant category, as HACS expects.

## [1.2.0] - 2026-12-25

### Added

- Option **Switch on again automatically after (hours)** per rule. Default `0` keeps the previous
  behaviour. The deadline survives restarts; the switch shows it as `turns_on_at` and `off_since`.
- Repair issue when a rule without that option has been switched off for 7 days – a forgotten
  switch looked like a broken blocklist.
- Action `media_content_guard.check`: returns for every player of a rule what is playing and why
  it is stopped or not.

### Changed

- Players that support neither stop nor pause are turned off.

### Fixed

- The repair issue about missing players was only evaluated once after the start: a player that
  loaded late stayed reported, one removed later was never reported. It is now kept up to date.

## [1.1.0] - 2026-12-16

### Added

- Access control per rule: *Only admins and selected users may change* (`restrict_changes`, default
  off) and *Additionally allowed users* (`allowed_users`) in the rule's form. When on, the switch and
  the actions `add_keyword` / `remove_keyword` refuse all other users with `Unauthorized`; nothing
  changes and a warning is logged. Unknown or deactivated users are refused. Automations and other
  calls without a user keep working. Existing rules behave as before until the option is turned on.

## [1.0.0] - 2026-10-25

First release. Replaces a hand-written YAML package (keyword list + `input_boolean` +
stop-loop automation for one Sonos speaker) and keeps its behaviour.

### Added

- Rules configured in the UI: name, any number of media players, blocklist (one keyword per
  line) and the media attributes to search (title, album, artist, content ID by default;
  playlist, series, channel, app and source optional). Everything editable via **Configure**.
- Case-insensitive substring matching (Unicode-normalised, trimmed).
- Enforcement: checked on start of playback and on every change of a searched attribute;
  blocked content is stopped every 2 s (re-checked each round) until something harmless plays,
  at most 15 times per run; `media_pause` fallback for players that cannot stop.
- Safety net: check after Home Assistant has started, after editing the rule, when the rule is
  switched on and every 30 s.
- Entities per rule: switch *Blocklist active*, sensor *Last blocked* (timestamp + details),
  sensor *Blocked plays* (total increasing). State survives restarts.
- Event `media_content_guard_blocked` and a logbook entry for every stop.
- Actions `add_keyword` and `remove_keyword`.
- Repair issue for watched players that no longer exist; diagnostics without personal data.
- Translations: English, German, Spanish, French.

[Unreleased]: https://github.com/Jo-Highness/media_content_guard/compare/v1.2.0...HEAD
[1.2.0]: https://github.com/Jo-Highness/media_content_guard/compare/v1.1.0...v1.2.0
[1.1.0]: https://github.com/Jo-Highness/media_content_guard/compare/v1.0.0...v1.1.0
[1.0.0]: https://github.com/Jo-Highness/media_content_guard/releases/tag/v1.0.0
