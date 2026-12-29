# NHBot privacy policy

Last updated: 28 December 2026

NHBot helps moderate the GregTech New Horizons Discord server and supports community activities and pull request reviews. This policy covers the NHCogs features enabled on the server.

**To request deletion**, use `!mydata forgetme` and follow the prompts, or email [gregtech.newhorizons@gmail.com](mailto:gregtech.newhorizons@gmail.com). Some records [require manual review](#your-choices-and-data-requests).

To find this policy again, send NHBot a direct message and choose **Privacy Policy** in the DM Menu, or use `!privacy` in the server or in a direct message.

## Data we use and why

Depending on the feature, records may include Discord user, server, channel, message and role IDs, usernames and timestamps.

| Feature | Data and purpose |
| --- | --- |
| Verification and roles | Account age, membership, roles and CAPTCHA results to verify new members, manage access and restore roles when members rejoin |
| Moderation and reports | Messages, attachments, reports, staff replies and notes, past names, warnings, restrictions and reasons for actions to investigate abuse, enforce rules and review appeals |
| Community activity | Message and emoji counts, role assignments, achievements and awards to provide statistics and rewards |
| Message reminders | Your Discord ID, server, channel, command and original message IDs, deadline and retry count to ping you in the same channel. Reminders do not store message content |
| Custom commands and character messages | Responses, character names and avatars, published text, revisions and contributor details to manage shared content |
| Review tickets | Linked GitHub account IDs and usernames, team memberships, organization invite requests, notification preferences, pull request details and assignments to coordinate access and reviews |
| Diagnostics | Error logs, request timings and relevant Discord IDs to investigate failures and recover interrupted work |

## Message content and moderation

NHBot checks server messages and attachments for scams and repeated spam, even when nobody mentions the bot or reports the message. Members cannot opt out of server moderation. When NHBot flags a message, it can save evidence, including attachment copies, for moderators to review in Discord.

NHBot compares image hashes with examples that moderators have marked as scams or false positives. NHCogs does not use Discord messages or attachments to train AI or machine learning models.

When audit logging is enabled, NHBot can log joins, departures, invite use, changes to voice connections, roles and profiles, edited or deleted messages, attachment names, command arguments and moderation actions. Audit logs show message edits, command arguments and staff reasons only in private channels. **Public logs can include the text of deleted public messages.**

The separate transparency channel can be public. Posts about sanctions can identify the member and moderator and include the duration and reason for the action.

## Discord status and activity

The `!userinfo` command can show a member's current status and activities, including a custom status, game, music or stream, in the channel where someone runs the command. The reply can remain on Discord. Review notification settings do not affect this command.

### Automatic review assignments

NHBot uses current Discord status to choose an eligible reviewer and set a response deadline. It only checks status for automatic assignments after checking the developer's linked GitHub account, review team, permissions and notification preferences. The active ticket stores the reviewer's ID, notification time and calculated deadline. NHBot uses status in memory without saving the status itself or a history of time online.

Automatic assignments are enabled by default. To stop NHBot using your status for future assignments, open `/developerprofile`, select **Ping Settings** and turn off **Automatic review assignments**, or choose **Clear Profile**. This does not erase existing ticket history. A notification already being sent may still arrive.

## Storage and access

NHBot stores records outside Discord on the host running the bot. Only administrators and authorized staff have access to files on that host. Staff access moderation tools and exports according to their permissions.

## Data sharing

NHCogs does not sell Discord data or send it to advertisers or data brokers.

- **Discord.** People with access to a channel or thread can see the messages, reports and files posted there. Developers can look up linked accounts and review teams through the developer dashboard. If you request an organization invite, NHBot sends the request to a private staff channel. Discord handles data on its platform under its [privacy policy](https://discord.com/privacy).
- **GitHub.** NHBot uses the GitHub API to look up accounts, team memberships and pull requests. Ticket actions can update labels, assignees and review requests on GitHub. For example, choosing **Assign** on a ticket adds your linked GitHub account as an assignee and can request your review. People with access to the pull request can see those changes.

## How long data stays

| Records | Retention |
| --- | --- |
| Spam checks, message cleanup and messages awaiting a scan | Up to 14 days for IDs, timestamps and comparison data. These records exclude message text and attachments |
| Pending audit posts | Until Discord delivery is confirmed or the record expires after 24 hours. Posts already delivered to Discord are separate copies |
| Message reminders | Until sent, skipped or retries end. Reminders can be set up to 365 days ahead. The automated deletion request also clears your pending reminders |
| Moderation history | No automatic expiry. Staff use these records to enforce restrictions, investigate repeated abuse and review appeals |
| Verification | NHBot keeps first joins observed live and completed group verification runs for 90 days. Verification outcomes and imported history have no automatic expiry. CAPTCHA images and answers last only for the active check |
| Case attachments and image references | Local case files are removed during resolution cleanup. Copies in Discord can remain. Separately saved scam and false-positive samples have no automatic expiry and remain until explicitly removed |
| Previous names | Up to 20 previous usernames and 20 global display names per user, plus up to 20 nicknames per user on each server |
| Activity and emoji statistics | Detailed message counts follow the server's configured period. Older summaries omit user IDs. Daily emoji counters last 30 days and channel totals remain until the bot leaves the server |
| Review tickets | Closing a ticket removes local ticket content, participants and notification history. Location IDs and retry details can remain until Discord cleanup succeeds. Completion logs can remain on Discord |
| Developer profiles | NHBot removes your profile and preferences when you clear the profile, request automated deletion or leave the server |
| Custom commands and published messages | Content and versions remain until removed through the feature or through manual review |
| Channel notices and reactions | Notice text and message IDs remain until cleared or the channel or server is removed. The bot prunes reaction alert IDs on startup and hourly once the post is 72 hours old. Pending repost checks keep the post and channel IDs, emoji, threshold and deadline until processed. Leaving the server clears these records and reaction settings |
| Diagnostics | The console log buffer lasts up to 24 hours. Outgoing request diagnostics last up to 14 days and exclude message content, tokens and user IDs. Exported copies are separate |

## Your choices and data requests

Use `!mydata 3rdparty` to read the installed extensions' data statements. You can request deletion with `!mydata forgetme` or contact us directly.

**What the automated request does**

- Removes detailed activity, saved roles, achievement history, previous names and optional account snapshots
- Removes your report messages and attachments from local report records and clears pending audit posts that identify you as the subject or actor
- Removes your developer profile, closes tickets you authored and removes your reviewer links from other tickets
- Deletes characters and avatars you created and removes your attribution from shared commands and published character messages

**What needs manual review**

You can ask us to delete records that the automated process leaves in place, including moderation history, reasons, evidence, verification records and image references. The bot also retains active restrictions, records needed to complete pending actions, report status, reply routing, rate limits and blocks. A deletion request does not lift a ban.

Shared content, earlier exports, backups and copies posted to Discord can remain after automated deletion. Deleting your profile does not remove you from GitHub teams. NHBot can still receive your GitHub ID and username when it updates team membership lists. Assignments and review requests already on GitHub can remain. New activity can create new records.

For corrections, questions or deletion of records left by the automated process, email [gregtech.newhorizons@gmail.com](mailto:gregtech.newhorizons@gmail.com). Include your Discord user ID and identify the records concerned. You can use this address even if you no longer have server access. Keep private evidence out of public channels.

We will post updates here with a revised date.
