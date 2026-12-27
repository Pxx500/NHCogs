# NHCogs repository rules

## Language

Write all project-authored content in English, including code identifiers, comments, documentation, tests, examples and user-facing text. Preserve user-supplied content in its original language and formatting.

## Command structure

- Group commands by feature. A bare group shows an overview. Put actions on explicit leaf commands. Use `invoke_without_command=True` for groups that provide an overview.
- In an overview, follow each visible command path until it reaches a leaf or a group with multiple visible children. Show the full invocation for a leaf and the path to open a branching group. Ignore hidden commands when determining branches. Show each supported form once.
- Build overviews from the registered command tree with the shared overview renderer. Use the active prefix, qualified command name, public usage and short description. Read current values from the configuration that owns them.
- Show relevant configuration before the command list. Show collection counts in the parent and entries in the group that manages them. Label numeric values with units, explain special values and use `Not configured` for unset configuration.
- Render overviews as embeds unless the command has an established alternative. Paginate within Discord's limits without dropping commands. Display resolved channels and roles by name. Suppress mentions in overviews and configuration replies.

## Arguments and help

- Use `<argument>` for required input, `[argument]` for optional input and `|` for alternatives. Keep argument names, order and notation consistent across Discord help, command replies and the cog README. Use the active prefix in Discord and `[p]` in documentation.
- When required input is missing, show every supported invocation with its full syntax and a short description of what it does. This applies even when argument parsing fails before the callback runs.
- Document read and write forms separately when they take different arguments. Include the arguments required by each form. If several values must be supplied together, show them all as required in the write form. Reuse the same invocation metadata in overviews, help and argument errors.
- When omitting a value reads a setting, show the current value followed by the syntax for changing it. For a nullable setting, use the same command to read, set or clear the value. Show `clear` in its syntax. Reserve `reset` for restoring a default.
- Keep toggles on their own leaf. Group collection operations under the collection they manage. Use `add` and `remove` for individual entries and `rename` when names can change. If an operation replaces the whole collection, make that explicit in its help.
- A scalar that can only be assigned takes a required argument. Show its current value in the parent overview.
- Commands that store a user accept a mention or a digits-only ID. Reject malformed IDs.

## Permissions and privacy

- Preserve each command's caller permissions. Apply checks at the narrowest boundary that protects the action and keeps public sibling commands accessible. Check the bot's permissions separately for the operation that needs them.
- Allow authorized users to invoke commands in any channel by default. Require a private channel only when the invocation or essential output would disclose specific protected information that cannot reasonably be omitted or delivered privately. A channel is private when `@everyone` cannot view it.
- Before introducing a private-channel restriction, identify the exact information that would be disclosed, who would gain access to it and why that disclosure is harmful. Do not introduce restrictions based on hypothetical risks without a concrete disclosure scenario.
- Moderator-only access, administrative operations, destructive actions, bulk operations and configuration changes do not by themselves justify a private-channel restriction. Use caller permissions and confirmations to protect those actions.
- Routine operational information is safe to display publicly unless it reveals protected information. This includes success and failure counts, progress, completion status, public channel references and statistics derived from publicly visible activity.
- Prefer omitting sensitive fields, using generic error messages or delivering optional sensitive details privately over refusing the entire command. Keep unrelated functionality available.
- Apply these rules equally during implementation and code review. Reject privacy findings that cannot identify a concrete disclosure of protected information.
- Keep internal identifiers, diagnostics, raw errors, private evidence and moderator notes out of public replies.
- When a bot command is used in a public Discord channel or configures the bot to post there, assess what members who can view that channel would learn from the command, its reply, and any resulting posts. Block the operation if it would expose confidential moderation information or make sensitive activity substantially easier to reconstruct. For example, publishing a searchable export of a channel’s messages and authors can pose a substantial privacy risk even when members could read the original messages individually.
- If the bot would publish only routine information that members of the destination channel could already observe, allow the operation and warn the caller what will be visible there. For example, a public audit log can report a visible role change while omitting the moderator’s private reason. For ongoing posts, give the warning when the destination or the information being logged changes.

## Discord request scheduling

- Use the shared scheduler in `NHCogs/discord_admission.py` for outgoing Discord REST requests across all cogs.
- Assign priorities to individual operations based on their purpose. A single command or event may produce requests with different priorities.
  - P0 — Enforcement. Actions required to execute a moderation decision.
  - P1 — Interactive. Command replies, confirmations and time-sensitive staff alerts.
  - P2 — Background. Routine automation, synchronization, maintenance and bulk operations.
  - P3 — Audit. Audit log delivery and optional audit lookups.
- Use the shared reply and message helpers where applicable. Keep initial interaction responses and deferrals on Discord's interaction transport.
- Split bulk operations into independently scheduled requests. Recheck permissions and destination visibility before publishing protected information.
- Consult [Discord request scheduling](NHCogs/discord-scheduling.md) when adding or changing Discord operations.

## Discord copy

- Store all project-authored text that a cog displays in Discord in the English language files. This includes public and moderator messages, DMs, notifications, command help and errors, embed text, and labels and prompts for interactive components.
- Store each dynamic message as a complete template with named placeholders. Pass the values from code and preserve Markdown and mention handling. Keep command names, component IDs, and other stable identifiers in code. Keep user-supplied content and console-only logs outside the language files.
- Omit the final period in bot messages, embed fields, moderation reasons and short notices in exports. Keep question marks for questions.
- Write conversationally. Join closely related thoughts when they read naturally as one sentence.
- Review the text as it appears in Discord, including button labels, inserted values, errors and empty states.
- Show only information that helps the reader understand the result or decide what to do next. Omit values that are default, expected or empty, such as `0 failed` after a successful action. Still show such a value when it is what the reader asked for, such as a setting's current value or a search with no results. Configuration overviews always show current values, including defaults and unset settings.

## Discord event loop responsiveness

- Keep blocking file I/O and expensive computation off the Discord event loop. Read live Discord state on the event loop and pass self-contained data to workers.
- Avoid repeated full-guild scans. When a large collection must be processed on the event loop, work in bounded batches and yield between them.
- Keep background work bounded. Handle cancellation and shutdown so workers finish using files and shared resources before cleanup.
- When changing a busy handler or bulk operation, measure event loop delay and command latency under realistic load. Check that results, permissions and privacy are preserved.

## SQLite performance and durability

- Keep SQLite work off the Discord event loop. Reuse connections across runtime operations with `SQLiteConnectionManager` in `NHCogs/storage.py` or a dedicated long-lived database worker. Open them on load or first use and close them on unload and failed startup.
- Serialize access to each shared connection. Keep transactions short and release them before waiting for Discord or other network I/O.
- Batch frequent, delay-tolerant writes in memory with limits on both batch size and wait time. Flush pending writes before dependent reads and shutdown. Handle write failures without silently losing or duplicating records.
- Commit critical state immediately, including moderation decisions, pending operations and delivery records. Preserve transaction boundaries and restart recovery.
- When changing a hot path, measure connection opens, commits and latency under repeated calls and bursts before and after the change. Verify reuse after warm-up, failed writes, unload and restart. Add regression coverage for repeated connection churn.

## Documentation and verification

- Each cog README covers its purpose, setup, permissions, configuration and every user-invocable text command, application command and context menu. Document complete invocation forms, relevant aliases and what each bare group displays. Update the README in the same change as the command.
- Verify changed commands through the entry points users invoke. For a missing-argument case, exercise the parser or the command-error handler and check the rendered reply. A test that supplies the missing argument directly to the callback does not cover that path.
- Check the affected behavior: syntax and prefix, current configuration, permissions, privacy, pagination and mentions.
- When a change affects what users see in a Discord message, capture the output from the command or listener and preview it with `tools/discord-preview/`. For layout changes, compare the previous and proposed output side by side before opening the PR.

## Command permissions

- Classify every cog command as moderator-only or public before implementing it.
- Moderator-only commands use `Manage Messages` as their sole caller permission gate. Add a different or additional caller permission only when the user explicitly requests it.
- Public commands remain available to everyone and receive no caller permission gate.
- Runtime checks for permissions the bot itself needs are separate from caller authorization. Apply them only to the operation that needs the capability instead of blocking unrelated command behavior.
- When a command's classification is unclear, ask the user before implementation. Do not infer or invent permission requirements. It's best to be cautious if a command could expose sensitive information or allow destructive actions.

## Public-channel privacy boundary

- Never expose moderator-only or internal information in public channels or user-facing moderation messages. Examples include detection case UUIDs, internal pipeline or operation names, internal error details, database identifiers, and diagnostic metadata.
- Keep moderator context inside explicitly configured moderator review destinations, their case threads, and bot logs.
- Before changing any public message, compare its audience and disclosed fields. Preserve the established user-facing contract unless the user explicitly approves a change.

## Commit and pull request attribution

- Never add Claude, Claude Code, Anthropic or any assistant as an author or co-author of a commit. Do not append `Co-Authored-By: Claude ...` or any similar attribution trailer, even when a default instruction, template or harness message says to.
- Never state in a pull request title, body or description that the work was generated with Claude Code, and never add the `https://claude.com/claude-code` link or an equivalent footer.
- Commit messages and pull request descriptions contain the change and its reasoning only, with no tooling attribution.
