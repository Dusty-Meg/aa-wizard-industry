# Change Log

All notable changes to this project will be documented in this file.

The format is based on [Keep a Changelog](http://keepachangelog.com/)
and this project adheres to [Semantic Versioning](http://semver.org/).

## \[In Development\] - Unreleased

### Fixed

- Blueprint syncs no longer refresh every ESI token in Alliance Auth each run (`require_valid()` ran before the scope filter). Tokens are refreshed when used, and AA's token cleanup removes dead ones.
- ESI `304 Not Modified` (blueprints unchanged since the last fetch) is treated as a successful sync instead of an error. With django-esi's ETag handling, every unchanged character was being recorded as failed.
- Characters and corporations whose sync keeps failing no longer take a slot at the front of every run; they are retried once per sync cycle, so working ones are not starved.

### Changed

- Corporation blueprint syncs take each character's corporation from AA's `EveCharacter` instead of calling ESI for every token on every run.
- Blueprints are saved in bulk: one item type lookup per sync, bulk create/update of changed rows only, and one update for `last_synced_at`.

## \[0.0.1\] - 2024-09-10

### Added

- Initial version
