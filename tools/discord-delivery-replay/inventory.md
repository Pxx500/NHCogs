# Outgoing operation inventory

[The editable scheduling diagrams](discord-request-priorities.drawio) show event priorities, dispatch and recovery, and coverage by cog.

## Operations using shared admission

The bot classifies individual outgoing calls at the operation that issues them. A workflow can use several priorities. The paths below are relative to `NHCogs/`.

Use `send_reply` for command replies and `send_private_reply` for protected output. The latter checks the live channel and caller after waiting. For channel posts use `send_message` on the shared scheduler or `run_message` when the operation needs to check live state before sending. These paths share the same channel limit. If a caller times out or unloads, admitted P2 and P3 calls keep their slots until discord.py finishes, including any global rate-limit retry.

| Workflow | Calls that go through admission |
| --- | --- |
| NHMisc role tracking and achievements | Scheduled synchronization, startup repair, progress-message edits, role restoration and role writes from bulk reconciliation use P2. The REST member scan releases its slot between pages of at most 1,000 members. Optional voice and role attribution reads use P3. Requested achievement cards, confirmations, notices requiring staff attention and command replies use P1 (`nhmisc/nhmisc.py`, `role_analytics_service.py`, `achievement_views.py`) |
| NHMisc forums and bot proxy | Automatic forum post fetch and pin use P2. Interactive proxy sends, reply target lookups, dashboard updates, webhook discovery and creation use P1. Session teardown and startup recovery use P2. Character publication uses the webhook's own transport (`nhmisc/forum_autopin.py`, `bot_proxy*.py`) |
| MessageTriggers | An automatic response uses P2 per channel. When it reaches the front, the bot rechecks the winning rule, cog state and moderation filter. Editor replies use P1 (`trigger/cog.py`, `trigger/editor.py`) |
| CustomCommands and shared editors | Requested responses, editor threads and editor evidence use P1. Periodic thread refresh, archive and recovery-copy cleanup use P2. Local catalog writes stay in SQLite (`custom_commands/`, `editor_threads.py`) |
| GitHubTickets | Ticket publication, message edit and deletion, thread creation and cleanup, recovery lookups, automatic reviewer pings and ticket completion logs use P2. Human-requested reviewer pings, command replies and dashboard follow-ups use P1 (`githubtickets/discord_projection.py`, `githubtickets/githubtickets.py`, `githubtickets/dashboard.py`, `githubtickets/ticket_views.py`) |
| ConsoleDump and shared replies | Requested console exports use P1. Immediately before attaching the file the bot checks the current channel visibility and the moderator's permissions again. Command overviews and command errors use the reply priority (`consoledump/consoledump.py`, `command_overview.py`, `command_feedback.py`, `command_reply.py`) |
| NHModeration audit | Listener records enter the durable audit queue. Delivery and optional attribution or invite lookups use P3. The sender checks visibility and current settings again before each post (`nhmoderation/audit.py`, `nhmoderation/audit_outbox.py`) |
| DiscordTraffic | Requested reports and exports use P1. Its HTTP observer records existing calls independently of scheduling (`traffic/cog.py`, `traffic/transport.py`) |

Initial interaction callbacks and deferrals go directly to the interaction adapter to meet Discord's acknowledgement deadline. Follow-up messages in these workflows use P1 capacity and the webhook's own rate limits. Edits to or deletion of an interaction's original response also use the interaction adapter. Red's own help rendering, guild member chunking over the Gateway, CDN attachment reads, external GitHub requests and calls made by other installed cogs use their respective clients.

## Moderation, cleanup and staff notifications

| Workflow | How its operations run |
| --- | --- |
| Manual Honeypot punishment | Initial interaction acknowledgement uses the interaction adapter. P0 covers the member lookup, required private evidence, source deletion, roles, kicks and bans. P1 covers the final case edits, public result and moderator follow-up. The bot checks the audience of the evidence channel again before each write |
| Automatic enforcement and JoinWatch | P0 covers member resolution for enforcement, role assignments and releases, source deletion attempts and kicks or bans. Routine invitation bookkeeping and incident messages use P1 for participant and staff replies. Reports, panel maintenance and post-ban cleanup use P2 |
| Cleanup and moderation history | Cleanup handles each individual or bulk deletion through P2. The history reader returns capacity between groups of at most 100 records. A discord.py iterator can make another HTTP request inside a group if Discord omits records. Red's own case-history operations keep their native transport |
| NHModeration notices and reactions | A moderated source deletion is P0. Each preset reaction, scheduled notice refresh and timeout cleanup uses P2. A reaction alert fetches the source and checks voters in groups of at most 100 at P1, then rechecks the private destination when the alert is allowed to send |
| Staff and command replies | Operational error alerts are P1 and share the channel's message-send scope. A failed log request releases its slot before the bot reports the error. Configured routine logs run at P2, and their callers can request P1 for time-sensitive alerts. Command replies use the Red context's active transport |
| Other transports | Interaction callbacks, including initial deferral and modal presentation, keep Discord's response deadline. Editing an interaction's original response uses its webhook. Calls into Red Mutes and Red modlog, attachment reads and external image services can add latency outside NHCogs admission |

## Replay baseline

The replay compares these operations with repository revision `eb04474`, which used a dedicated one-second role queue. The [historical operation inventory](https://github.com/Pxx500/NHCogs/blob/39a75f2f28c9ad1547dd3ee1c6505e32d5d1c9a6/tools/discord-delivery-replay/inventory.md) records the call sites at that revision.
