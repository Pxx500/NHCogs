# Discord request scheduling

When a moderator bans a member, the bot may need to collect evidence, issue the ban, confirm the result and publish an audit entry. Choose a priority for each request. This lets the ban proceed while audit messages wait for delivery.

## Choose a priority

| Priority | When to use it | Example |
| --- | --- | --- |
| `Priority.ENFORCEMENT` (P0) | A moderation decision depends on this request | Fetch the target member, save required evidence, remove harmful content or issue a ban |
| `Priority.REPLY` (P1) | Someone is waiting for an answer or a time-sensitive alert | Confirm a ban, respond to a command or alert staff |
| `Priority.BACKGROUND` (P2) | Routine work can run in small steps | Refresh a panel, apply a scheduled role update or delete a page of old messages |
| `Priority.AUDIT` (P3) | Record what happened or look up optional details | Resolve the moderator for a role change or publish an audit post |

The same Discord method can serve different purposes. A member lookup required for a ban is P0. A member lookup during a scheduled role sync is P2. For a manual ban, the confirmation is P1 and the audit post is P3.

![How one event produces requests with different priorities](../tools/discord-delivery-replay/event-priorities.png)

## Choose a helper

Use [`for_bot(bot)`](discord_admission.py) to get the shared scheduler. Get it from the current bot when submitting work. Pass the callable and its arguments separately so the scheduler controls when it starts.

| Operation | Entry point |
| --- | --- |
| Reply to a Red command | `send_reply(ctx, ...)` |
| Send protected command output | `send_private_reply(ctx, ...)` for each page or upload |
| Acknowledge an interaction | `interaction.response.defer(...)`, `interaction.response.send_modal(...)` or `send_interaction_reply(interaction, ...)` |
| Send an interaction follow-up | `send_followup(interaction, ...)` |
| Post to a channel | `gate.send_message(priority, channel, ...)` |
| Delete a message or partial message | `gate.delete_message(priority, message, reason=DeletionReason.GALLERY)` |
| Delete a batch in one channel | `gate.delete_batch(priority, channel, messages, reason=DeletionReason.CLEANUP)` |
| Expire a temporary channel message | `expire_message(bot, message, delay)` from `command_reply` |
| Post after a live check, or reply to a particular message | `gate.run_message(priority, channel_id, operation, ...)` |
| Serialize calls on another shared route | `gate.run_scoped(priority, (route, resource_id), operation, ...)` |
| Run a P0 request or a call without a shared scope | `gate.run(priority, operation, ...)` |

Use the deletion helpers for channel messages. Select a `DeletionReason` from `discord_admission`. Everyone who can read the deletion log sees that label. Bulk requests send the same label to Discord. Keep message text, matched phrases and moderator notes out of the label. Pass `allowed` when permissions need a fresh check at admission.

The bot tracks in-flight deletes across scheduler reloads and keeps up to 1,024 successful requests in memory for 30 seconds. The audit listener matches a single message ID or the full set of IDs for a bulk event. It waits up to two seconds when the gateway arrives first. New callers need no audit listener or storage changes.

The [reply helpers](command_reply.py) handle the active Red context. Initial interaction responses and deferrals use the interaction transport immediately. Follow-ups use P1 capacity and Discord's webhook limits. `send_private_reply` checks the current channel and caller after waiting. Check access before reading sensitive data as well.

### Moderator action and protected confirmation

This example starts after the command has checked authorization, validated the target and saved any required evidence. Each request releases its slot before the next one starts.

```python
import discord

from NHCogs.command_reply import send_private_reply
from NHCogs.discord_admission import Priority, for_bot


async def ban_and_confirm(ctx, member, reason, delete_message_seconds, confirmation):
    gate = for_bot(ctx.bot)
    await gate.run(
        Priority.ENFORCEMENT, ctx.guild.ban, member,
        reason=reason, delete_message_seconds=delete_message_seconds,
    )
    await send_private_reply(ctx, confirmation, allowed_mentions=discord.AllowedMentions.none())
```

P0 uses `run` directly. The scoped methods, including `send_message` and `run_message`, reject P0. Keep permission checks, storage, formatting and the rest of the workflow outside the scheduled request whenever possible.

### Background messages and edits

```python
from NHCogs.discord_admission import Priority, for_bot


async def post_summary(bot, channel, summary):
    return await for_bot(bot).send_message(Priority.BACKGROUND, channel, summary)


async def refresh_panel(bot, message, embed):
    await for_bot(bot).run_scoped(
        Priority.BACKGROUND, ("edit-message", message.channel.id), message.edit, embed=embed
    )
```

For protected posts, recheck the configured destination, audience and permissions inside the admitted callback. Use the existing [operational log helpers](operational_support.py) for staff logs. See [editor records](editor_threads.py) for a multipart upload that checks every part.

### Mistakes to catch in review

- Calling `channel.send(...)` directly in a listener bypasses scheduling. Use `send_message` or pass the callback to `run_message`.
- Passing `member.kick(...)` to `run` creates a coroutine too early. Pass `member.kick` and the arguments separately.
- Calling a scheduled helper inside another scheduled callback can deadlock on the same channel. Inside an admitted callback, call the Discord method directly.
- A loop inside one callback can monopolize a slot. Submit each write or bounded page separately. For lazy iterators, schedule the step that consumes the page. See [moderation history](nhmoderation/nhmoderation.py) and [role synchronization](nhmisc/role_analytics_service.py).

## Rate limits and reloads

The scheduler admits eligible enforcement requests first. Of the six default slots, one stays available for enforcement and one for replies. Each class can use the other four slots while they are free. By default, P2 and P3 share two concurrent slots and start at least 50 ms apart. A ready P3 request gets a turn after four competing P2 starts. Requests sharing a message channel wait for the preceding send to finish. A known exhausted route can wait while other channels proceed.

discord.py handles HTTP rate limits and retries. A global bot limit pauses new bot-token requests, including enforcement. Priority controls which eligible request starts next. An in-flight operation keeps its slot until it settles.

The suite owns startup and shutdown. Individual cogs can call `gate.cancel_waiting(tasks)` for their own queued work. Closing the shared scheduler affects every cog. During reload, admitted background calls can finish even if the caller times out, and their reservations carry over to the replacement scheduler.

## Audit delivery

Use the [NHModeration audit listener and destination](nhmoderation/audit.py) for new audit events. A direct P3 send only schedules a request. The [audit outbox](nhmoderation/audit_outbox.py) provides storage, grouping and recovery.

1. Store the event and its original time in SQLite. The first event opens a ten-second window. Later events cannot extend the deadline.
2. Keep guilds, channels and audiences separate. A post holds up to five events for one subject or the same event type for up to three subjects. Close a group early when it fills, reaches a message limit or encounters an incompatible event.
3. Before posting, recheck the configured destination, visibility, ignore lists and permissions. If a private edit destination is unavailable at intake, skip the edit and log a diagnostic without message content.
4. Resume pending posts after restart. If a response is lost, retry with the same nonce within 30 seconds of the first attempt. After that, hold uncertain posts while later ones proceed. A matching confirmation clears the record. Remaining records expire 24 hours after intake.

![How requests wait, retry and resume](../tools/discord-delivery-replay/dispatch-and-recovery.png)

## Verification

Run the architecture check and scheduler tests from the repository root.

```sh
python -m pytest -q tests/test_discord_scheduling.py tests/test_discord_admission.py
```

The [architecture check](../tests/test_discord_scheduling.py) scans the extension for direct calls to common REST methods. If a call is flagged, use the appropriate helper. For a callback already scheduled by its caller, verify where it is admitted and cover it in a behavior test. Keep reviewed exceptions specific to the call site. Review indirect calls, aliases and lazy iterators manually.

Exercise the actual command or listener with a blocked channel and another ready channel. For protected output, change permissions while the request waits. For scheduler or audit changes, follow the [offline replay instructions](../tools/discord-delivery-replay/README.md) to check rate limits, restart recovery and foreground latency.

## Operations by cog

![Discord request coverage by cog](../tools/discord-delivery-replay/cog-coverage.png)

[Editable diagrams](../tools/discord-delivery-replay/discord-request-priorities.drawio) · [Scheduling implementation](discord_admission.py)

Paths in the tables are relative to `NHCogs/`.

| Workflow | Scheduled requests |
| --- | --- |
| NHMisc role tracking and achievements | Scheduled synchronization, startup repair, progress-message edits, role restoration and role writes from bulk reconciliation use P2. The REST member scan releases its slot between pages of at most 1,000 members. Optional voice and role attribution reads use P3. Requested achievement cards, confirmations, notices requiring staff attention and command replies use P1 (`nhmisc/nhmisc.py`, `role_analytics_service.py`, `achievement_views.py`) |
| NHMisc forums and bot proxy | Automatic forum post fetch and pin use P2. Interactive proxy sends, reply target lookups, dashboard updates, webhook discovery and creation use P1. Session teardown and startup recovery use P2. Character publication uses the webhook's own transport (`nhmisc/forum_autopin.py`, `bot_proxy*.py`) |
| MessageTriggers | An automatic response uses P2 per channel. When it reaches the front, the bot rechecks the winning rule, cog state and moderation filter. Editor replies use P1 (`trigger/cog.py`, `trigger/editor.py`) |
| CustomCommands and shared editors | Requested responses, editor threads and editor evidence use P1. Periodic thread refresh, archive and recovery-copy cleanup use P2. Local catalog writes stay in SQLite (`custom_commands/`, `editor_threads.py`) |
| GitHubTickets | Ticket publication, message edit and deletion, thread creation and cleanup, recovery and rebuild lookups and automatic reviewer pings use P2. Human-requested reviewer pings, command replies, rebuild results and dashboard follow-ups use P1 (`githubtickets/discord_projection.py`, `githubtickets/githubtickets.py`, `githubtickets/dashboard.py`, `githubtickets/ticket_views.py`) |
| ConsoleDump and shared replies | Requested console exports use P1. Immediately before attaching the file the bot checks the current channel visibility and the caller's bot ownership and channel access again. Command overviews and command errors use the reply priority (`consoledump/consoledump.py`, `command_overview.py`, `command_feedback.py`, `command_reply.py`) |
| NHModeration audit | Listener records enter the durable audit queue. Delivery and optional attribution or invite lookups use P3. The sender checks visibility and current settings again before each post (`nhmoderation/audit.py`, `nhmoderation/audit_outbox.py`) |
| DiscordTraffic | Requested reports and exports use P1. Its HTTP observer records existing calls independently of scheduling (`traffic/cog.py`, `traffic/transport.py`) |

Red's own help rendering, guild member chunking over the Gateway, CDN attachment reads, external GitHub requests and calls made by other installed cogs use their respective clients.

### Moderation, cleanup and staff notifications

| Workflow | How its operations run |
| --- | --- |
| Manual Honeypot punishment | Initial interaction acknowledgement uses the interaction adapter. P0 covers the member lookup, required private evidence, source deletion, roles, kicks and bans. P1 covers the final case edits, public result and moderator follow-up. The bot checks the audience of the evidence channel again before each write |
| Automatic enforcement and JoinWatch | P0 covers member resolution for enforcement, role assignments and releases, source deletion attempts and kicks or bans. CAPTCHA invitations use P1 after the restriction and verification timer are saved. Incident messages also use P1. Reports, panel maintenance and post-ban cleanup use P2 |
| Honeypot channels and GIF warnings | A moderator's request to create a channel uses P1. GIF warning edits use P2 on the channel's edit route. Removing the source message uses P0 |
| Cleanup and moderation history | Cleanup handles each individual or bulk deletion through P2. The history reader returns capacity between groups of at most 100 records. A discord.py iterator can make another HTTP request inside a group if Discord omits records. Red's own case-history operations keep their native transport |
| NHModeration notices and reactions | A moderated source deletion is P0. Each preset reaction, scheduled notice refresh and timeout cleanup uses P2. Reaction alerts read counts from the source message at P1 and recheck the private destination before sending. Only warning reviews fetch voters, in groups of at most 100 at P1 |
| Staff and command replies | Operational error alerts are P1 and share the channel's message-send scope. A failed log request releases its slot before the bot reports the error. Configured routine logs run at P2, and their callers can request P1 for time-sensitive alerts. Command replies use the Red context's active transport |
| Other transports | Interaction callbacks, including initial deferral and modal presentation, keep Discord's response deadline. Editing an interaction's original response uses its webhook. Calls into Red Mutes and Red modlog, attachment reads and external image services can add latency outside the scheduler |
