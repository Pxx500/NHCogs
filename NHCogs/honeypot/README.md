# Honeypot

Detect scam messages, review evidence, intercept animated images, monitor young accounts, and apply moderator-selected punishments. Maintained by Pxx500, originally based on AAA3A's Honeypot.

## Setup

Honeypot loads through the combined `NHCogs` extension. Requires Red 3.5.23+ and Python 3.10+. Downloader installs dependencies, including Pillow and the AVIF plugin.

```text
[p]load downloader
[p]repo add NHCogs https://github.com/Pxx500/NHCogs
[p]cog install NHCogs NHCogs
[p]load NHCogs
```

Start with a private review destination and run `doctor` before enabling enforcement:

```text
[p]honeypot channels honeypot create
[p]honeypot channels review #automod-filter
[p]honeypot honeypot action review
[p]honeypot honeypot toggle true
[p]honeypot doctor
```

The bot needs View Channel, Send Messages, Embed Links, and Manage Messages where it detects or deletes messages. Review requires Read Message History, Attach Files, Create Public Threads, Send Messages in Threads, and Manage Threads. Enable Ban Members, Kick Members, Manage Roles, or Manage Channels only for features that use them. Keep the bot's role above punishment roles and targets.

Honeypot's kicks, bans, role mutes and kick-avoidance warnings use NHModeration. Activate NHModeration's case store for the server before enabling these actions. Configure the shared mute role with `[p]nhmod mute role` to enable manual and GIF detector mutes. The temporary review containment role set with `[p]honeypot punishment mute_role` is separate. Run `[p]honeypot doctor` to check availability and role configuration.

A role that the bot assigns can only be chosen by someone whose highest role is above it. The server owner and bot owners can choose any role the bot can assign.

Manual punishments still require private evidence to be saved before the source message is deleted or the punishment is applied. When the automated kick-avoidance warning option is enabled, a confirmed departure before the kick records a zero-point warning instead of a successful kick. JoinWatch stores the resulting NHModeration case number on its incident.

Enable the privileged Server Members and Message Content intents. Configure technical error reporting through the shared `[p]nhcogs errors` commands in the [shared README](../README.md).

## Command reference

- `[p]` means your bot's prefix. All Honeypot text commands and the `Moderation` message menu require Manage Messages and a server context
- `<argument>` is required, `[argument]` is optional. In `[true|false]`, choose one value or omit it. Most optional configuration arguments show the current value when omitted
- `[confirm]` means the optional literal word `confirm`, not a boolean. For example, `[p]honeypot debug imagescan cleanup_events confirm` deletes event files. Omitting `confirm` only previews the cleanup
- Use `clear` to unset a channel or role destination where supported
- Bare `[p]honeypot` shows direct categories. Nested groups show descendant commands and full syntax, with current configuration only when `@everyone` cannot view the channel. The `gifdetector message` group instead shows or sets its warning text

### Main detection

Groups: `[p]honeypot honeypot`, `[p]honeypot honeypot roles`, `[p]honeypot honeypot keywords`, `[p]honeypot honeypot keywords attachments`, `[p]honeypot spam`, `[p]honeypot purge`

| Command | What it does |
|---|---|
| `[p]honeypot honeypot toggle [true\|false]` | Main message-detection switch |
| `[p]honeypot honeypot action [kick\|ban\|review\|none]` | Suspicious-message action: kick, ban, review, none |
| `[p]honeypot honeypot fallback_action [review\|kick\|ban\|none]` | Fallback action: review, kick, ban, none |
| `[p]honeypot honeypot dry_run [true\|false]` | Suppress punitive effects, not evidence capture or deletion |
| `[p]honeypot honeypot whitelist_mode [bypass\|review\|fallback\|none]` | Trusted-role handling: bypass, review, fallback, none |
| `[p]honeypot honeypot automated_kick_fail_warn [true\|false]` | Warn when an automated kick target has left |
| `[p]honeypot honeypot roles add <role>` | Trust a role |
| `[p]honeypot honeypot roles remove <role>` | Remove a trusted role |
| `[p]honeypot honeypot roles list` | List trusted roles |
| `[p]honeypot honeypot keywords add <keyword>` | Add a scam phrase |
| `[p]honeypot honeypot keywords remove <keyword>` | Remove a scam phrase |
| `[p]honeypot honeypot keywords list` | List scam phrases |
| `[p]honeypot honeypot keywords reset` | Restore default phrases |
| `[p]honeypot honeypot keywords attachments add <pattern>` | Add a case-insensitive pattern for the whole filename, including its extension |
| `[p]honeypot honeypot keywords attachments remove <pattern>` | Remove a pattern by its text, ignoring case |
| `[p]honeypot honeypot keywords attachments list` | List active filename patterns |
| `[p]honeypot honeypot keywords attachments reset` | Clear all custom filename patterns |
| `[p]honeypot spam toggle [true\|false]` | Detect repeats across channels |
| `[p]honeypot spam action [review\|kick\|ban\|none]` | Spam action: review, kick, ban, none |
| `[p]honeypot spam window [seconds]` | Matching window, 3–60 seconds |
| `[p]honeypot spam channels [count]` | Required distinct channels, 2–10 |
| `[p]honeypot purge backward [seconds]` | Backward deletion window, 60–3600 seconds |
| `[p]honeypot purge forward [seconds]` | Forward window, 0–300 seconds. Zero disables it |

Detection combines account age, scam phrases, attachment counts and filenames, and enabled image matching. Spam detection requires matching messages with attachments or scam phrases. The main switch does not control JoinWatch, bait roles, or GIF interception.

The bare `[p]honeypot honeypot keywords attachments` group shows active patterns in private channels and lists the commands. Add up to 10 patterns of 1 to 80 printable characters each. Surrounding whitespace is trimmed. Matching ignores case and covers the entire filename, including its extension. Only `*` (zero or more characters) and `?` (one character) are special. For example, `*.exe` matches `Setup.EXE`, and `scam?.png` matches `scam1.png` but misses `scam12.png`. At least two distinct attachments in a message must match, even if they match different patterns.

The list starts empty. Previously stored regular expressions remain in `attachment_patterns` and are inactive. No command converts or deletes them. Add any desired replacements manually. The built-in check for two or more generic names such as `image.png`, `image (2).jpg` and `123.png` runs independently, including after `reset`.

Firstpost detection and its commands have been retired. Existing firstpost configuration keys are pruned on load. Historical cases, pending case operations, and aggregate statistics remain intact. The old `firstpost_seen.sqlite` file and claim table are left untouched, but the detector no longer reads or writes them. An attachment-heavy first message no longer triggers firstpost, and enabled image scanning can evaluate it when no remaining detector has already selected an action.

### Channels

Groups: `[p]honeypot channels`, `[p]honeypot channels honeypot`, `[p]honeypot channels gif-detector`

Destinations are independent. Module-specific setters update the same settings as these central commands. Honeypot sources and GIF scopes are separate lists, not output destinations.

| Command | What it does |
|---|---|
| `[p]honeypot channels review [channel\|clear]` | Review destination |
| `[p]honeypot channels daily-stats [channel\|clear]` | Public daily summaries |
| `[p]honeypot channels manual-evidence [channel\|clear]` | Private manual evidence |
| `[p]honeypot channels joinwatch [channel\|clear]` | JoinWatch alerts |
| `[p]honeypot channels captcha [channel\|clear]` | CAPTCHA panel and verification invitations |
| `[p]honeypot channels captcha-log [channel\|clear]` | Private CAPTCHA audit destination |
| `[p]honeypot channels bait-role [channel\|clear]` | Bait-role notifications |
| `[p]honeypot channels gif-debug [channel\|clear]` | GIF diagnostics |
| `[p]honeypot channels honeypot create` | Create a trap channel |
| `[p]honeypot channels honeypot add <channel>` | Add a trap channel |
| `[p]honeypot channels honeypot remove <channel>` | Remove a trap channel |
| `[p]honeypot channels honeypot list` | List trap channels |
| `[p]honeypot channels gif-detector add [channel]` | Monitor a channel, defaulting to the current channel |
| `[p]honeypot channels gif-detector remove [channel]` | Stop monitoring a channel, defaulting to the current channel |
| `[p]honeypot channels gif-detector list` | List GIF scopes |

### Image detection

Groups: `[p]honeypot imagescan`, `[p]honeypot imagescan detector`

| Command | What it does |
|---|---|
| `[p]honeypot imagescan add` | Learn images from the message you reply to |
| `[p]honeypot imagescan remove <identifier>` | Remove a sample and its file. If the file remains locked after removal, Honeypot retries deletion on its next load |
| `[p]honeypot imagescan dropfile <identifier>` | Remove its file, keep matching hashes |
| `[p]honeypot imagescan rebuild` | Rebuild detector thresholds |
| `[p]honeypot imagescan status` | Show samples, settings, and timing |
| `[p]honeypot imagescan detector toggle [true\|false]` | Enable image enforcement |
| `[p]honeypot imagescan detector action [none\|review\|kick\|ban]` | Match action: none, review, kick, ban |
| `[p]honeypot imagescan detector threshold [threshold]` | Maximum hash difference, 0–100 |

Image scanning only reads JPEG, PNG, WebP, GIF and BMP content. It skips files over 25 MB, images over 20 megapixels and JPEGs with more than 100 scans. Other detectors still check the message. Skipped or unreadable images cannot be added as samples. Select Ignore for the indicated image before retrying a bulk review. If a review, import, addition or removal would make true and false positives overlap, the detector keeps its previous samples. Within a case, conflicting image classifications are rejected before saving. Choose the same classification for similar images or select Ignore. If a review conflicts with the active detector, its evidence stays available for retry. If the detector already has overlapping samples, remove conflicts one at a time. Matching resumes once the classes are separate.

### Review and manual punishment

Groups: `[p]honeypot review`, `[p]honeypot evidence`, `[p]honeypot punishment`, `[p]honeypot punishment role-nt`

| Command | What it does |
|---|---|
| `[p]honeypot review toggle [true\|false]` | Route detections to review |
| `[p]honeypot review channel [channel\|clear]` | Review destination |
| `[p]honeypot review kick_fail_warn [false\|true\|manual]` | When the reviewed kick target has left, `false` skips the warning, `true` records a zero-point warning and `manual` asks the moderator privately. Independent of `automated_kick_fail_warn` |
| `[p]honeypot punishment mute_role [role\|clear]` | Temporary review containment role. It must be below your highest role |
| `[p]honeypot evidence status` | Show manual evidence settings |
| `[p]honeypot evidence channel [channel\|clear]` | Private evidence destination |
| `[p]honeypot punishment role-nt add <role> <channel> [channels...]` | Assign source channels to a Role n't. The role must be below your highest role |
| `[p]honeypot punishment role-nt remove-channel <role> <channel> [channels...]` | Remove source channels from a Role n't |
| `[p]honeypot punishment role-nt notification <role> [channel]` | Show or set its notification destination |
| `[p]honeypot punishment role-nt notification-clear <role>` | Restore source-channel notifications |
| `[p]honeypot punishment role-nt remove <role>` | Remove a configured Role n't |
| `[p]honeypot punishment role-nt list` | List Role n't punishments |

Detected messages and attachments appear in a case summary and its timeline thread. Failed downloads are marked missing instead of blocking the case. Use Ban, Kick, Ignore, and image-review buttons to resolve it. Pending cases expire after 24 hours. Case state and pending operations survive restarts.

Right-click a message and choose **Apps → Moderation** to open a private panel for that message. Use it to save evidence or select mute, kick, ban, and configured Role n't roles. Punishments start unselected. Ban and kick exclude all other punishments. Mute and multiple Role n't roles can be combined. Mute durations use `30m`, `2h`, `3d`, or `1w`, up to 28 days. A private audit is always created before source deletion, even with evidence saving disabled. If the message is already gone when you confirm, the punishment still applies and the audit shows `Already deleted`. Each message accepts one punishment attempt. If saving the audit or deleting the message fails, you can try again. Public notifications do not disclose whether evidence was saved.

### JoinWatch and bait roles

Groups: `[p]honeypot joinwatch`, `[p]honeypot joinwatch alert`, `[p]honeypot joinwatch autorole`, `[p]honeypot joinwatch autorole randomize`, `[p]honeypot joinwatch groups`, `[p]honeypot joinwatch history`, `[p]honeypot bait_role`

| Command | What it does |
|---|---|
| `[p]honeypot joinwatch toggle [true\|false]` | Monitor young accounts joining |
| `[p]honeypot joinwatch alert toggle [true\|false]` | Enable alerts independently of role assignment |
| `[p]honeypot joinwatch channel [channel\|clear]` | Alert destination |
| `[p]honeypot joinwatch max_age [hours]` | Account-age limit, 1–1000000 hours |
| `[p]honeypot joinwatch autorole toggle [true\|false]` | Enable temporary role assignment |
| `[p]honeypot joinwatch autorole role [role\|clear]` | Temporary role. It must be below your highest role |
| `[p]honeypot joinwatch autorole timer [minutes]` | Time until escalation, 1–10080 minutes |
| `[p]honeypot joinwatch autorole action [none\|kick\|ban]` | Timer action: none, kick, ban |
| `[p]honeypot joinwatch bantimers` | Privately list timers, active CAPTCHA tests and untimed role holders |
| `[p]honeypot joinwatch captcha <true\|false>` | Enable or disable CAPTCHA admission for new age-based entries, preserving existing auto-role protection |
| `[p]honeypot joinwatch groups toggle <true\|false>` | Enable or disable group detection for future joins |
| `[p]honeypot joinwatch groups criteria <minimum_accounts> <join_window_minutes> <creation_distance_hours>` | Preview the current-member impact and confirm future-join criteria |
| `[p]honeypot joinwatch history rebuild` | Backfill missing JoinWatch observations from current non-bot members. Preserves existing history and skips missing dates. A rejoin supplies the current membership date. Members who already left cannot be recovered this way. Run a fresh wave preview afterwards |
| `[p]honeypot joinwatch history import` | Import one attached normalized first-join history JSON without role changes |
| `[p]honeypot joinwatch raidthreshold [accounts]` | Show or set the number of matching accounts needed to start a raid (default 5) |
| `[p]honeypot joinwatch raidwindow [minutes]` | Show or set the raid first-join window (1–1440 minutes, default 120) |
| `[p]honeypot joinwatch raid [true\|false]` | Show raid status, arm automatic verification, or stop new enrollments |
| `[p]honeypot joinwatch wave <minimum_accounts> <join_window_minutes> <creation_distance_hours>` | Preview a saved historical wave and explicitly confirm its execution |
| `[p]honeypot joinwatch autorole randomize toggle [true\|false]` | Delay role assignment |
| `[p]honeypot joinwatch autorole randomize min_time [minutes]` | Minimum delay, 1–10080 minutes |
| `[p]honeypot joinwatch autorole randomize max_time [minutes]` | Maximum delay, 1–10080 minutes |
| `[p]honeypot bait_role toggle [true\|false]` | Enable the bait-role trap |
| `[p]honeypot bait_role role [role\|clear]` | Bait role |
| `[p]honeypot bait_role action [kick\|ban]` | Trap action: kick, ban |
| `[p]honeypot bait_role channel [channel\|clear]` | Notification destination |

JoinWatch measures account age, not time on the server. Its deadline is set when the account is enrolled, before any delayed role assignment. Removing the role clears the timer. Changing the duration recalculates active deadlines and can trigger overdue punishments. `bantimers` shows manually assigned roles without creating timers, using the local member cache and warning when it is incomplete.

When Redbot restarts after more than 12 hours offline, unfinished JoinWatch entries from before startup get at least 24 hours before escalation. OperationalSupport records bot activity every minute and on clean shutdown, even while Honeypot is unloaded. The first startup without a previous record and restarts after 12 hours or less grant no new extension and send no new restart notice. If a long outage already qualified a case for protection, a second restart still lets JoinWatch finish applying that minimum once the Verify panel is ready. Reloading Honeypot in the same process does not reset deadlines or repeat the notice. A deadline later than this minimum is preserved. If any restored entry uses CAPTCHA, timer processing waits until its role, channel access, permissions, and saved Verify panel are ready. The new deadlines must be saved before timers can run. Missing CAPTCHA configuration or failed writes keep that guild's timers blocked and retried each minute. The 24 hours start when these startup checks succeed. A member leaving before a scheduled role assignment does not shorten the protected deadline. Entries created after startup keep their normal deadlines. Existing role assignments, original enrollment dates, question progress, and used attempts stay intact. Completed checks and pending releases are not reopened.

The startup minimum survives later changes to `autorole timer`. A delayed first role assignment recovered from startup also gets the full configured normal period from its actual application, without shortening the startup minimum. Ordinary new enrollments and rejoins retain their existing timing rules. When JoinWatch applies the startup minimum, it posts one summary to the private CAPTCHA log if available.

NHModeration automatically hides new channels from the JoinWatch role except for CAPTCHA and manual exceptions. Review exceptions before running `[p]nhmod shadowban sync` to include existing channels for this role. Use [Shadowban isolation](../nhmoderation/README.md#shadowban-isolation) to review exceptions and check for conflicting permissions. Keep a dedicated JoinWatch role separate from all mute and voice ban roles.

The bait role triggers punishment when assigned. Use a dedicated role, never a review mute, JoinWatch role, or sticky role. Protected moderators, administrators, bot owners, and targets outside the bot's role hierarchy are exempt from automated role enforcement.

### Automatic raid verification

Run `[p]honeypot joinwatch raid true` in a private moderator channel to arm raid verification. Run `[p]honeypot joinwatch raid` to see its status. The raid starts when first-time arrivals in one matching group reach the raid threshold (default 5). Raid matches use their own first-join window (default 120 minutes) and the configured group creation-distance rule. The ordinary group rule uses its own count and first-join window. JoinWatch covers arrivals starting 10 minutes before the first account in the triggering group and posts `# JoinWatch Raid Detected` in the configured private CAPTCHA log. When the raid expires or a moderator disarms it during a raid, the bot posts `# JoinWatch Raid Ended`. While the raid is active, a first-time arrival matching the group minimum within the raid window extends the single server-wide deadline to 15 minutes after that arrival, even if a different group triggered the flag. Ordinary arrivals and rejoins are included without extending the deadline. Raid detection also works when ordinary group-only enrollment is off.

On startup, JoinWatch silently clears raid deadlines that have already passed. A raid with time remaining keeps its deadline. At raid start, JoinWatch recovers missing first joins in the covered interval from its live join history. A member who left before verification can be queued again on rejoin. Pending admissions survive restarts. A separate worker delivers raid log notices in order and retries failed sends. Protected, verified and bot accounts are skipped. A new raid check uses the JoinWatch timer and bans on expiry. Existing checks retain their deadlines and penalties. Turning raid mode off clears outstanding admissions while active checks continue. Previously skipped accounts outside the lookback need a historical wave.

### CAPTCHA and historical waves

Group: `[p]honeypot captcha`. Its bare invocation shows command syntax and, in a private moderator channel, the configured channel, log, panel, and existing JoinWatch role. There is no separate CAPTCHA role or role setter.

| Command | What it does |
|---|---|
| `[p]honeypot captcha channel [channel\|clear]` | Set the ordinary text channel for Verify and verification invitations |
| `[p]honeypot captcha logchannel [channel\|clear]` | Set a private moderator audit destination |
| `[p]honeypot captcha panel` | Explicitly publish or refresh one persistent Verify panel |
| `[p]captcha <user ID or mention> [more users...]` | Require verification for one or more current members from any server channel where the moderator has Manage Messages. The bot pings each newly enrolled member in the CAPTCHA channel and deletes that invitation after 25 seconds. The configured JoinWatch timer sets the verification deadline. Passing lifts the restriction from this check. Expiry triggers a ban even if the automatic JoinWatch action is kick or none. Existing checks and verified members are skipped. The target must be able to access the verification channel |
| `[p]honeypot captcha test <member> [count] [--TURBO-HELL-MODE] [--no-shadowban]` | Require a positive number of two-question rounds (default 1). Use `--no-shadowban` for practice, optionally with [Hell Mode puzzles](captcha_hell/README.md) |
| `[p]honeypot captcha status <member>` | Privately inspect an account's active check and deadline |
| `[p]honeypot captcha resolve <user ID or mention> <reason>` | End a test early or resolve a real check in a private moderator channel. Works after the member has left. Record the moderator and reason and keep any independent restriction |

New CAPTCHA and group sources are off after installation. Installation doesn't publish a panel, import history, start a wave, or change the account-age limit. Tests and the panel work without enabling automatic enrollment. Configure the role through `[p]honeypot joinwatch autorole role`, the CAPTCHA channel and private log, then publish the panel. `doctor` checks the configured role, channel access, bot permissions, and panel. Run controlled account tests before wider activation. Daily statistics use the existing destination without another enable switch.

When JoinWatch applies a role that requires CAPTCHA, it pings the member in the CAPTCHA channel and shows the verification deadline. The invitation disappears after 25 seconds. Delayed assignments wait until the role is applied. Restoring a role after a rejoin sends a fresh invitation for the existing check. A live group match also sends an invitation if it enables CAPTCHA on an existing restriction. Repeated matches, test checks and roles assigned by hand in Discord don't send invitations. If a ping fails, the bot records the issue and the check stays active.

The participant uses Verify without Manage Messages. An active JoinWatch timer grants access, including timers created before CAPTCHA was added, not merely possession of the role. New timers are activated after successful role application. Pending role assignments don't grant access to CAPTCHA. Each attempt has two independently generated shape-counting questions, displayed as lossless WebP images in embeds, and six numbered answers per question. The second question replaces the same private reply. Each question and retry button stays active for 20 minutes. If the buttons expire, use Verify again to resume the current question. Reopening a question does not extend the JoinWatch deadline or reset attempts. Once verification lifts the restriction, the private task is deleted without a separate success message. Errors and remaining restrictions stay visible. An incorrect answer ends the full attempt. One more attempt starts both questions again. After two failed attempts in a real check, the bot marks the existing moderator log entry as failed. The participant must DM a moderator. The restriction and its existing deadline stay in effect. No Help button or automatic attempt reset is provided. Infrastructure failures don't consume attempts.

If a manual role assignment was interrupted, use `[p]honeypot captcha status <member>` and `[p]honeypot captcha resolve <user ID or mention> <reason>` in a moderator channel. Resolve checks the member's current roles. When ownership is unclear, review the restriction before removing it. Once the interrupted check is cleared, repeating `[p]captcha` starts a fresh deadline.

For example, `[p]honeypot captcha test @Member 999` requires 999 full rounds. There is no configured upper limit. Each round has two attempts. Passing a round opens the next one in the same private reply. Completed rounds survive a restart. Use `[p]honeypot captcha status @Member` to see progress. Role-based tests, including Hell Mode, expire 24 hours after they start. Neither a restart nor a change to the JoinWatch timer extends a test. On startup, an older test without a recorded start gets 24 hours from that first startup. The bot checks for expired tests at startup and every minute, removes the test restriction and closes the active record without a kick, ban or verification credit. The moderator log and verification history retain the outcome. Removing the assigned JoinWatch role or leaving the server ends the entire test immediately. Departures missed while the bot was offline are cleaned up at startup. If another restriction also requires that role, use `[p]honeypot captcha resolve @Member Test over` to end only the check.

The test command doesn't override a real timer, lift independent punishments, add public statistics, or enable automatic bans. Repeating the command during an active test keeps its progress, mode and original count. Passing the last round or using both attempts in any round ends a role-based test. The bot edits the original CAPTCHA log entry with the result, the failed round if applicable and the role status. It removes the test role unless a separate restriction still requires it. If removal fails, the member can retry it with **Check again**. A failed test never counts as verification. A finished test can be repeated with new questions. Restarts preserve attempts. The 24-hour startup minimum applies only to real checks after more than 12 hours offline. Rejoins preserve the current deadline. A pending role release resumes after a restart even if the member has since become protected. `joinwatch captcha false` disables admission of new age-based entries to CAPTCHA, not existing JoinWatch role assignment or its ban timer. Previously admitted participants can still complete their checks. `joinwatch autorole toggle` controls age-based role protection. `joinwatch groups toggle` controls new group detection independently.

Use `[p]honeypot captcha test @Member 2 --no-shadowban` to offer practice without assigning a role. Both flags can appear in either order after the optional count. Protected members always get practice. Only the selected member can use the Try CAPTCHA button in the command channel. Only the participant sees the practice result. Practice sends no CAPTCHA log entry and cannot satisfy an existing JoinWatch check. Practice uses the same questions, two-step answers, and two attempts, but never changes roles, timers, or statistics. It can be repeated with the command. Practice buttons expire after 20 minutes of inactivity and aren't restored after a restart. Bots can't participate.

CAPTCHA updates the existing private JoinWatch alert instead of posting each event separately. If there is no alert, the JoinWatch publisher creates one in the configured CAPTCHA log channel. Its message reference survives reloads with the incident. Verify panels are rebound on cog reload, and active question/retry buttons use the current cog.

Bot logs under `red.Honeypot.captcha` record interaction arrival age, acknowledgement time, and reply upload time at INFO level. Failures include tracebacks. These diagnostics stay out of Discord messages and don't include answers or interaction tokens. A successful upload doesn't confirm that the participant's client has displayed the image.

New wave invitations include the member mentions, a short verification prompt, and Verify. They are scheduled for deletion after 25 seconds, leaving the permanent panel and member timers unchanged. The next batch's questions prepare during the 10-second pause between batches, without consuming another cooldown. Old invitations aren't cleaned up. Pending invitation deletions don't survive a full bot restart.

`Extra party guests` counts historical-wave enrollments minus confirmed rollbacks, on the original enrollment day. Passing CAPTCHA doesn't subtract an enrollment. On upgrade, retained wave records also correct previous rollbacks, without changing roles or timers. This corrects stored totals and future previews or reports, not messages already published on Discord.

An explicit `joinwatch captcha true` also admits existing valid JoinWatch timers, including entries created while CAPTCHA was off. It reports the admitted count and prepares questions in the bounded background queue. Role assignments, deadlines, already used attempts, and existing question progress stay unchanged. Repeating `true` doesn't reset checks. Startup restoration alone doesn't adopt unknown old timers.

Group criteria support 2–100000 distinct accounts, a 1–1440 minute join window, and a 1–8760 hour creation-distance window. They compare creation dates against each triggering account, not a chain of similarities. A rejoin doesn't add another participant. Absent and banned historical participants still count toward the original cohort. Only current, eligible, unprotected members receive restrictions.

Every eligible matching group member can be admitted, including during bursts. Missing CAPTCHA configuration also stops new group-only restrictions, including their delayed first application, without cancelling already-applied restrictions or age-based protection.

Criteria changes show the previous and proposed values, data completeness, current matches, already handled accounts, exclusions, and new eligible accounts. Confirm and Cancel belong to the moderator who opened the preview, with Manage Messages checked again at the click. Either action updates the original preview with its final state and removes the buttons without another private reply. Expired or stale previews cannot change settings. Confirming criteria changes future joins only, not historical members.

`wave` is a leaf command. It saves a fixed candidate list, sends a private candidate attachment, and offers Start wave with the new-account count. Start rechecks eligibility and never grows the saved list. The private progress message shows Pause while running and Resume while paused, next to Rollback. After completion it shows Rollback and Mark finished. Successful controls update that message without an extra private status reply. Errors and rollback confirmation still get private replies. Mark finished permanently closes the controls without changing roles, timers, or CAPTCHA access. Pause stops new role assignments and invitations, not existing ban deadlines or participants' ability to pass. Restart pauses unfinished waves and refreshes the controls. If Discord reports a deleted control message, JoinWatch forgets its channel and message IDs and stops retrying the edit. The wave state, member restrictions and timers stay unchanged. Resume invalidates any pending rollback confirmation. Preview the rollback again to include new enrollments. Rollback needs a second confirmation and settles only that wave's own reasons and timers, keeping independent moderation restrictions. Invitations name at most five newly restricted members with at least 10 seconds between batches and use the same Verify handler. Account processing and Discord requests can extend the interval. Uncertain sends are never silently repeated. When a role request fails, Resume checks the member directly with Discord. It skips an unapplied restriction and retires only that wave incident’s pending assignment. A conflicting role or incident keeps the wave paused and the reply identifies the member.

History imports accept version 1 JSON, at most 20 MiB per file and 200000 observations in total. Top-level fields are `version`, `guild_id`, `source`, `generated_at`, `range_start`, `range_end`, `complete`, and `observations`. Each observation contains `user_id` and `first_joined_at`. IDs are Discord IDs as decimal strings. Dates are UTC ISO timestamps. The source range must contain the observed first joins and end no later than generation. Imported rows preserve the earliest observed first join, including absent or banned participants. Import is idempotent and doesn't infer historical first joins from a member's current rejoin date. Keep these history files private.

### GIF detector

Groups: `[p]honeypot gifdetector`, `[p]honeypot gifdetector channel`, `[p]honeypot gifdetector debug`, `[p]honeypot gifdetector message [text]`

| Command | What it does |
|---|---|
| `[p]honeypot gifdetector toggle <true\|false>` | Enable GIF interception |
| `[p]honeypot gifdetector animation <true\|false>` | Enable the ICBM animation |
| `[p]honeypot gifdetector retention [seconds]` | GIF visibility, 0–60 seconds. Default: 5 |
| `[p]honeypot gifdetector threshold [count]` | GIFs before a mute, 2–20. Default: 3 |
| `[p]honeypot gifdetector window [seconds]` | Burst window, 5–3600 seconds. Default: 60 |
| `[p]honeypot gifdetector muteduration [seconds]` | Mute duration, 60–604800 seconds. Default: 3600 |
| `[p]honeypot gifdetector channel add [channel]` | Monitor a channel, defaulting to the current channel |
| `[p]honeypot gifdetector channel remove [channel]` | Stop monitoring a channel, defaulting to the current channel |
| `[p]honeypot gifdetector channel list` | List monitored channels |
| `[p]honeypot gifdetector debug toggle <true\|false>` | Enable one diagnostic record per completed interception |
| `[p]honeypot gifdetector debug channel [channel\|clear]` | Diagnostic destination |
| `[p]honeypot gifdetector message [text]` | Show or set the static warning |
| `[p]honeypot gifdetector message set <text>` | Explicit warning setter, hidden from normal help |
| `[p]honeypot gifdetector message reset` | Restore `No gifs!` |

Monitors configured channels and their threads. Recognizes GIF uploads and links, Discord GIF embeds, supported Tenor/Giphy transcodes, and verified animated WebP, PNG/APNG, and AVIF images. Ordinary MP4 files are allowed. Bots, webhooks, and protected moderators are ignored. Historical message edits older than 30 days are ignored.

Only one animation runs per server. Other interceptions use the static warning and the same retention. Zero retention deletes the source immediately. Animated impact deletes the source and leaves an explosion for three seconds. Static warnings last at least five seconds and never disappear before the source. Burst counters reset on reload. NHModeration applies GIF mutes using the configured server mute role. A failed mute ends the attempt.

### Statistics and configuration

Groups: `[p]honeypot stats`, `[p]honeypot config`

| Command | What it does |
|---|---|
| `[p]honeypot stats show` | Show aggregate server statistics |
| `[p]honeypot stats preview` | Preview this server's current UTC-day statistics in the invocation channel, including zero fields, without changing counters or publication state |
| `[p]honeypot stats channel [channel\|clear]` | Daily summary destination |
| `[p]honeypot modstats` | Moderator counters and current workload |
| `[p]honeypot doctor` | Privately check configuration, permissions, and runtime health |
| `[p]honeypot config all` | Compact configuration summary |
| `[p]honeypot config honeypot` | Main detection settings |
| `[p]honeypot config channel` | Destinations and scopes |
| `[p]honeypot config punishment` | Punishment settings |
| `[p]honeypot config purge` | Purge windows |
| `[p]honeypot config imagescan` | Image detector settings |
| `[p]honeypot config spam` | Spam settings |
| `[p]honeypot config review` | Review settings |
| `[p]honeypot config roles` | Trusted roles |
| `[p]honeypot config keywords` | Keyword and filename-pattern counts |
| `[p]honeypot config joinwatch` | JoinWatch settings and timers |
| `[p]honeypot config bait_role` | Bait-role settings |
| `[p]honeypot config stats` | Stored counters and current case workload |

Daily summaries are published at 00:05 UTC for the completed UTC day. They contain detections, automated bans, manual bans, JoinWatch shadowbans, and JoinWatch bans. Only completed effects count, not failed actions, dry runs, or retries. Historical totals are not backfilled into dated statistics. Clearing the destination disables publication.

Historical wave enrollments add `Extra party guests` with the configured `boubs_ultra` emoji only on days with a positive count. This counts unique accounts actually restricted by an approved wave, not bans, previews, pings, tests, or already enrolled members. Ordinary JoinWatch entries remain in their existing line. `stats preview` uses the same renderer with real counters for the current UTC day, not the previous completed day. It also shows normally hidden zero-count fields, including `Extra party guests: 0`, without inventing sample values. It can be posted publicly by a moderator and never changes the counters or publication schedule.

### Maintenance

Groups: `[p]honeypot debug`, `[p]honeypot debug imagescan`

| Command | What it does |
|---|---|
| `[p]honeypot debug imagescan dump` | Export image-review events, sample files, and dates in a private moderator channel |
| `[p]honeypot debug imagescan importtpzip` | Import TP images from attached ZIPs or a reply. Across all ZIPs, the command checks the first 1,000 image entries and reserves up to 250 MiB of unpacked data, counting duplicates and failed reads. Images that exceed either batch limit are reported separately. Files over 25 MiB unpacked or stored with a method other than Store or Deflate count as failed |
| `[p]honeypot debug imagescan cleanup_events [confirm]` | Preview event-file cleanup. Supply literal `confirm` to delete, leaving samples intact |
| `[p]honeypot debug resetstats` | Reset stored Honeypot counters |

## Stored data

Settings and counters are per server. Cases, operations, first-observed senders, and the message registry use local SQLite storage. The registry retains observed message IDs, dates, author IDs, pin state, and optional spam fingerprints for 14 days, without content or attachments. Purge uses observed IDs, not history scans. The [NHModeration cleanup commands](../nhmoderation/README.md#cleanup) use the same registry.

Captured case files are temporary. Selected TP and FP reference samples are retained separately until explicitly removed. The reference dataset has no automatic expiry and is not included in case or user-data deletion. Ordinary Red user requests, including strict-user mode, remove optional account and activity snapshots while retaining necessary moderation cases, evidence, restrictions, IDs, and pending actions. Explicit owner or deleted-account requests retain the stronger deletion path. Guild removal follows the existing registry, case, evidence, and JoinWatch cleanup. Unavailable Discord deletions remain queued for retry. Developers declare channel routing in [channel_routing.py](channel_routing.py).

When Message Content is unavailable, enabled detection queues only the IDs and retry state
of received guild messages in SQLite for up to 14 days. The worker fetches those known IDs
after access returns. It does not scan channel history. Incomplete attachment processing
remains pending before source deletion, without spending a failure retry. Missing events
or messages deleted before recovery cannot be reconstructed.

Image-review exports contain SQLite, JSONL, and files scoped to the requested server.
They include a consistent database snapshot, including committed WAL data, without
records or files from other servers. Only sample files referenced by the snapshot are
included. Creating an export does not remove reference samples.

JoinWatch keeps active incident and attempt metadata and verification outcomes in `joinwatch_live_state` in the case SQLite store, one row per account and kind (`verified`, `pending_role`, or `pending_assignment`). On cog load, any residual legacy JoinWatch maps still present in guild Config are imported one-way without overwriting existing SQLite rows, verified, and cleared from Config before unknown-key pruning runs. User-data deletion erases live SQLite rows and moderator references across guilds, including retained guilds outside the bot's current guild cache.

Auxiliary first-observed joins and frozen wave execution state use the same case SQLite store, outside the configuration read by message detectors. First-observed joins are one row per account. Current challenge images and answers are retained only with their active check, not in audit logs or evidence archives. Live first-join observations and settled waves are retained for 90 days. Imported history remains explicitly retained for historical analysis. User-data deletion removes the corresponding observations, results, and wave references. Leaving a guild clears pending JoinWatch work and verification history so rejoining doesn't revive stale enforcement.

JoinWatch also retains enrollment context and factual outcomes in the case SQLite store after active timers and waves are removed. This includes account metadata, available activity totals from NHMisc, source and wave ID, attempt events, and completion, rollback or timer punishment. Existing active timers are adopted as partial history without changing their deadlines. Missing activity is unknown, not zero. No CAPTCHA answers, session tokens or images enter this archive. Retained verification history has no automatic expiry and follows Red user-data deletion and guild removal.

With NHModeration loaded, moderators can use `[p]nhmod history export` in a private moderator channel to export these records together with observed bans, retained detection context and first joins. See [NHModeration](../nhmoderation/README.md#private-history-export). A solved CAPTCHA isn't proof of a human account, and a ban isn't a confirmed scam label. Compare completed cohorts with their pending counts, and exclude tests and rollbacks from enforcement results.
