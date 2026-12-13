# NHModeration

NHModeration stores ban-related moderation evidence in SQLite, renders BanChart from local history, enforces message rules, and adds automatic reactions in chosen channels. Chart rendering and message filtering do not fetch messages from Discord.

Version 1 does not replace ban, unban, mute, warn, or softban commands.

## Audit logs

All audit events are disabled by default. Configure a text channel for each event you enable. Message edits require a private destination.
For other events, selecting a destination visible to `@everyone` saves it and returns a warning. Changing which events an active public log records also gives a warning. Configuration commands require Manage Messages. Run the overview,
destination commands and ignore list changes in a private channel.

The private overview shows the server and its Red ModLog channel, then each event's status and configured destination on a separate line.
By default, events use embeds with no custom color or emoji. Member updates include bots,
while edits, deletions and voice events exclude them. Overrides appear beside the affected
event. Ignored channels appear at the bottom of the overview.

The bot needs View Channel and Send Messages in the destination. Without Embed Links it
sends plain text. Enable Message Content intent and leave the message cache enabled to
capture previous text. Member, invite and voice events also require their respective
gateway intents. View Audit Log allows moderator attribution. Manage Guild allows invite
usage tracking for join records. The emoji command requires Add Reactions and Read Message History
in the command channel.

The edit log shows the text before and after each cached edit. Click the channel name to jump to the edited message. An empty version is labeled `No text`. Long versions are shortened to fit in one entry. The deletion log
records cached text and attachment names. Both logs show the author mention, user ID and source channel together.
An uncached deletion shows the message ID when cache-only logging is disabled. Neither log sends attachment files. Public destinations receive deletions only from sources visible to everyone. Private threads are excluded.
If the private edit channel is missing, public or unwritable, the bot skips the edit and writes a console diagnostic without message content.
For other events, the bot reports a missing destination through the configured error channel. When the destination exists but the bot temporarily lacks permission to send, it queues the event and retries until delivery or expiry.

The first audit entry opens a ten-second window. Later activity does not extend it. A post can group different events for one subject or the same event type for up to three subjects. Each post holds up to five records. A full post, a change of source, destination, audience or display settings, or Discord's message length limit starts a new group. Some events, including invite and image entries, stay separate.

For example, a member who joins and receives three roles can appear in one post when those events share a destination. Consecutive updates to the same member share one heading and time range. Role additions and removals appear in order. `Changed by` appears only when Discord identifies someone else as the person who made the change. Private logs include the reason when available.

Consecutive flag updates such as onboarding steps show the first and last states. Separate steps stay visible when a flag changes twice, the states do not line up, or the moderator or displayed reason changes.

The publisher checks the configured destination, audience, ignore settings and permissions again before sending. Accepted entries survive a reload. If Discord may have accepted a post, the bot can retry with the same send identifier within 30 seconds of its first attempt. Once the post is held, retries stop and later posts continue automatically. If Discord later shows the bot its own message with the matching identifier in the expected server and channel, the bot removes the saved copy. Otherwise the record expires 24 hours after intake. This process requires no moderator action. `[p]nhmod audit queue` optionally shows counts in a private channel. See the [upgrade and rollback instructions](../../tools/discord-delivery-replay/README.md#upgrade-and-rollback) when switching versions.

Ignoring a category also ignores its channels and threads. Ignoring a moderator suppresses events
attributed to that moderator. If Discord cannot identify who deleted a message or changed a role, the audit entry shows the change without naming a moderator. Grouped command entries identify each caller. Public command logs show the command name and omit arguments.
Private destinations can also receive full command text, audit reasons and invite codes.

Event identifiers are case-insensitive:

- Messages: `message_edit`, `message_delete`, `commands_used`
- Members: `user_change`, `user_join`, `user_left`, `voice_change`
- Channels: `channel_create`, `channel_change`, `channel_delete`
- Roles: `role_create`, `role_change`, `role_delete`
- Threads: `thread_create`, `thread_change`, `thread_delete`
- Invites: `invite_created`, `invite_deleted`
- Server and expressions: `guild_change`, `emoji_change`, `stickers_change`

Use only one event logger per guild during cutover.


## Installation

```ini
[p]repo add NHCogs https://github.com/Pxx500/NHCogs
[p]cog install NHCogs NHModeration
[p]load NHModeration
```

The bot needs View Audit Log and Ban Members for migration and synchronization. It needs Manage Messages to delete filtered messages. Message Content intent must be enabled for phrase matching. Administrative `nhmod` output must be used in a channel hidden from `@everyone`. BanChart may be posted in public channels.

## Initial migration

Run the read-only readiness check first:

```ini
[p]nhmod migrate plan
```

Then import all available Red ModLog cases, Discord ban and unban audit entries, and one active ban snapshot:

```ini
[p]nhmod migrate run
```

The import is idempotent and can be retried. Discord audit history is retained for a limited time, so old actions missing from Red ModLog may not be recoverable.
The migration report and `[p]nhmod status` record when a historical coverage gap is possible. This diagnostic is not shown on BanChart.

## Offline Red case import

Run this from the repository root in the Red Python environment. Use a frozen copy of one instance's `cogs` data directory and a separate working copy of its `NHModeration/moderation.sqlite`. Supply the original guild and bot IDs even when rehearsing on a different server.

```text
python -m tools.import_moderation --cogs <snapshot/cogs> --database <working/moderation.sqlite> --guild <guild_id> --bot-id <bot_id>
```

The importer reads the ModLog, Warnings, Mutes and Mod settings files. It stores original numbered events, candidate reversal links, publication references, active warning balances, mute and tempban records, and name history. Account names are global to the instance. Nicknames and cases belong to the selected guild. Historical publication addresses need verification before use. Permanent ban status requires a current Discord ban list.

The import runs offline. It records historical data and rebuilds BanChart without sending messages or applying sanctions. Repeating the same snapshot preserves local edits and deleted cases. For a different snapshot, start from a fresh database copy. Review unresolved reversal numbers in `moderation_case_numbers` where `match_kind = 'unresolved'`. The original events remain available in `moderation_case_events` under the same guild and number.

## Case history

The case commands use the imported SQLite ledger. They require Manage Messages in a channel hidden from `@everyone`. Run the offline case import before activation. At cutover, unload the previous owners of `[p]case`, `[p]reason` and `[p]read` (ModLog and CaseReader), then reload NHCogs. If the import is absent or a case command name is already taken, NHModeration skips all four top-level case commands so its other features can load.

| Command | Behavior |
| --- | --- |
| `[p]case <case_id>` | Show the original sanction, moderator, dates and linked events. A linked reversal number opens the original case. An unresolved reversal shows its own record |
| `[p]reason <case_id> <reason>` | Correct the original sanction by number. Use the original number even if a reversal has its own number. View previous and new reasons, editors, dates and post status with `[p]case` |
| `[p]read <user> [action]` | Accept a user mention or numeric ID. Show the newest cases first with complete reasons. Optionally filter by `warn`, `mute`, `ban` or `kick`. Long histories use consecutive text messages |
| `[p]delcase <case_id> [reason]` | Preview a completed, lifted or inactive case and its linked events. The invoking moderator has 60 seconds to confirm permanent removal from ordinary history and statistics |

Choose the original transparency channel with `[p]nhmod transparency <channel>`. The bot needs View Channel, Send Messages and Embed Links there. Publication starts paused. A correction updates SQLite immediately and queues the current reason for the original post. The public embed includes the sanction and its current reason. Correction history and linked events stay in the private case view.

Pending edits resume after a restart or when the configured channel matches the recorded channel again. Network errors, rate limits and server errors trigger retries. If the message is missing or belongs to a different bot, check the status in `[p]case`. The bot only edits the recorded message and never creates a replacement. Deleting a case supersedes pending edits.

Deletion preserves the case numbers, records the moderator, time and optional reason, and queues removal of the linked transparency posts. Active and uncertain sanctions are protected. The bot needs access to the original channels and Manage Messages to remove another author's posts. Pending removals survive restart. Inspect individual outcomes with `[p]nhmod history deleted <case_id>`. A missing address or a failed Discord removal leaves the case deleted locally. Historical evidence remains in the private export.

The ledger reflects the imported snapshot. BanChart continues to reconcile live ban observations independently. The offline import does not enable live creation of additional cases.

## BanChart

```ini
[p]banchart [days|all] [amount] [--automation]
```

Defaults are 30 days, 10 named moderators, and no pure automation. `--automation` adds the Automation category. Human-approved Honeypot actions remain credited to the approving moderator. Unknown attribution appears last. Softbans and unbans do not enter BanChart.

Names are resolved only from the Discord cache. The command does not call `fetch_user` or another Discord REST endpoint.

## Administration commands

`[p]nhmod` shows its direct command categories. Every nested group shows its registered commands with the active prefix and complete syntax.

| Command | Description |
|---|---|
| `[p]nhmod` | Show the transparency channel and the NHModeration command overview |
| `[p]nhmod transparency` | Show the channel and how to change it |
| `[p]nhmod transparency <channel\|clear>` | Set the channel or pause updates with `clear`. Moderators can still record corrections while paused |
| `[p]nhmod status` | Show private migration, historical coverage, synchronization, and schedule health |
| `[p]nhmod audit` | Show audit commands and, in private channels, one row per event with its status, destination and format overrides, followed by ignored entries |
| `[p]nhmod audit queue` | In a private channel, show this server’s waiting and held post counts, oldest age, pending data size, entries rejected since reload and the previous role queue count. If storage is unavailable, show the intake rejection count since reload |
| `[p]nhmod audit toggle <true\|false> <events...>` | Turn logging for selected events on or off |
| `[p]nhmod audit all <true\|false>` | Turn logging for all events on or off |
| `[p]nhmod audit channel <event>` | Show the destination for an event from a private channel |
| `[p]nhmod audit channel <event> <channel\|clear> [events...]` | Set or clear destinations from a private channel |
| `[p]nhmod audit embeds <true\|false> <events...>` | Use embeds or plain text for selected events |
| `[p]nhmod audit bots <event> <true\|false>` | Include or exclude bot activity for an event |
| `[p]nhmod audit colour <color\|default> <events...>` | Set or reset the embed color for selected events |
| `[p]nhmod audit emoji <emoji\|clear> <events...>` | Set or clear an emoji for selected events |
| `[p]nhmod audit commandlevel <levels...>` | Replace the command privileges to log. Values are `NONE` (public), `MOD`, `ADMIN`, `BOT_OWNER` and `GUILD_OWNER` |
| `[p]nhmod audit member` | Show the enabled member-change options in private channels |
| `[p]nhmod audit member all <true\|false>` | Turn all member-change options on or off |
| `[p]nhmod audit member nickname <true\|false>` | Log nickname changes |
| `[p]nhmod audit member flags <true\|false>` | Log member flag changes |
| `[p]nhmod audit member timeout <true\|false>` | Log timeout changes |
| `[p]nhmod audit member pending <true\|false>` | Log membership screening changes |
| `[p]nhmod audit member avatar <true\|false>` | Log server avatar changes |
| `[p]nhmod audit member boost <true\|false>` | Log boost changes |
| `[p]nhmod audit member roles <true\|false>` | Log roles added to and removed from members |
| `[p]nhmod audit delete` | Show the deletion options in private channels |
| `[p]nhmod audit delete cachedonly <true\|false>` | Require a cached message for a single deletion |
| `[p]nhmod audit delete bulk <true\|false>` | Log a summary when Discord reports a bulk deletion |
| `[p]nhmod audit delete individual <true\|false>` | Add individual cached message records after a bulk summary |
| `[p]nhmod audit delete ignorecommands <true\|false>` | Omit deleted messages recognized as commands |
| `[p]nhmod audit ignore` | Show counts and commands for ignored channels, users and moderators |
| `[p]nhmod audit ignore channels` | List ignored channels in a private channel |
| `[p]nhmod audit ignore channels add <channel>` | Ignore a source channel by mention or ID |
| `[p]nhmod audit ignore channels remove <channel>` | Stop ignoring a source channel |
| `[p]nhmod audit ignore users` | List ignored users in a private channel |
| `[p]nhmod audit ignore users add <user>` | Ignore a user by mention or ID |
| `[p]nhmod audit ignore users remove <user>` | Stop ignoring a user |
| `[p]nhmod audit ignore moderators` | List ignored moderators in a private channel |
| `[p]nhmod audit ignore moderators add <user>` | Ignore a moderator by mention or ID |
| `[p]nhmod audit ignore moderators remove <user>` | Stop ignoring a moderator |
| `[p]nhmod history` | Show private history and export commands |
| `[p]nhmod history deleted` | List deleted cases, newest deletion first, including the deleting moderator and reason |
| `[p]nhmod history deleted <case_id>` | Review a deleted case by its original or linked number, including removal status for each post |
| `[p]nhmod history export` | Export stored ban, detection, JoinWatch and retained join records as a private ZIP |
| `[p]nhmod filter` | Show all filter commands and configured groups |
| `[p]nhmod filter create <group>` | Create an empty group in all-channel mode |
| `[p]nhmod filter add <group> <phrase>` | Add a phrase to the group |
| `[p]nhmod filter remove <group> <phrase>` | Remove a phrase from the group |
| `[p]nhmod filter list` | List groups, modes, and phrase counts |
| `[p]nhmod filter show <group>` | Show the group's phrases, mode, and channels |
| `[p]nhmod filter delete <group>` | Delete the group and its phrases and channel settings |
| `[p]nhmod filter mode <group> <all\|whitelist\|blacklist>` | Choose where the group applies |
| `[p]nhmod filter channels` | Show channel commands and configured groups |
| `[p]nhmod filter channels add <group> <channels...>` | Add channel mentions or IDs to the group list |
| `[p]nhmod filter channels remove <group> <channels...>` | Remove channels from the group list |
| `[p]nhmod migrate` | Show migration commands |
| `[p]nhmod migrate plan` | Check cached permissions and local readiness without importing history |
| `[p]nhmod migrate run` | Start or resume the initial import |
| `[p]nhmod sync` | Fetch only entries after committed cursors |
| `[p]nhmod repair [confirm]` | Re-import all available sources, read the active ban list, and rebuild the projection |

The `nhmod` root, all maintenance commands, and BanChart require Manage Messages.

## Channel notices

| Command | Description |
|---|---|
| `[p]nhmod notice` | Show the notice commands |
| `[p]nhmod notice set <channel> <message>` | Preview a notice as a reply to your command |
| `[p]nhmod notice refresh <channel> [seconds messages]` | Show the channel’s limits, or set both to positive whole numbers |
| `[p]nhmod notice clear <channel>` | Stop reposting and remove the current notice |

Set and clear require Manage Messages in the target channel. The bot needs View Channel, Send Messages and Read Message History there. Enter the notice after the channel, or start it on the next line. Markdown, line breaks, indentation and custom emoji are sent exactly as entered. Mentions in the preview and notice do not ping anyone.

Only the moderator who opened the preview can use its buttons. **Approve** publishes the notice. **Reject** discards the preview. The preview expires after five minutes. Each channel keeps its own approved notice at the bottom as new messages arrive. The bot stores the approved text and its message ID until the notice is cleared, the channel is deleted or the bot leaves the server.

By default the bot refreshes 30 seconds after the first new message or on the fifth new message, whichever comes first. For example, `[p]nhmod notice refresh #memes 60 10` sets those limits to 60 seconds and 10 messages for that channel. New limits apply from the next batch. Approving a notice publishes it immediately.

## Gallery channels

| Command | Description |
|---|---|
| `[p]nhmod gallery` | Show gallery commands, configured channels, exempt role, and deletion delay |
| `[p]nhmod gallery add <channel or ID>` | Require an attachment or a single media link in a text channel |
| `[p]nhmod gallery remove <channel or ID>` | Remove a gallery, including a deleted channel whose ID is still listed |
| `[p]nhmod gallery role [role\|clear]` | Show the current exempt role, pass a role to set it, or pass `clear` to remove it |
| `[p]nhmod gallery time <seconds>` | Set the deletion delay for all galleries on this server, from 0 to 3600 seconds (default: 0, immediate) |

These commands require Manage Messages and can run in public channels. The bot needs View Channel and Manage Messages in the gallery and access to the Message Content intent.

A gallery keeps a new message if it contains any attached file, or if its text contains exactly one plain HTTP(S) URL to an image or video. Captions, URL query strings, and fragments are allowed. Post the URL outside spoilers, angle brackets, parentheses, or Markdown links, and separate it from sentence punctuation with a space. For example, `photo: https://cdn.example.org/photo.png?v=1` qualifies, but `<https://cdn.example.org/photo.png?v=1>` does not. Supported extensions are JPG, JPEG, TIFF, PNG, GIF, BMP, MP4, MOV, WEBM, AVI, MKV, and WEBP, regardless of case. An embed on its own does not count.

The gallery checks the text of the bot's own messages, including long `/cc` responses sent in a single text component. The plain attribution line counts as a caption.

Members with Manage Messages in the gallery channel or the configured exempt role can post text there. The gallery checks each message's author separately, including the bot when it replies to a command. With a deletion delay, the gallery checks the author's channel permission again before deleting. Discord system notices, messages inside threads, edits, and existing history are outside the gallery rule. The phrase filter still applies independently.

If Message Content access is lost, gallery deletions pause. When the bot sees no text, embeds, components, poll, or attachments, it leaves the message alone: a sticker-only message and an upload whose attachment Discord has hidden can both look this way.

## Automatic reactions

The bot adds the same ordered set of reactions to new posts in each text channel you choose. To set it up, run these commands with Manage Messages:

```text
[p]nhmod reactions channel add #memes
[p]nhmod reactions emoji set 👍👎🔥
[p]nhmod reactions toggle on
```

Paste up to 20 different emoji together or separated by spaces. You can mix Unicode emoji with custom emoji from this server. To move 🔥 to the front of the example above, run `[p]nhmod reactions emoji set 🔥👍👎`. Changes apply to new posts.

| Command | Description |
|---|---|
| `[p]nhmod reactions` | Show status, channel and emoji counts, and commands |
| `[p]nhmod reactions toggle [on\|off]` | Show or change whether automatic reactions are on (default off) |
| `[p]nhmod reactions channel` | List channels and channel commands |
| `[p]nhmod reactions channel add <channel or ID>` | Add a text channel |
| `[p]nhmod reactions channel remove <channel or ID>` | Remove a channel, including a deleted channel by ID |
| `[p]nhmod reactions alert` | Show the threshold and alert commands. Private channels also show the destination and flag emoji |
| `[p]nhmod reactions alert channel <channel\|clear>` | In a private channel, choose a private text channel for alerts or use `clear` to turn them off |
| `[p]nhmod reactions alert threshold [count]` | Show or set the number of people needed for an alert (minimum 1, default 10) |
| `[p]nhmod reactions alert emoji <emoji>` | Choose one Unicode or server emoji that flags a message |
| `[p]nhmod reactions emoji` | Show the current reaction order and editing commands |
| `[p]nhmod reactions emoji set <emoji...>` | Replace the list in the order entered |
| `[p]nhmod reactions emoji list` | Show the current reaction order |
| `[p]nhmod reactions emoji clear` | Clear the list |

Give the bot View Channel, Read Message History and Add Reactions. To limit members to existing reactions, deny Add Reactions for `@everyone` and grant it to the bot.

The bot reacts after phrase and gallery filtering. It skips messages from all bots, system notices and threads. Automatic reactions work without the Message Content intent.

To flag posts for review, choose an alert channel and a flag emoji. For example, run `[p]nhmod reactions alert channel #auto-mod` and `[p]nhmod reactions alert emoji 🚩`. When automatic reactions are on, the bot watches only the configured reaction channels. By default, 10 distinct people flagging the same message trigger one alert with its link. For example, `[p]nhmod reactions alert threshold 5` sends the alert on the fifth flag. Normal and super reactions from the same person count once. The bot needs the server reaction events intent and permission to send messages in the alert channel. Alerts mention no one.

## Message phrase filter

The filter checks guild message content, text displays (including those nested in sections and containers), and text inside embeds. It checks embed titles, descriptions, field names, field values, author names, and footer text. Matching is a case-insensitive plain substring check. It also matches a phrase inside a larger word. The first match deletes the whole message without posting a public response. Messages from moderators, bots, and webhooks use the same rules.

New messages and cached message edits are checked. This covers embeds that Discord adds or updates after the original message without fetching the message from the Discord API.

Phrases belong to named groups configured per guild. Create a group before adding phrases. Group names ignore case and contain 1-64 letters, numbers, underscores, or hyphens. Duplicate phrases are rejected within a group but can appear in different groups.

Each group has one mode: `all` applies everywhere, `whitelist` applies only to listed channels, and `blacklist` applies everywhere except listed channels. A new group starts empty in `all` mode. An empty whitelist applies nowhere. An empty blacklist applies everywhere. Switching modes preserves the channel list, which `all` ignores. Adding or removing channels does not change the mode.

A listed parent channel includes its threads. A listed forum includes all its posts. Individual threads can also be listed. Categories are not supported. A message is deleted once if any applicable group matches. Channel checks use cached IDs without Discord API requests.

For example, create `ads`, add its phrases, set its mode to `blacklist`, and add `#advertising` to allow those phrases there and in its threads. Use `show ads` to inspect the complete configuration. Bare `filter` and `filter channels` show runtime command overviews and group summaries. All configuration commands require Manage Messages and a channel hidden from `@everyone`.

Existing phrases are automatically migrated on load to `default` in `all` mode. The new command syntax requires the group name, including when editing those migrated phrases. The migration is recorded so deleting `default` does not restore old phrases on reload.

The listener reads a memory cache restored when the cog loads and updated after successful configuration writes. Deletion is not recorded as a moderation action and does not affect BanChart.

## Private history export

`[p]nhmod history` shows the history command overview. `[p]nhmod history export` sends a ZIP of stored moderation observations/actions, detection-case context, JoinWatch incidents/events and retained first-join observations. It requires Manage Messages, a channel hidden from `@everyone`, bot Attach Files permission and a loaded Honeypot cog. It doesn't scrape channels or fetch member profiles.

The ZIP contains UTF-8 JSONL datasets and a versioned manifest with record counts, source coverage and capture times. Discord IDs are strings. Each owner is read independently, not as one atomic cross-database snapshot. Exports above the server upload limit are rejected without truncation. Only one history export runs at a time.

Counts must distinguish active checks, tests, rollback and completed incidents. CAPTCHA success doesn't prove that an account is human, and a ban doesn't prove that it is a scam account. Keep exported files private. Later user-data deletion cannot erase copies already downloaded or sent to Discord.

## Synchronization

Gateway and Red ModLog events are stored immediately. A low-cost catch-up runs after startup when migration is complete.

Weekly reconciliation runs every Sunday at `04:20 UTC`. It re-reads a 14-day audit overlap and does not read the full active ban list.

`sync` reads only new Red ModLog and audit entries. `repair` reads all Red ModLog and available audit entries, reads the full active ban list, and rebuilds the projection. Repair requires the literal `confirm` argument.

## Operational errors

Unexpected command, event, migration, synchronization, repair, scheduler, database, and
rendering failures use the shared `[p]nhcogs errors` configuration. See the [shared
command catalog](../README.md) for setup and privacy rules.

Expected input and permission errors return a short useful response and aren't reported as
operational errors. Public output never includes raw exceptions, audit IDs, case numbers,
source keys, reasons, or database identifiers.

## Stored data and deletion

Pending audit posts in `audit-delivery.sqlite` can contain message text before and after edits, deleted text and attachment names, command text, reasons and user, moderator, source and destination IDs. The bot stores the event time, target audience, send identifier and retry state with each pending post. Delivery confirmation removes the local copy. Undelivered records expire 24 hours after collection, including records awaiting confirmation. The publisher prunes overdue content on startup and during operation. Guild removal clears that server’s pending posts. Red user-data deletion removes pending records identified with the user as the subject or actor. Discord controls retention of messages already sent.

Gallery channel IDs, the exempt role ID, and the deletion delay are stored per server in the `gallery` table of the shared `NHCogs/settings.sqlite` database. The gallery does not store messages or attachments.

Automatic reactions store channel and emoji settings per server. Alerts store the source message ID to prevent repeat notifications. The bot deletes both when it leaves the server.

NHModeration stores immutable source observations and rebuildable canonical actions. Stored fields may include guild, target, technical executor, credited moderator, and channel IDs, action type, timestamps, reasons, expiry, source identity, migration identity, attribution, and synchronization cursors. Operational failure records are stored in the shared operational error database. Message filter groups, phrases, modes, and channel IDs are stored per guild in the shared `NHCogs/settings.sqlite` database.

Observations retain available usernames, global names, server nicknames, account creation and current membership join dates, bot/system flags, and public account flags. Account creation can be derived from a Discord snowflake when the profile is sparse. Its provenance distinguishes profile metadata from snowflake derivation. Missing fields remain unknown. No avatar data or message content is added.

The snapshot belongs to the observation time, not the date of an older imported action. Gateway events, audit entries, Red ModLog cases, initial ban snapshots, and repair snapshots preserve the metadata available when observed. Later snapshots do not overwrite earlier evidence. Live ban observations may also retain NHMisc's bounded message, active-day, and distinct-channel counts with their window and coverage. An unavailable source is not zero activity. Historical imports do not query current activity.

Existing SQLite databases upgrade transactionally. Old observations remain valid with null snapshots. This does not add new ban sources or change action matching and BanChart counting.

`NHModerationHistory.export_history(guild_id)` reads observations, canonical actions and synchronization coverage in one local read transaction. Discord IDs are decimal strings and times are UTC ISO 8601. Canonical action IDs are export-local because rebuilding can replace database IDs. Supporting observation IDs preserve the evidence links. The read does not query Discord or claim complete lifetime coverage.

Red user-data deletion anonymizes matching identities and reasons, removes the subject's account and activity snapshots, then rebuilds affected actions. Guild removal deletes the guild's history, synchronization state, migration state, failures, and configuration. Retained history otherwise survives unbans and member departure. Exported copies cannot be retroactively scrubbed after download or publication.
