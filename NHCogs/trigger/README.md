# Message triggers

Moderators with server-wide Manage Messages can configure automatic replies to words and phrases. `[p]` is the active Redbot prefix.

Run `[p]trigger` to see how many triggers are enabled or disabled, the active server filter and its channel count, and both cooldowns in seconds. An empty server filter shows `off`. A cooldown of `0 s (off)` allows replies without waiting for that interval. The available commands appear below these settings.

| Command | What it does |
|---|---|
| `[p]trigger create` | Open a draft in a public editor thread. Saving it for the first time enables the trigger |
| `[p]trigger edit <reference>` | Edit the phrase, reply, channels or enabled state |
| `[p]trigger show <reference>` | Show a saved trigger |
| `[p]trigger list` | List trigger names, IDs, scopes and states |
| `[p]trigger delete <reference>` | Ask for confirmation before deleting a trigger |
| `[p]trigger status` | Show server settings and check bot access in the current channel |
| `[p]trigger cooldown` | Show both saved reply intervals in seconds, followed by the syntax for changing them |
| `[p]trigger cooldown <any_reply> <same_trigger>` | Set both intervals together, from 0 to 86400 seconds each. Zero disables that interval |
| `[p]trigger global-filter` | Show both server channel lists and the commands to change them |
| `[p]trigger global-filter whitelist` or `blacklist` | Show that list and its add and remove commands |

A reference is a trigger name or a numeric ID written as `id:42`. Only the moderator who opened an editor can change that draft.

For example, `[p]trigger cooldown 10 60` allows another trigger to reply after 10 seconds and the same trigger to repeat after 60 seconds. Each channel has its own timers.

Use `[p]trigger global-filter whitelist add <channel or ID>` to allow a channel or `[p]trigger global-filter whitelist remove <channel or ID>` to remove it. The same actions work under `blacklist`. A deleted channel retained on the server whitelist can be removed by its saved ID. Only one server list can have entries at a time.

Each trigger can also have its own channels. With an empty list, it applies throughout the server wherever the server filter and moderation allow replies. If Discord deletes the last channel on a trigger's own list, the trigger is disabled. A moderator can re-enable it in the editor.
