# NHCogs

The combined extension provides the cogs in this repository and one shared technical
error configuration.

`[p]` means your bot prefix.

## Upgrading to single-server GitHubTickets

Restart Red once after installing this update if your previous version did not
have `[p]nhcogs githubtickets`. This clears any ticket interactions still running
under the previous version. The restart also replaces the incompatible Discord
scheduler from versions before #282.

After the restart, select the [GitHubTickets server](#choosing-the-githubtickets-server)
and reload NHCogs. Later selection changes only require `[p]reload NHCogs`.

## Approved servers

NHCogs works only in the servers listed in `APPROVED_GUILD_IDS` in
[approved_guilds.py](approved_guilds.py). In any other server it ignores commands, slash
commands, context menus, buttons on restored messages and events. Scheduled server work,
GitHub writes, technical error reports and new direct-message reports skip other servers
too. This also applies to the bot owner.

Direct messages stay available. Server cleanup runs when the bot leaves, even if the
server is no longer on the approved list.

To approve another server, add its ID to the list and reload NHCogs. Before removing a
server from the list, make the bot leave it while NHCogs is loaded. Removing the ID
alone does not trigger cleanup. Commands from Red and other cogs are not affected.
Use Red's `[p]serverlock` to stop the bot from joining new servers.

Each loaded cog handles its own data. Shared reporting deletes the server's open and
recovered technical failures. Leaving the server that hosts the global error channel
clears that destination. The global maintainer remains configured. NHModeration
deletes local cases and reports, and GitHubTickets deletes local ticket records.
Other data can remain, including NHMisc log settings and custom commands. Leaving
the server does not delete issues on GitHub.

## Discord REST diagnostics

For new Discord requests, see [Discord request scheduling](discord-scheduling.md) for priorities, code examples and offline tests.

Use `[p]traffic` for traffic history and CSV export commands. Collection starts when the optional [DiscordTraffic subcog](traffic/README.md) loads. ConsoleDump starts earlier and can collect logs even if the traffic monitor fails.

## Editing Discord messages

The [English language files](locales/en-US/) contain the messages, command help,
and interface labels displayed by the cogs. Search this directory for the wording
you want to change. Each JSON entry has a lookup key on the left and the text to
edit on the right. Shared messages such as command errors are in `shared.json`.

Keep the key and any named placeholders such as `{user_id}` when editing the
text. You can move placeholders within a sentence. Preserve Discord Markdown
and mention syntax as needed, and use `\n` for line breaks inside a JSON string.
Install the updated extension and reload NHCogs to use the new text.

GitHubTickets recognizes previously sent reviewer pings by their exact text when
recovering an interrupted delivery. Edit those two templates after pending
deliveries finish. NHModeration also recognizes its own filter configuration
embeds by their title. After a title change, older embeds keep their previous
title and can be filtered if edited.

Red reads the installation notice, cog descriptions, and end-user data statements
directly from the corresponding `info.json` files.

## Privacy policy

Anyone can use `[p]privacy` in an approved server or a direct message to get a link
to [NHBot's privacy policy](../PRIVACY.md). You can also send NHBot a direct
message and select **Privacy Policy** in the [DM Menu](nhmisc/README.md#direct-messages).

## Shared commands

Only a Red bot owner can use the commands below. Run them in a private channel.
Public overviews show syntax without current values. The error destination,
maintainer and GitHubTickets server start unset, including after an upgrade.

| Command | Description |
|---|---|
| `[p]nhcogs` | Show the shared command overview |
| `[p]nhcogs errors` | Show the shared error configuration |
| `[p]nhcogs errors channel [channel\|clear]` | Show, set, or clear the private error channel |
| `[p]nhcogs errors maintainer [member\|clear]` | Show, set, or clear the error maintainer |
| `[p]nhcogs githubtickets [here\|clear]` | Show, select or clear the one server for GitHubTickets |
| `[p]nhcogs lag [on\|off]` | Measure event-loop lag for up to 48 hours |

Run a setting command without an argument in a private channel to see its current
value and the syntax for changing it. Changes also require a private channel.
The configured error channel must be hidden
from `@everyone`, and the bot needs View Channel, Send Messages, and Attach Files there. The
maintainer setting controls the only mention target for new technical failures.

Technical failures are stored with their retry and recovery state. Expected command,
permission, validation, and normal operational outcomes are not reported as errors.

Set the error channel and maintainer again after upgrading. Previous per-server
settings are ignored. Everyone who can read the chosen channel can see technical
reports from all approved servers. Restrict its membership accordingly.
Server-specific notices show the source server's name and ID. Bot-wide failures
do not list a server.

Only a bot owner can run [ConsoleDump](consoledump/README.md). The attachment is
visible to readers of the private text channel where the command was invoked.

## Choosing the GitHubTickets server

Run `[p]nhcogs githubtickets here` on the intended approved server, then
`[p]reload NHCogs`. Until reload, the previous selection remains active.
Use `[p]nhcogs githubtickets clear` and reload to disable GitHubTickets.
Switching or clearing the selection preserves tickets, profiles, settings and pending
work. The usual moderator and participant permissions apply on the selected server.
This selection does not change the NHCogs approved server list.

## Loop lag

`[p]nhcogs lag` is a temporary check for event-loop blocking. It stays off until a
bot owner runs it in a private channel. `on` measures for 48 hours and then stops.
`off` stops it sooner. A restart during that window keeps measuring.

The check times each event-loop callback and task step. It does not enable asyncio
debug mode, which would capture a stack on every scheduled call. A callback longer
than 100 ms is written to the process log under `red.NHCogs.loop_lag`. Joinwatch
sizes are logged once from SQLite when the window starts. Nothing is posted to the
error channel.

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
