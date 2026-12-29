# NHModeration

NHModeration manages sanctions, case history, reports, member profiles, cleanup, audit logs, message rules and reactions. Its SQLite ledger stores case history independently of Discord posts. BanChart uses local evidence from the ledger, gateway and audit log.

Activate each server before enabling enforcement. The test server can start with an empty ledger. For an existing server, first let pending Honeypot enforcement finish and resolve any uncertain actions. The new ledger can only reconcile requests recorded after activation. Freeze writes and import a fresh copy of Red data during the cutover. Honeypot uses this same service for enforcement and requires an active ledger. Configure the moderation roles and check the bot's permissions before switching over.

## Audit logs

All audit events are disabled by default. Configure a text channel for each event you enable. Message edits require a private destination.
For other events, selecting a destination visible to `@everyone` saves it and returns a warning. Changing which events an active public log records also gives a warning. Configuration commands require Manage Messages. Run the overview,
destination commands and ignore list changes in a private channel.

The private overview shows the server and its transparency channel (Red ModLog before activation), then each event's status and configured destination on a separate line.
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
When the bot deletes a message, the log matches the message ID to a confirmed deletion. Bulk deletions require the same set of message IDs. Everyone who can read the log sees a short reason next to the bot, such as `Media required in this channel`, `Blocked by the message filter` or `Channel cleanup`. These labels contain no matched phrases, detection rules or moderator notes.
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

## Initial BanChart migration

Run the read-only readiness check first:

```ini
[p]nhmod migrate plan
```

Then reconcile the stored case evidence, Discord ban and unban audit entries, and one active ban snapshot. Before ledger activation, this step also reads Red ModLog cases.

```ini
[p]nhmod migrate run
```

The import is idempotent and can be retried. Discord audit history is retained for a limited time, so old actions missing from Red ModLog may not be recoverable.
The migration report records whether historical coverage may be incomplete.

## Offline Red case import

Run this from the repository root in the Red Python environment. Use a frozen copy of one instance's `cogs` data directory and a separate working copy of its `NHModeration/moderation.sqlite`. Supply the original guild and bot IDs even when rehearsing on a different server.

```text
python -m tools.import_moderation --cogs <snapshot/cogs> --database <working/moderation.sqlite> --guild <guild_id> --bot-id <bot_id>
```

The importer reads the ModLog, Warnings, Mutes and Mod settings files. It stores original numbered events, candidate reversal links, publication references, active warning balances, mute and tempban records, and name history. Account names are global to the instance. Nicknames and cases belong to the selected guild. Historical publication addresses need verification before use. Permanent ban status requires a current Discord ban list.

The import runs offline. It records historical data and rebuilds BanChart without sending messages or applying sanctions. Repeating the same snapshot preserves local edits and deleted cases. For a different snapshot, start from a fresh database copy. Review unresolved reversal numbers in `moderation_case_numbers` where `match_kind = 'unresolved'`. The original events remain available in `moderation_case_events` under the same guild and number.

### Activate a fresh test guild

Use a separate test instance and choose a guild with no moderation history or case operations. From the repository root in Red's Python environment, activate the guild on an offline copy of that instance's ledger.

```text
python -m tools.import_moderation --activate-fresh-guild --database <working/moderation.sqlite> --guild <test_guild_id>
```

This enables NHModeration's ledger for the selected guild. Its first case is number 1. The guild uses current NHModeration settings and defaults. An identical replay leaves existing cases intact. To register the commands, unload the cogs that own the conflicting command names and reload NHCogs on the test instance.

### Import Red records and settings

Start from an offline backup of the bot's data and frozen Red settings from the same instant. Run the existing Red import to copy the case ledger. To copy the approved settings too, add `--settings-dir` pointing to the working copy of the NHCogs data directory containing `settings.sqlite`.

```text
python -m tools.import_moderation --cogs <snapshot/cogs> --database <working/moderation.sqlite> --guild <original_guild_id> --bot-id <original_bot_id> --settings-dir <working/NHCogs>
```

The settings import copies Red's mute role, positive default mute duration, and message cleanup days. A missing or zero Red mute duration leaves the current NHModeration default in place. Both sanction DM flags default to true. Explicit NHModeration settings already saved for the guild take precedence. Imported active mutes record the original role ID for later unmute and expiry.

To import the Red ModLog destination, verify the channel ID, server, audience and the bot's View Channel, Read Message History, Send Messages and Embed Links permissions. Append `--verified-transparency-channel <channel_id>` only when that ID matches the frozen Red ModLog destination and publication is approved there. Without this option, existing NHModeration transparency settings still apply. When there is no existing destination, publication stays paused. The command performs no Discord permission checks. Each original message reference remains subject to NHModeration's verification.

Repeat an interrupted import with the same frozen files, settings directory and options. The ledger and settings are independently replayable. Later moderator edits and cleared settings survive replay. Case counts in the import report cover the imported number range. A different Red snapshot requires a working copy from before that guild's activation. Configure a newly verified destination after cutover through `[p]nhmod transparency`.

### Roll back a cutover

Keep the original databases and bot package lists together before the switch. With the bot stopped, restore them together if verification fails before the bot takes live actions. Reload the previous command owners and verify there is only one enforcement owner. If live actions ran, preserve the current ledger and settings and reconcile the Discord sanctions, publication state and scheduled expiries before restoring the old bot data.

## Case history

The commands below require Manage Messages in a channel hidden from `@everyone`. At cutover, unload the old Mod, Mutes, ModLog, CaseReader, Warnings and Reports command owners and remove them from autoload. Verify Discord AutoMod coverage before retiring Filter. Reload NHCogs and check the command registry. A conflicting sanction, profile or history command prevents activation of the entire case command set and expiry worker. A conflicting `report` command prevents activation of report intake. Cleanup uses its own registration check.

| Command | Behavior |
| --- | --- |
| `[p]case <case_id>` | Show the original sanction, moderator, dates and linked events. A linked reversal number opens the original case. An unresolved reversal shows its own record |
| `[p]case <case_id> <user>` | Show only this member's status and events within the case. Accept a mention or user ID |
| `[p]reason <case_id> <reason>` | Correct the original sanction by number. Use the original number even if a reversal has its own number. View previous and new reasons, editors and dates with `[p]case`. The transparency status appears only while delivery is pending or needs attention |
| `[p]read <user> [action]` | Accept a user mention or numeric ID. Show the newest cases first with complete reasons. Optionally filter by `warn`, `mute`, `ban` or `kick`. Long histories use consecutive text messages |
| `[p]delcase <case_id> [reason]` | Preview a completed, lifted or inactive case and its linked events. The invoking moderator has 10 minutes to confirm permanent removal from ordinary history and statistics |

Choose the original transparency channel with `[p]nhmod transparency <channel>`. The bot needs View Channel, Send Messages and Embed Links there. Publication starts paused. A correction updates SQLite immediately. For an individual case the bot edits the original post. For a group case the bot posts the new shared reason as a linked entry. Long reasons can span multiple embeds in one message. If the full post exceeds Discord's message limits, publication fails and the full reason remains available in the private case view. An interrupted initial send waits for a matching Discord receipt to avoid posting twice. The private case view includes correction history and linked events.

Pending edits resume after a restart or when the configured channel matches the recorded channel again. Network errors, rate limits and server errors trigger retries. If the message is missing or belongs to a different bot, check the status in `[p]case`. A failed edit leaves the original message reference in place. Deleting a case supersedes pending edits.

Deletion preserves the case numbers, records the moderator, time and optional reason, and queues removal of the linked transparency posts. Active and uncertain sanctions are protected. The bot needs access to the original channels and Manage Messages to remove another author's posts. Pending removals survive restart. Inspect individual outcomes with `[p]nhmod history deleted <case_id>`. A missing address or a failed Discord removal leaves the case deleted locally. Historical evidence remains in the private export.

## Sanctions

Each new sanction gets one case number. Duration changes, restored roles, unbans, unmutes, voice unbans, warning removals and expiries each add a chronological transparency post under that number. The title links directly to the original post when available in the same channel. Each post has its own delivery confirmation. A duration change shows both deadlines. Manual actions show the moderator, time and any supplied reason.

The original post retains the terms at issuance. Late moderator attribution updates the affected post. Use `[p]read` for one row per sanction and `[p]case` for its current state and event history. Deleting a case queues all linked posts for removal.

The ledger stores execution attempts and the intended revision before an external action. A confirmed success commits the event and the publication request together. If Discord may have accepted an action before the response was lost, verify it in the server audit log before trying again. A lost post confirmation leaves delivery unconfirmed until a matching receipt arrives.

### Group cases

A confirmed reaction warning, `[p]masswarn` or `[p]massban` assigns one case number to the group. The first transparency post lists everyone included at issuance without pinging them. A large group can span several posts under the same number. Each confirmed member has an independent history entry, status and warning balance. `[p]case 9535` shows active members and reversals. `[p]case 9535 @Alice` shows Alice's history in that case.

For example, `[p]unwarn 9535 @Alice Appeal accepted` removes only Alice's warning. Her `[p]read` row shows Lifted while everyone else's remains Active. `[p]unwarn 9535 all` removes all remaining warnings in one action. Each reversal adds a new post linking to the original when available. The original list stays intact. A group can be deleted only after all sanctions have ended.

Mass bans record each successful ban as Discord confirms it. The bot publishes the group after the command finishes. Failed bans are excluded. If confirmation is lost, the bot checks audit evidence on restart. A success confirmed after publication gets a separate linked post under the same number. Each ban counts separately in BanChart. Use `[p]unban <user_id> [reason]` for an individual member.

### Warnings and deadlines

| Command | Behavior |
| --- | --- |
| `[p]warn <user> [points] [reason]` | Warn a user by ID or mention. Points default to zero. Use `0` before a reason starting with a number |
| `[p]masswarn <users...> [points] [reason]` | Warn consecutive space-separated user mentions or IDs once each. Points default to zero per member. Enter `0` before a numeric reason |
| `[p]warnflags <message_link> [reason]` | Preview zero-point warnings for members who falsely flagged a post in a configured reaction channel |
| `[p]warnflags` | Reply to the bot's reaction alert to preview warnings with the default reason `False report` |
| `[p]unwarn <case_id> [reason]` | Remove an active warning by its original case number, including when the user has left |
| `[p]unwarn <case_id> <user\|all> [reason]` | Remove a group warning for a single mention or ID, or use `all` for all active members |
| `[p]mywarnings` | Receive your active warnings and point total for this server by DM, independently of notification settings |
| `[p]duration <case_id> <duration> [reason]` | In a private channel, change the deadline of an active server mute, voice mute or ban |

Anyone can use `[p]mywarnings`. The other commands require Manage Messages. Enter `7d` for seven days from the original start, `+7d` or `-7d` to adjust the existing deadline, or `permanent` to cancel expiry. For an indefinite sanction, a positive adjustment starts from now. The command rejects deadlines in the past.

Expiry checks the current case revision. A member who leaves with a server mute keeps the case. On return the mute becomes indefinite. The original post keeps its initial deadline and duration. A confirmed restoration adds a linked post. The private `[p]case` view shows the last scheduled deadline and duration before the return, including any adjustments. Native Discord timeouts appear in case history separately. Manual actions use matching Discord audit entries for attribution. If the evidence is ambiguous, the actor stays unknown.

### Kicks and bans

These commands require Manage Messages. The bot needs Kick Members or Ban Members for the corresponding action and must outrank the target when the target is a member. Moderators must outrank the target. The server owner is exempt from the moderator role check. Nobody can target themselves, the server owner or this bot. If the moderator is the only target of a ban, kick, warning or mute (including voice restrictions), the bot replies with a random joke about that action. With multiple targets, the bot skips the moderator and reports the group result.

When a Red bot owner directly targets a member with the same highest role, the bot asks for confirmation in the command channel. This applies to bans, kicks, warnings, mutes, voice restrictions, reversals and duration changes. Reaction reviews and other workflows without this prompt skip or reject equal roles. Only the caller can choose Confirm or Cancel. Cancelling or waiting 30 seconds stops the entire command, including any other targets. Bot ownership never overrides a higher role.

If Red denies one of these commands to a member without Manage Messages, the bot uses the first ID or mention and any additional group targets to choose a reply. Targeting only yourself gets the same joke as a moderator. Targeting anyone else gets a joke about missing permissions. The bot sends at most one such denial per user every 10 seconds across these commands. It never looks up the targets or records a case for a denied command.

The bot needs both Ban Members and View Audit Log to set or change a ban deadline with `[p]tempban` or `[p]duration`. Making a ban permanent and changing a mute deadline do not require audit access. Before lifting a ban automatically, the bot checks the audit log for an intervening unban. If it finds one, it leaves the possible replacement ban in place for review. If it loses audit access, it leaves the ban in place, reports the problem through the configured private error channel and retries after five minutes.

| Command | What it does |
| --- | --- |
| `[p]kick <member> [reason]` | Kick a server member |
| `[p]ban <user> [days] [reason]` | Ban a user, including a user who is outside the server |
| `[p]massban <users...> [days] [reason]` | Ban consecutive space-separated user mentions or IDs. Process each user once. When a temporary ban becomes permanent, report new bans, conversions and failures separately. Private channels also show failed IDs and feedback |
| `[p]tempban <member> <duration> [days] [reason]` | Ban a server member for a positive duration with units, such as `7d` or `2d3h` |
| `[p]unban <user_id> [reason]` | Lift a ban by numeric Discord user ID or mention |

Use a mention or numeric Discord ID for `<member>` or `<user>`. Ban commands delete messages from the specified number of days, from 0 to 7, or use the guild default when omitted. Enter `0` to preserve messages. The first nonnumeric token after the targets and any required duration starts the reason. In `massban`, consecutive user mentions and Discord IDs are targets, so include the days before a reason that starts with an ID or mention.

`[p]ban` and `[p]massban` make an active temporary ban permanent by cancelling its deadline on the original case. This does not repeat the Discord ban or delete more messages. Only new bans belong to the massban group case. If there are no new bans, no group case is created.

The following settings require Manage Messages and a private channel.

| Command | What it does |
| --- | --- |
| `[p]nhmod ban` | Show the default message cleanup, custom reply count and available settings |
| `[p]nhmod ban days` | Show the current default (0 days on a new guild) |
| `[p]nhmod ban days <days>` | Set the default message cleanup for `ban`, `massban` and `tempban` to 0–7 days |
| `[p]nhmod ban replies` | Show the numbered replies for this server or the default `User banned` when the list is empty |
| `[p]nhmod ban replies add <text>` | Add a reply of up to 1,024 characters. Each successful `[p]ban` sends one random entry in the command channel with mentions and link previews suppressed |
| `[p]nhmod ban replies remove <number>` | Remove the entry at this position. The list renumbers and removing the last entry restores `User banned` |
| `[p]nhmod invite` | Show the configured return URL |
| `[p]nhmod invite <url>` | Save a return URL for moderation DMs |
| `[p]nhmod invite clear` | Remove the configured return URL |
| `[p]nhmod dm` | Show sanction DM settings and their available command forms |
| `[p]nhmod dm enabled` | Show whether sanction DMs are enabled (enabled by default) |
| `[p]nhmod dm enabled <true\|false>` | Set whether sanction DMs are enabled |
| `[p]nhmod dm showmoderator` | Show whether sanction DMs name the initiating moderator (enabled by default) |
| `[p]nhmod dm showmoderator <true\|false>` | Set whether sanction DMs name the initiating moderator |

These settings are stored per guild for the upcoming sanction notification feature. Members can already request their active warnings by DM with `[p]mywarnings`.

### Server mutes, voice mutes and voice bans

These commands require Manage Messages. The three sanctions use separate roles. A voice mute denies Speak and leaves Connect and chat unchanged. A voice ban denies both Connect and Speak. For `[p]mute` and `[p]unmute`, the first member can be a name, mention or ID. Use mentions or numeric IDs for additional members so words in the reason cannot select another member.

| Invocation | What it does |
| --- | --- |
| `[p]mute <users...> [time_and_reason]` | Apply the server mute role to one or more members. The default is 1 day until changed. Use a duration before or after the reason or use `time=2h` (or `t=2h`) within it. Compound durations such as `1d 2h` work. `permanent` and bare numbers are reason text |
| `[p]unmute <users...> [reason]` | Remove the server mute role from one or more members. Native Discord timeouts keep their existing deadline |
| `[p]mutes` | In a private channel, show the count, case number, expiry, member and reason for active server role mutes, including absent members. Timed mutes come first by expiry, then indefinite mutes |
| `[p]voicemute <member> <duration> [reason]` | Mute a microphone for a positive duration such as `30m`, even if the member is outside voice. A rejoin keeps the original deadline |
| `[p]voiceunmute <member> [reason]` | Lift the voice mute early and clear any server mute, including a manual one |
| `[p]voiceban <member> [reason]` | Block entry and disconnect a member currently in voice. The ban lasts until removed. Any duration in the reason is plain text |
| `[p]voiceunban <member> [reason]` | Remove the voice ban role |

For example, `[p]voicemute @Member 30m Loud music` creates a Voice Mute case. The configured transparency channel receives the duration, deadline and reason. Expiry or an early release adds a Voice Unmute post under the same case number. Use a reason suitable for that audience. NHModeration restores an active voice mute from the case on rejoin and checks overdue cases after restart. The bot needs Mute Members to silence a connected member immediately and Move Members to disconnect a voice-banned member. If Discord rejects the live action, the role stays in effect and the command reports the partial result.

When the timer expires or the mute is lifted, NHModeration removes the role and clears any Discord server mute, including a manual one. It leaves the member's own microphone setting alone. If the member is outside voice, the bot checks on their next connection. This pending release survives restarts and is cancelled by a new voice mute. Voice bans and voice mutes are independent.

NHMisc Sticky Roles automatically saves and restores the server mute and voice ban roles selected here. Keep NHMisc loaded. If either role is already on the manual sticky list, setting it moves it to NHModeration and confirms the move in the command reply. Existing member snapshots survive the move. On startup, imported settings with the same overlap trigger a quiet notice in the private operational channel and an entry in the console.

Use the mute settings in a private channel. The bot needs Manage Roles to create the role and edit channel permission overrides. Put all three roles below the bot's highest role. Select any existing roles first, then run `[p]nhmod mute setup`. It creates a role for each unset setting and keeps the selected role IDs. It never adopts a role by name. If a selected role has been deleted, select its replacement before setup.

| Invocation | What it does |
| --- | --- |
| `[p]nhmod mute` | Show all three roles, default server mute duration and settings commands |
| `[p]nhmod mute role` | Show the current server mute role |
| `[p]nhmod mute role <role>` | Select the server mute role. It must be below your highest role, unless you own the server or the bot |
| `[p]nhmod mute voicerole` | Show the current voice ban role |
| `[p]nhmod mute voicerole <role\|clear>` | Select or clear the voice ban role, with the same limit |
| `[p]nhmod mute voicemuterole` | Show the current voice mute role |
| `[p]nhmod mute voicemuterole <role\|clear>` | Select or clear the voice mute role, with the same limit |
| `[p]nhmod mute setup` | Create unconfigured roles (Muted, Voice Ban, Voice Mute) and synchronize all three |
| `[p]nhmod mute voicemutesync` | Deny Speak for the voice mute role on ordinary voice channels |
| `[p]nhmod mute voicereplies` | Show the numbered voice ban replies or the default `User banned from voice` |
| `[p]nhmod mute voicereplies add <text>` | Add a voice ban reply of up to 1,024 characters |
| `[p]nhmod mute voicereplies remove <number>` | Remove a reply by number. Removing the last reply restores the default |
| `[p]nhmod mute duration` | Show the default server mute duration |
| `[p]nhmod mute duration <duration>` | Set the default server mute duration, for example `1d 2h` |
| `[p]nhmod mute makerole <name>` | Create and select a server mute role when one has yet to be configured, then set its channel permission overrides |
| `[p]nhmod mute sync` | Apply missing overrides for the selected server mute role, including on newly created channels, and list channels the bot could not configure |
| `[p]nhmod mute voicesync` | Deny Connect and Speak for the selected voice ban role on all existing voice channels and list channels the bot could not configure |

Each successful `voiceban` sends one random voice ban reply in the command channel, which may be public. Mentions and link previews are suppressed. A successful `voiceunban` always sends `User unbanned from voice`. Case numbers stay in the transparency log.

Mute overrides deny sending messages, sending in threads, creating public and private threads, using application commands, adding new reactions, and speaking. They preserve the role's other overrides.

NHModeration applies the configured overrides when a channel is created, at startup and after reconnecting. Use the sync commands to repair changes manually. Voice role overrides apply only to ordinary voice channels. The bot also clears server mute if the member moved to a Stage channel, without changing their speaker status. Editing an individual channel can break category sync. Explicit channel allows for another role or an individual member can override a role deny.

### Shadowban isolation

NHModeration uses the JoinWatch role and CAPTCHA channel configured in Honeypot. Keep both cogs loaded and grant the bot Manage Roles in the affected channels. The bot denies View Channel for that role across the server except for CAPTCHA and individual exceptions. When a channel becomes exempt, the bot restores the role's previous explicit View Channel allow if it replaced one. Otherwise, it clears the deny and leaves access to the channel's other permissions. Make sure the role can view the CAPTCHA panel and read its history. Threads follow their parent channel.

New channels are protected immediately. Before applying isolation to existing channels, review the CAPTCHA destination and add any manual exceptions. Run `[p]nhmod shadowban sync` once for each new JoinWatch role to enable server-wide checks at startup, on reconnect and when CAPTCHA changes. These commands require Manage Messages in a private channel.

| Invocation | What it does |
| --- | --- |
| `[p]nhmod shadowban` | Show the JoinWatch role, CAPTCHA channel, exception count and available commands |
| `[p]nhmod shadowban exceptions` | List the manual channel exceptions and how to change them |
| `[p]nhmod shadowban exceptions add <channel>` | Exempt a channel and clear its Shadowban deny |
| `[p]nhmod shadowban exceptions remove <channel>` | Reinstate isolation on that channel. CAPTCHA stays exempt |
| `[p]nhmod shadowban sync` | Enable or refresh server-wide isolation and report failures and conflicting allows |

Exceptions are stored by channel ID. Clones need their own exceptions. The bot reports conflicting member or role allows for cached Shadowban holders without editing other roles. Remove conflicting allows manually. New channels can briefly be visible before Discord processes the override. Create sensitive channels under a protected category with synchronized permissions.

## Profiles

| Command | Behavior |
| --- | --- |
| `[p]userinfo [member]` | Shows the current profile, avatar, status and activities when available, Discord and server join dates, roles, visible public voice channel, join position when available, and user ID. Defaults to the caller. |
| `[p]names <member>` | Sends previous usernames, global display names and this server's nicknames to the requesting moderator in a direct message. Requires Manage Messages. |

Each history keeps up to 20 distinct previous values in recency order. Username and display-name histories apply to the Discord account. Nickname histories are per server. Name tracking follows the global and guild flags from the Red snapshot. The global flag also controls nickname tracking. Prior names do not appear in the public profile.

## Cleanup

| Command | Behavior |
| --- | --- |
| `[p]cleanup` | Shows the available cleanup commands. |
| `[p]cleanup messages <count>` | Deletes the most recent observed messages in the current channel. |
| `[p]cleanup user <user> <count>` | Deletes the most recent observed messages from one member or user ID across this server. |
| `[p]cleanup after [message_id] [delete_pinned]` | Deletes observed messages after a retained message in this channel. |
| `[p]cleanup before [message_id] <count> [delete_pinned]` | Deletes up to the requested count of observed messages before a retained message in this channel. |
| `[p]cleanup between <older_id> <newer_id> [delete_pinned]` | Deletes observed messages between two retained messages in this channel. |

All cleanup commands require Manage Messages. Counts range from 1 to 1,000 messages. Boundary IDs must be in the current channel. Reply to a retained message to omit the ID for `after` or `before`. Range cleanup skips pins unless `delete_pinned` is true. When replying with `[p]cleanup after`, spell out `true` or `false` for that option. For `[p]cleanup user`, the moderator must be able to view and manage messages in each source channel. Running the command in a public channel limits it to channels visible to `@everyone`. The bot checks access before counting messages and again before deletion. Ranges over 1,000 matching messages are rejected.

Cleanup uses Honeypot's registry of messages observed in the last 14 days while the bot was online. The bot needs View Channel and Manage Messages in affected channels. After both NHModeration and Honeypot start, NHModeration takes ownership of `[p]cleanup` and removes official Red Cleanup from autoload. If either fails to start, Red keeps its existing Cleanup configuration. When another extension owns the command, it retains ownership. Cleanup failures use the shared operational error configuration.

## Reports

In a server, `[p]report` opens a private DM prompt for that server. The bot tries to delete the invoking message if it has **Manage Messages**. Write the report in DMs. Text and attachments on the server invocation are ignored.

In a DM, choose **Report** in the DM Menu. If more than one server has reports configured, choose the server first. Select **Include message** to add the DM that opened the menu and its attachments, or **Start blank** to leave them out. Choose **Report users** to include up to 10 Discord user IDs, or **Something else** to report an issue. Add a subject, description and attachments. You can edit the form or add more messages before submitting. A draft can contain up to 20 messages, 16,000 characters, and 10 attachments totaling 10 MiB. Preview the complete draft and select **Submit** to share it with moderators. If an updated preview fails to appear, the previous Submit button still sends what you reviewed. If delivery is interrupted, the bot checks for an existing submission before allowing another attempt. The menu and drafts expire after 10 minutes of inactivity. Only one report can be open per member per server. New reports are limited to one per minute, two per hour and four per day per member per server.

The private reports channel shows the report number, status, reporter, linked accounts and moderation buttons. The bot opens a discussion thread for the subject, messages and attachments. Follow-ups appear there in order, combined into a single post per submission when they fit.

Use **Add account** to verify and link another server member by ID. **Warn** and **Ban** require moderators to select current members and confirm the action privately. The case log uses the reason entered by the moderator. Selecting multiple accounts creates a group case. The summary shows case numbers and pending actions. If any action fails or remains unconfirmed, the report stays open for review.

The bot checks for the original summary when updating it or when the reporter tries to start a new report. If the summary or its channel was deleted, the bot closes the report. The usual rate limits still apply.

Use **Reply** to send a DM as **Moderation team** or select **Sign with my name**. The first moderator to open a reply draft holds it for up to 10 minutes and keeps access during delivery. An ordinary message in the discussion thread stays internal. The thread logs delivered replies and the summary shows completed actions. Moderators receive a private notice if delivery fails, is uncertain or the log is missing.

Reporters can select **Reply** on the submission confirmation or the open report reminder, even before a moderator responds. Staff replies also have a **Reply** button. Select **Add more messages before sending** to collect several DMs in a draft. The bot updates the message and file counts as you go. Select **Preview** to check the draft, **Add message** to add text or files in a form, then **Submit** to send it.

Use **Close** to archive the discussion, or select automatic closure after all selected actions succeed. A closing message goes to the reporter, while the internal note stays with staff. Both fields are optional.

Use the settings in a private channel limited to moderators with **Manage Messages**. The destination must be a private text channel where the bot can read and post messages, embed links, upload files, and create, write to and manage threads.

| Command | Behavior |
| --- | --- |
| `[p]nhmod reports` | Shows the configured destination, blocked member count and available commands |
| `[p]nhmod reports channel` | Shows the current destination |
| `[p]nhmod reports channel <channel\|clear>` | Configures a private destination or pauses new reports while preserving existing reports |
| `[p]nhmod reports block <user> [reason]` | Blocks a mention or numeric user ID from opening new reports on this server |
| `[p]nhmod reports unblock <user>` | Removes the report block |
| `[p]nhmod reports blocked` | Lists report blocks and reasons privately |

A block allows replies to existing reports and applies only to this server's report intake. New report numbers start at 1 per server. Reports and block events are kept in private moderation storage and are absent from case history and transparency output.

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
| `[p]nhmod status` | Show migration and sync status privately, with the last sync and weekly reconciliation times in your local time zone |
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

Only the moderator who opened the preview can use its buttons. **Approve** publishes the notice. **Reject** discards the preview. The preview expires after 10 minutes. Each channel keeps its own approved notice at the bottom as new messages arrive. The bot stores the approved text and its message ID until the notice is cleared, the channel is deleted or the bot leaves the server.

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
| `[p]nhmod reactions alert` | Show alert thresholds and commands. Private channels also show both destinations, the flag emoji and the repost emoji |
| `[p]nhmod reactions alert channel <channel\|clear>` | In a private channel, choose a private text channel for alerts or use `clear` to turn them off |
| `[p]nhmod reactions alert threshold [count]` | Show or set the number of people needed for a flag alert (minimum 1, default 10) |
| `[p]nhmod reactions alert repost-channel` | Show the author notification channel and how to change it |
| `[p]nhmod reactions alert repost-channel <channel\|clear>` | Ping repost authors in a separate text channel or use `clear` for immediate moderator alerts |
| `[p]nhmod reactions alert repost-threshold [count]` | Show or set the number of people needed for a repost alert (minimum 1, default 10) |
| `[p]nhmod reactions alert emoji <emoji>` | Choose one Unicode or server emoji that flags a message |
| `[p]nhmod reactions alert repost <emoji\|clear>` | Choose a different Unicode or server emoji for reposts or use `clear` to turn off repost alerts |
| `[p]nhmod reactions emoji` | Show the current reaction order and editing commands |
| `[p]nhmod reactions emoji set <emoji...>` | Replace the list in the order entered |
| `[p]nhmod reactions emoji list` | Show the current reaction order |
| `[p]nhmod reactions emoji clear` | Clear the list |

Give the bot View Channel, Read Message History and Add Reactions. To limit members to existing reactions, deny Add Reactions for `@everyone` and grant it to the bot.

The bot reacts after phrase and gallery filtering. It skips messages from all bots, system notices and threads. Automatic reactions work without the Message Content intent.

To flag posts for review, choose an alert channel and a flag emoji. For example, run `[p]nhmod reactions alert channel #auto-mod` and `[p]nhmod reactions alert emoji 🚩`. When automatic reactions are on, the bot watches only the configured reaction channels. By default, 10 flags on the same message trigger one alert with its link. For example, `[p]nhmod reactions alert threshold 5` sends the alert on the fifth flag. The bot needs the server reaction events intent and permission to send messages in the alert channel. Alerts mention no one.

To let members report a repost, run `[p]nhmod reactions alert repost 🔁`. Repost alerts are off until you choose an emoji. By default, 10 repost reactions trigger an alert in the same private channel. Use `[p]nhmod reactions alert repost-threshold 5` to change this to five reactions. To have the bot add 🔁 to new posts, include it in the full list you pass to `[p]nhmod reactions emoji set`.

To give authors an hour to remove reposts, run `[p]nhmod reactions alert repost-channel #repost-notices`. Everyone in that channel can see the author mention and link to the original post. The bot pings only the author. If no channel is configured, the source is private, or the bot cannot notify the author, the alert goes straight to the private moderator channel.

The hour starts when the notice is sent and survives restarts. If the post still exists after an hour, the bot sends the original alert without pinging moderators, even if reactions have been removed. Deleting the post prevents the alert. The bot does not delete the post or punish the author. Flag alerts remain immediate.

Both thresholds use Discord's normal reaction count for the selected emoji. The bot excludes its own reaction when present, so a threshold of 10 requires 11 normal reactions on a post it seeded. Super reactions do not count. Normal reactions from other bots can contribute because automatic alerts skip the lookup of individual accounts.

The bot counts flags and reposts separately for 72 hours after a post is published. Each post can trigger one alert of each type, even across restarts. The bot checks the age from the message ID before fetching the post. It removes expired alert records on startup and once an hour. After cleanup, use `[p]warnflags <message_link>` with the original post link to review flags. A repost that reaches the threshold just before the cutoff still gets the full hour.

With moderation cases active, moderators with Manage Messages can review flag alerts in the configured private alert channel. **Mark as valid** records the reviewer on the alert and closes it. **Mark as false positive** also opens a private preview of the members, post and reason. Choose **Warn all** within 10 minutes or **Skip warnings** to leave just the verdict. The review buttons work across restarts.

After **Warn all**, the bot updates the original alert with the number of warnings issued and any skipped members, then removes the preview. This also applies when you reply to an alert with `[p]warnflags`. If no warnings were issued or the bot could not update the alert, the preview explains what happened. When you use a post link directly, the result stays on the preview.

Use `[p]warnflags <message_link> [reason]` in any private channel where you have Manage Messages. Paste the original post link even if it has fewer flags than the alert threshold. You can also reply to the bot's alert with `[p]warnflags` in the configured alert channel. Only the moderator who opened a preview can confirm. The bot checks current reactions again, skips bots, departed members and anyone outside the moderator's or bot's role hierarchy, and excludes new or withdrawn flags. Each confirmation groups the eligible members into one case. A member can receive only one zero-point warning per post, even if multiple moderators confirm. The bot cannot reconstruct reactions that were removed before review.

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

Gateway events and committed ban operations are stored immediately. A low-cost catch-up runs after startup when migration is complete.

Weekly reconciliation runs every Sunday at `04:20 UTC`. It re-reads a 14-day audit overlap and does not read the full active ban list.

`sync` reads new audit entries. `repair` reads available audit entries and the active ban list, then rebuilds the projection. Servers awaiting ledger import also read Red ModLog. Repair requires the literal `confirm` argument.

## Operational errors

Unexpected command, event, migration, synchronization, repair, scheduler, database, and
rendering failures use the shared `[p]nhcogs errors` configuration. See the [shared
command catalog](../README.md) for setup and privacy rules.

Expected input and permission errors return a short useful response and aren't reported as
operational errors. Public error replies omit raw exceptions, audit IDs, case numbers, source keys, reasons and database identifiers.

## Stored data and deletion

The moderation ledger stores sanctions, reasons and edits, moderator and subject IDs, deadlines, request identifiers and publication addresses. Group cases also store each member’s issuance and reversal event references. Report history includes confirmed submissions, attachments, delivery records, staff replies, internal notes and blocks. The settings database stores per-server channels, roles, cleanup days, mute duration, return URL and notification options. Report numbering starts at 1 for each server. Ordinary user and strict-user deletion requests erase the user's submitted content and attachments and anonymize staff attribution. Report state, reply routing, rate limits and blocks survive. Owner and deleted-account requests also remove the user's reports and blocks against them.

Pending audit posts in `audit-delivery.sqlite` can contain message text before and after edits, deleted text and attachment names, command text, reasons and user, moderator, source and destination IDs. The bot stores the event time, target audience, send identifier and retry state with each pending post. Delivery confirmation removes the local copy. Undelivered records expire 24 hours after collection, including records awaiting confirmation. The publisher prunes overdue content on startup and during operation. Guild removal clears that server’s pending posts. Red user-data deletion removes pending records identified with the user as the subject or actor. Discord controls retention of messages already sent.

Gallery channel IDs, the exempt role ID, and the deletion delay are stored per server in the `gallery` table of the shared `NHCogs/settings.sqlite` database. The gallery does not store messages or attachments.

Automatic reactions store channel and emoji settings per server. Alerts store the source message ID to prevent repeat notifications. The bot deletes both when it leaves the server.

NHModeration stores immutable source observations and rebuildable canonical actions. Stored fields may include guild, target, technical executor, credited moderator, and channel IDs, action type, timestamps, reasons, expiry, source identity, migration identity, attribution, and synchronization cursors. Operational failure records are stored in the shared operational error database. Message filter groups, phrases, modes, and channel IDs are stored per guild in the shared `NHCogs/settings.sqlite` database.

Observations retain available usernames, global names, server nicknames, account creation and current membership join dates, bot/system flags, and public account flags. Account creation can be derived from a Discord snowflake when the profile is sparse. Its provenance distinguishes profile metadata from snowflake derivation. Missing fields remain unknown. No avatar data or message content is added.

The snapshot belongs to the observation time, not the date of an older imported action. Gateway events, audit entries, Red ModLog cases, initial ban snapshots, and repair snapshots preserve the metadata available when observed. Later snapshots do not overwrite earlier evidence. Live ban observations may also retain NHMisc's bounded message, active-day, and distinct-channel counts with their window and coverage. An unavailable source is not zero activity. Historical imports do not query current activity.

Existing SQLite databases upgrade transactionally. Old observations remain valid with null snapshots. This does not add new ban sources or change action matching and BanChart counting.

`NHModerationHistory.export_history(guild_id)` reads observations, canonical actions and synchronization coverage in one local read transaction. Discord IDs are decimal strings and times are UTC ISO 8601. Canonical action IDs are export-local because rebuilding can replace database IDs. Supporting observation IDs preserve the evidence links. The read does not query Discord or claim complete lifetime coverage.

Ordinary user and strict-user deletion requests remove optional account and activity snapshots. Owner and deleted-account requests also anonymize matching identities and reasons, clear ignored user and moderator IDs, then rebuild affected actions. Guild removal deletes the guild's history, synchronization state, migration state, failures, and configuration. Retained history otherwise survives unbans and member departure. Exported copies cannot be retroactively scrubbed after download or publication.
