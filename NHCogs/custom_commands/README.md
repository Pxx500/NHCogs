# Custom Commands

Custom Commands stores server-owned text commands in SQLite. Regular members invoke them
with `/cc` or by typing `[p]<name> [arguments]` in chat. The management group is `[p]customcom`, with `[p]cc` as an
alias.

## Chat command

`[p]<name> [arguments]` posts the command's response in the channel, for example
`[p]lookup copper pipe`. It uses the same access rules, cooldowns and usage statistics as `/cc`.
If an argument is missing or invalid, the bot replies in the channel with the syntax,
without consuming the cooldown. Repeating a command in the same channel within 5 seconds
gets no reply. Syntax and cooldown replies for a command appear at most once every 5 seconds per channel. Names are lowercase and must match exactly. Use `/cc` to browse, search or ping a member.

## Slash command

`/cc` has one text field, **name**. Enter a full name to post its response in the
channel. For commands with placeholders, type the arguments after the name in the
same field, for example `lookup copper pipe` for a command named `lookup`.
Use the optional **ping** field to mention a member in the public result. When browsing or searching,
the bot mentions that member only after you select and successfully run a command.

Enter `list` to browse this channel's available commands privately, up to 20 per page.
Commands with several visible responses show their count, for example `3 responses`.
Other visible entries show a short response preview. A web address appears as a clickable filename, last path segment, or domain. Underscores in filenames and page names appear as written.
Links written as `[label](URL)` keep the author's label, including inside a sentence.
Long targets count toward the page limit, so a page may contain fewer commands.
If a target cannot fit even on its own page, the preview shows its label as text. Select a name in **Run a command from this page**
to execute it. **Search** checks names and visible response text across the whole catalog,
showing name matches first. Name matches preview the first response, and text matches preview the first
response containing the search term. Searching also matches text in link destinations. **Clear search** or submitting an empty search returns to
the full list. Hidden previews
display as `[redacted]` and can only be found by command name.
Enter part of a name, such as `pip`, for a shortlist with previews and a **Use**
button beside each match. Choosing a command closes the private list. The bot
checks access again and posts the selected response to the channel if it succeeds.
Unused lists disappear after 10 minutes of inactivity.
An exact match posts a public interaction response with Discord's command header.
Choosing a command from a private list posts a standalone channel message with a small attribution line,
for example `pxx500 (324806409155903499) used /cc xu_tps`.
If an argument is missing or invalid, the bot shows the syntax privately.
You can correct the input immediately without consuming the command's cooldown.
An exact match runs immediately. Even a single partial match waits for a click.
`list` is reserved for browsing in the slash interface. Autocomplete also
suggests accessible names, up to 25 choices per request.

After loading the cog, the bot owner can enable `cc` with `[p]slash enable cc`
and publish enabled application commands with `[p]slash sync`.

## Inspect commands

These commands are available to regular guild members:

```ini
[p]commands
[p]customcom list
[p]customcom search <query>
[p]customcom show <name>
[p]customcom raw <name>
```

`[p]commands` is a standalone public command with its own public permission surface. It
shows the same output as `[p]customcom list`. The list and search results contain only
commands the caller can use in the channel where they requested the list. A command
restricted to another channel does not appear there. Direct `show` and `raw` requests
for inaccessible commands use the normal not-found message.
Lists and previews disable mentions. `list` and `search` show 15 commands per page. Each
entry uses one logical line in the form `/cc command - short preview`, with whitespace and
markdown normalized for compact display. The invoker navigates with Previous and Next
and closes the list with the red X button. Temporary list, raw, and delete controls expire
after 10 minutes.

A moderator can set each command's access from the **Access** button in its create or
edit thread. The modal has multi-select menus for users, roles, and channels or threads,
plus Off/On choices for **Private channels only** and **Hide response preview**. Each
menu supports up to 25 selections. Existing selections are preselected when reopened.
Selected users and roles are alternatives: a matching user **or** role may use the
command. A channel restriction and **Private channels only** must also match when set.
A private channel is hidden from `@everyone`, and private threads qualify. Channel IDs
match the exact channel or thread where the command is invoked.

All access fields are optional. Commands without restrictions remain available to
everyone, including commands created before access controls were added. **Hide response
preview** defaults to `Off`. Turning it `On` displays `[redacted]` in command lists for
people who can use that command. It does not hide the command's name or change direct
`show` and `raw` behavior for people who can use it. People without access do not see
the command in lists at all. Restricted invocations without access are silently ignored
and do not consume cooldowns or record usage.

Running the custom command itself preserves normal Discord mention behavior. `raw` shows
exact whitespace in code blocks with Previous and Next buttons. Responses containing a
code fence are provided in one exact `.txt` transcript instead.

## Usage chart

`[p]comchart` requires Manage Messages and shows help when called without arguments.
It uses the same ranked bars and donut chart as `chatchart`, with the top 10 custom
commands, counts, percentages, and an Other slice for the remaining commands.

```ini
[p]comchart [channel_or_thread|server] <days>
```

Without a target, the chart covers the current channel. A channel or thread accepts
a mention or raw ID and must be visible to the caller. `server` covers the whole
guild and must be used in a private moderator channel. Reports from private channels
also require a private destination.

For example, `[p]comchart 7` shows this channel and `[p]comchart server 30` shows
the server. Days are UTC calendar days including today, not rolling 24-hour periods.
Collection starts when this version is deployed. Earlier usage isn't backfilled.

Only successfully sent responses count. Rejected invocations and failed responses
don't count. Random variants share their command's counter. Daily totals live in the
existing Custom Commands database without message content or user IDs. Deleting a
command keeps its historical totals. Reusing its name continues the same ranking entry.

## Create and edit

These commands require Manage Messages:

```ini
[p]customcom create
[p]customcom create <name>
[p]customcom create simple <name> [initial response]
[p]customcom create random <name>
[p]customcom edit <name> [replacement response]
```

`create` with no name lists `simple` and `random`. Names are one word of up to 60 characters. `create <name>` still opens a simple command, and `add` remains an alias of `create`. Run create and edit in a server text channel, including a public one. The bot opens a public thread on the command message. Anyone who can see the channel can see the thread. Only the moderator who opened it can use the controls while they have Manage Messages. The thread shows the response list and editing controls as soon as it opens. Access opens the moderator's private permissions form. Give the bot Create Public Threads, Send Messages in Threads and Manage Threads in the editor channel.

Any response text passed as a command argument is part of the invoking message. Add and Edit open a form for the moderator. Submitting the form updates the response preview for everyone who can see the thread. The same editor is used for creation and
editing. It shows five responses per page and provides a response selector plus Previous,
Next, Add, Edit, Delete, Weight, Move, View exact, Save, and Cancel controls. View exact
uses a code block or an exact `.txt` attachment when the response contains a code fence.

Messages still add responses with weight `100`. The existing text controls remain
available for faster editing:

Thread controls:

```ini
weight <response number> <1-1000>
remove <response number>
replace <response number>
move <response number> <new position>
```

Save validates and writes the complete draft in one transaction. Cancel discards the draft and immediately deletes the thread. After 30 minutes of inactivity the bot discards the draft and locks and archives the thread. Save requires a private moderation log where the bot can send messages and attach files. Before saving, the bot records the moderator and the complete before-and-after settings there. Large records use numbered parts. Keep the moderation log channel to retain the edit history. If delivery fails, the draft stays open for retry. Once the bot confirms the saved revision in the log, it deletes the editor thread. If confirmation or deletion fails, it shows the outcome and attempts to lock and archive the thread.

Missing arguments, invalid values, cooldowns, and other expected command failures use
Red's normal command feedback. Unexpected failures are also reported through the shared
`[p]nhcogs errors` configuration and its maintainer ping.

## Cooldowns and deletion

```ini
[p]customcom cooldown <name>
[p]customcom cooldown <name> <seconds> [member|channel|guild]
[p]customcom delete <name>
```

Omit the seconds to see the current cooldowns and the command to change them.
The default scope is `member`. A zero or negative cooldown removes that scope.
Delete shows the command name and response count before asking for confirmation.
Edits, cooldown changes and delete confirmations apply only to the command version
you opened. If someone changes it or recreates it under the same name, start again.

## Responses and arguments

Each response has a stable ID, display order, and integer weight from `1` through
`1000`. Weights are proportional and do not need to total `100`. New and imported
responses use weight `100` by default.

A placeholder such as `{0}` inserts an argument the user types after the command name. A
command can have up to ten arguments. Add a type after a colon, as in `{0:Member}`, and a
field after a dot, as in `{0.display_avatar:Member}` or `{0:Member.display_avatar}`. Every
response in one command must use the same argument signature.

| Argument type | Fields |
| --- | --- |
| None, `str`, `query`, `int`, `float`, `complex`, `bool`, `list`, `set`, `frozenset`, `tuple` | None |
| `Member` | `name`, `display_name`, `global_name`, `nick`, `id`, `mention`, `avatar`, `display_avatar`, `guild_avatar`, `color`, `colour`, `created_at`, `joined_at` |
| `Role` | `name`, `id`, `mention`, `color`, `colour`, `created_at` |
| `PartialEmoji` | `name`, `id`, `url`, `animated` |

Responses can also describe the invocation. `{author}`, `{channel}`, `{guild}` and
`{server}` work on their own or with a field. `{message}` needs a field.

| Placeholder | Fields |
| --- | --- |
| `author` | The `Member` fields |
| `channel` | `name`, `id`, `mention` |
| `guild`, `server` | `name`, `id`, `icon`, `member_count`, `created_at` |
| `message` | `content`, `id`, `jump_url`, `created_at` |

Other argument types and fields are rejected when a command is saved. Types such as
`Message`, `Guild` and `User` are not supported because the bot would search every server
it can see and could show content the user cannot. A stored command that uses an
unsupported argument replies with the reason instead of its response until a moderator
edits it. Other text in braces, such as `{server.properties}`, is posted unchanged.

## Stored data

The cog stores guild IDs, lowercase command names, response content, weights, response
order and IDs, cooldown settings, revisions, author and editor IDs and names, and create
or edit timestamps. User-data requests replace matching author and editor identity
with `Deleted User` in the catalog. Command content, cooldowns, and configured access
rules remain. Discord account deletion also redacts matching individual access IDs
without opening a restricted command to others.

Cooldown deadlines are kept only in memory and reset when the cog or bot restarts.
User-data requests do not prevent new author or editor records when the user creates or
edits another command.

## Permanent replacement

Loading `NHCogs` permanently removes the official `customcom` package from Red's autoload,
unloads the official extension when present, and activates this replacement from the
existing SQLite catalog. `NHCogs` also persists its own package name so a later restart
retries the intended state. An unknown cog that owns the same names stops
`CustomCommands` from loading while the other `NHCogs` subcogs continue loading, and it
is never removed automatically.
