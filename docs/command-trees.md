# Command trees

Prefix command groups share one overview helper, `NHCogs/command_overview.py`. Cog READMEs list the commands. This file is the shape those overviews follow.

## Argument notation

Use the same notation in Discord help, command overviews, feedback and cog READMEs.

- `<argument>` is required for the displayed form of the command.
- `[argument]` can be omitted. For example, `[amount]` lets the bot use its default.
- A vertical bar separates choices. In `<summary|days>`, enter the word `summary` or a number of days. In `[all|messages|reactions]`, choose one mode or omit it.
- Show forms separately when one argument changes which others are required. A command that only shows help when called without arguments still needs its required arguments to perform the action.

Write `[p]` for the bot prefix in documentation. When typing a command, substitute the server's prefix and leave out the brackets and choice separators.

## Overviews

When a moderator runs a command group without arguments, show each available path up to its next branch. Apply this rule at every level of the tree.

- If a path leads to a final command without branching, show its full invocation, including required and optional arguments.
- If a path reaches a group with multiple visible subcommands, show how to invoke that group and stop there. Running the group shows the next set of choices.
- Ignore hidden subcommands when identifying branches and building the overview.

Show a short state summary before the command list when it helps moderators understand how the feature currently behaves. The next-branch rule limits command paths. A summary can include settings from deeper in the tree.

Show short values with their units and explain special values such as `0 s (off)`. For collections, show a count in the parent and the entries in the command that manages them. For example, the trigger overview shows enabled and disabled counts, the active server filter and its channel count, and both cooldowns.

Moderators can edit commands and triggers, start a CAPTCHA check, take moderation actions, and look up a member's public punishment history in a public channel. Keep each command's existing caller permissions.

Require a private channel only when the invocation or its required output would disclose bot-detection settings or private user data. Examples include detection thresholds in the command text and a moderation history export. If only optional details are sensitive, perform the action in the current channel, acknowledge the result there, and keep those details private. A public punishment record can be shown without its private evidence or staff notes.

Apply the same visibility rules to a summary as to the underlying settings. Show private settings in a private moderator channel. In a public channel, keep private values and counts hidden and direct moderators to a private channel. Overview output does not ping anyone.

Each listed line is `` `{prefix}{qualified name} {usage}` - {short help} ``. The public usage string wins over the callback parameter name. A nullable setting documents `[channel|clear]` even when the parameter is only named `channel`.

## Missing and omitted arguments

Use the same argument names, order and brackets in the overview, command help, setting readout and cog README. Define the runtime syntax once. If one invocation reads a setting and another requires several arguments together, list both forms separately. For example, `[p]trigger cooldown` reads both intervals and `[p]trigger cooldown <any_reply> <same_trigger>` sets them together. Repeat the write form below the saved values. Set the command's `usage` to the write arguments, `brief` to its write description and `extras["read_help"]` to its read description to display both overview lines.

When a command requires arguments and is invoked without any, show its help with the full syntax. Include the active prefix, required arguments, optional arguments, and each supported invocation form. For example, both `chatchart` and `emojichart` should show their own syntax when invoked without arguments.

If omitting an argument is a valid invocation, perform the documented action, then show the available arguments or subcommands below the result. For a setting that supports both reading and writing, show the current value first, followed by the syntax for changing it. Include `clear` if the setting can be cleared.

For example, running `!honeypot gifdetector` in a private moderator channel shows the current detector settings first, including whether detection is enabled and which channels it covers. A separate command overview follows. Under the branching rule above, that overview lists `!honeypot gifdetector channel`; running it reveals `add`, `list`, and `remove`.

## Nullable values

A single nullable value is one public command:

- Omit the argument to show the current value.
- Pass the value to store it.
- Pass `clear` to remove it.

`set` is not a documented command. A hidden `set` subcommand may keep an older longer path working, and overviews do not list it.

If that command also has a real sibling, such as `reset`, the overview lists the value command and that sibling. `reset` restores a default. It is not `clear`.

## Stored users

A command that stores a user accepts a mention or a digits-only ID. A token that contains a letter is rejected. `clear` still removes a nullable user setting.

## What stays nested

Toggles stay their own nested command. Do not fold `toggle` into the parent.

Collections stay `add` and `remove` under an argument-free group, plus `rename` where a name can change.

A scalar that is only assigned stays a required-argument leaf. The parent overview is where its current value is shown.

A show-or-set leaf stays optional when checking that one setting is the normal action. Omitting the argument shows the value. It does not become a required `set`.
