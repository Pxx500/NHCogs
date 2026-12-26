# Message triggers

Moderators with server-wide Manage Messages can configure automatic replies to words and phrases. `[p]` is the active Redbot prefix.

Run `[p]trigger` to see how many triggers are enabled or disabled, the active server filter and its channel count, and both cooldowns in seconds. An empty server filter shows `off`. A cooldown of `0 s (off)` allows replies without waiting for that interval. The available commands appear below these settings.

| Command | What it does |
|---|---|
| `[p]trigger create` | Open a draft in a thread on the command message. Saving it for the first time enables the trigger |
| `[p]trigger edit <reference>` | Edit the phrase, reply, channels or enabled state |
| `[p]trigger show <reference>` | Show a saved trigger |
| `[p]trigger list` | List trigger names, IDs, scopes and states |
| `[p]trigger delete <reference>` | Ask for confirmation before deleting a trigger |
| `[p]trigger status` | Show server settings and check bot access in the current channel |
| `[p]trigger cooldown` | Show both saved reply intervals in seconds, followed by the syntax for changing them |
| `[p]trigger cooldown <any_reply> <same_trigger>` | Set both intervals together, from 0 to 86400 seconds each. Zero disables that interval |
| `[p]trigger global-filter` | Show both server channel lists and the commands to change them |
| `[p]trigger global-filter whitelist` or `blacklist` | Show that list and its add and remove commands |

A reference is a trigger name or a numeric ID written as `id:42`.

Run `create` and `edit` in a server text channel, including a public one. The bot opens a public thread on the command message. Anyone who can see the channel can see the thread. Only the moderator who opened it can use the controls while they have Manage Messages. Use **View draft** for a private preview. Give the bot Create Public Threads, Send Messages in Threads and Manage Threads in the editor channel.

Use the editor controls to change the draft and select Save or Cancel. Cancel discards the draft and immediately deletes the thread. After 30 minutes of inactivity the bot discards the draft and locks and archives the thread. Save requires a private moderation log where the bot can send messages and attach files. Before saving, the bot records the moderator and the complete before-and-after settings there. Large records use numbered parts. Keep the moderation log channel to retain the edit history. If delivery fails, the draft stays open for retry. Once the bot confirms the saved revision in the log, it deletes the editor thread. If confirmation or deletion fails, it shows the outcome and attempts to lock and archive the thread.

For example, `[p]trigger cooldown 10 60` allows another trigger to reply after 10 seconds and the same trigger to repeat after 60 seconds. Each channel has its own timers.

Use `[p]trigger global-filter whitelist add <channel or ID>` to allow a channel or `[p]trigger global-filter whitelist remove <channel or ID>` to remove it. The same actions work under `blacklist`. A deleted channel retained on the server whitelist can be removed by its saved ID. Only one server list can have entries at a time.

Each trigger can also have its own channels. With an empty list, it applies throughout the server wherever the server filter and moderation allow replies. If Discord deletes the last channel on a trigger's own list, the trigger stays restricted to that channel ID and is disabled. You can still edit its reply. To re-enable it, use **Clear channels** and select replacement channels, or leave the list empty to allow server-wide replies. Use **Change state** and save.
