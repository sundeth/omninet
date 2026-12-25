# Changelog

## 1.1.0 (2026-12-25)

The server for Omnipet 1.1. Omnipet 1.0 and 1.0.1 keep working with it.

**Deploying:** the migration `20261222modver` adds the `module_versions` table and fills it from the published modules. It only adds, so the 1.0 server also runs on the migrated database.

### Added

- Module versions: every uploaded version is kept with the lowest game version it needs. A game is listed and served the newest version it can run, and a game that sends no version gets the 1.0 view.
- An admin can withdraw a module version; games then get the one before it.
- Game updates: `/api/v1/updates` serves the published builds and their files.
- Arena: the queue and the replays go by the runtime's game version.

### Changed

- The code e-mails are sent in the background, so register, login and resend answer without waiting for them.
- The module DMRV is now DMVR.
- The arena places tied teams in a fixed order.

### Fixed

- A wrong, expired or replaced code answers 400 with the reason; it answered 500.
- Module downloads are sent from the disk in blocks. They went out line by line, about a minute of CPU for a 95 MB module, and held a database connection until the player had the whole file.

## 1.0.0 (2026-10-24)

First release, with Omnipet 1.0.
