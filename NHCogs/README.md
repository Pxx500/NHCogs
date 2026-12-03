# NHCogs

The combined extension provides the cogs in this repository and one shared technical
error configuration.

`[p]` means your bot prefix.

## Shared commands

All commands below are moderator-only and require Manage Messages. Overview commands can
show safe syntax in a public channel, but current values are shown only in a private
moderator channel. The shared error configuration starts unset. Shared prefix-group
rules are in [Command trees](../docs/command-trees.md).

| Command | Description |
|---|---|
| `[p]nhcogs` | Show the shared command overview |
| `[p]nhcogs errors` | Show the shared error configuration |
| `[p]nhcogs errors channel [channel|clear]` | Show, set, or clear the private error channel |
| `[p]nhcogs errors maintainer [member|clear]` | Show, set, or clear the error maintainer |
| `[p]nhcogs lag [on|off]` | Measure event-loop lag for up to 48 hours |
| `[p]nhcogs backup` | Show saved backup summary and backup commands |
| `[p]nhcogs backup create` | Create a consistent SQLite and Config backup archive |
| `[p]nhcogs backup list` | List saved NHCogs backups on disk |
| `[p]nhcogs backup download <backup_id>` | Upload a saved backup archive to this private channel |
| `[p]nhcogs backup restore <backup_id> [confirm]` | Validate and restore SQLite databases and Config from a saved backup |

Showing or changing either value requires a private invocation. A public channel does not
reveal the current value. The configured error channel must be hidden
from `@everyone`, and the bot needs View Channel, Send Messages, and Attach Files there. The
maintainer setting controls the only mention target for new technical failures.

Technical failures are stored with their retry and recovery state. Expected command,
permission, validation, and normal operational outcomes are not reported as errors.

The shared commands replace the former per-cog error commands. Old error-channel and
maintainer settings are not used as a fallback. Configure the shared destination and
maintainer with the commands above.

## Loop lag

`[p]nhcogs lag` is a temporary check for event-loop blocking. It stays off until a
moderator runs it in a private channel. `on` measures for 48 hours and then stops.
`off` stops it sooner. A restart during that window keeps measuring.

The check times each event-loop callback and task step. It does not enable asyncio
debug mode, which would capture a stack on every scheduled call. A callback longer
than 100 ms is written to the process log under `red.NHCogs.loop_lag`. Joinwatch
sizes are logged once when the window starts. After cutover those counts are the
SQLite rows. Nothing is posted to the error channel.

`[p]nhcogs lag` with no argument replies with the slowest callbacks seen in this
process. Turning the measurement off also returns its summary.

A one-second timer measures scheduling delay across the bot's event loop. The
summary shows the worst delay and the five callback labels with the most total
execution time between that timer firing and its previous sample. Counts help
identify bursts of short steps. Steps below 1 ms share a bucket. Additional labels
beyond the per-sample limit share an overflow bucket. Each delay above 100 ms is
also written to the process log with that sample's callback totals.

The totals measure elapsed time during callback execution. They exclude time spent
suspended on an await. A late timer with little recorded callback time can also
reflect a process that was descheduled. Use the measurement on the bot that
experienced the slowdown.

A size line looks like:

`Loop lag sizes: guild 123 verified_members=10 pending_roles=2 pending_role_assignments=1 join_history_observations=30`

A slow callback looks like:

`Loop lag: Detection.on_message cog=Honeypot task=discord.py: on_message took 184 ms`

## Backups

`[p]nhcogs backup` is restricted to the bot owner or the guild's configured error
maintainer and requires a private channel hidden from `@everyone`.

`[p]nhcogs backup create` snapshots all existing `NHCogs` SQLite databases using
`sqlite3.Connection.backup()` and exports all `NHCogs` Red Config namespaces into a
manifest-verified ZIP archive under `NHCogs/backups`. Binary image and attachment folders
(`imagescan_files`, `detection_case_files`) are excluded. When the archive fits inside the
server's upload limit and the bot has Attach Files permission, it is also uploaded to the
private channel. Up to 10 manual backups and 5 pre-restore safety snapshots are retained
locally.

`[p]nhcogs backup restore <backup_id> confirm` validates the archive manifest, SHA-256
checksums, and SQLite integrity before making changes, takes an automatic
`pre-restore-...` safety snapshot, unloads sibling `NHCogs` subcogs to close database
connections cleanly, restores the databases and Config namespaces, and reloads the suite.
