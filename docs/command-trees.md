# Command trees

Prefix command groups share one overview helper, `NHCogs/command_overview.py`. Cog READMEs list the commands. This file is the shape those overviews follow.

## Overviews

When a moderator runs a command group without arguments, show each available path up to its next branch. Apply this rule at every level of the tree.

- If a path leads to a final command without branching, show its full invocation, including required and optional arguments.
- If a path reaches a group with multiple visible subcommands, show how to invoke that group and stop there. Running the group shows the next set of choices.
- Ignore hidden subcommands when identifying branches and building the overview.

In a private moderator channel an overview may also show current values. In a public channel it shows syntax only and says to run the command in a private moderator channel. Overview output does not ping anyone.

Each listed line is `` `{prefix}{qualified name} {usage}` - {short help} ``. The public usage string wins over the callback parameter name. A nullable setting documents `[channel|clear]` even when the parameter is only named `channel`.

## Missing and omitted arguments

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
