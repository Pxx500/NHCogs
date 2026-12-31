# GitHub Tickets

GitHub Tickets publishes pull request review tickets in Discord and keeps them synchronized with a GitHub organization through a GitHub App using an optional webhook relay and polling (Search API, REST API, and Issue Timeline API with conditional requests). Developers can link their GitHub account, find people by GitHub review team or GitHub username, request a specific reviewer, or let the bot route tickets to eligible members of the PR's GitHub review teams over time.

`[p]` means your bot prefix. If your bot prefix is `!`, then `[p]githubtickets` is typed as `!githubtickets`.

## Installation

GitHub Tickets is loaded as part of the combined `NHCogs` extension.

When upgrading from a version without server selection, restart Red once after updating to clear any interactions still running under the previous version. On subsequent reloads, GitHubTickets finishes ongoing ticket changes, queued profile writes and deletion events before closing storage. It then retires previously registered buttons and restores controls only for the selected server.

If a reload interrupts a profile confirmation or ping settings form before the write starts, reopen the dashboard to submit the change.

The bot owner selects one approved server with `[p]nhcogs githubtickets here` in a private channel in that server, then reloads NHCogs. Run `[p]nhcogs githubtickets` to see the configured server or `[p]nhcogs githubtickets clear` and reload to disable the integration. The selection starts empty, including on upgrade. Changing the selection takes effect on reload and leaves each server's settings, profiles, tickets and queued work in place. Selecting a server again resumes its pending work, including overdue deadlines. Member departures, server removal and user data deletion still clear their local data.

Deleting a role also clears its participant and invite notification settings while the server is inactive. Deleting a ticket message, thread or channel on an inactive server cancels its pending ticket updates locally. Any remaining Discord and GitHub cleanup waits until that server is selected again. Updating the shared GitHub App credentials requeues failed writes, and only the active server can send them.

```ini
[p]load downloader
[p]repo add NHCogs https://github.com/Pxx500/NHCogs
[p]cog install NHCogs NHCogs
[p]load NHCogs
[p]nhcogs githubtickets here
[p]reload NHCogs
[p]slash sync
```

Run `[p]slash sync` again after an update that changes the application commands.

## GitHub App setup

GitHub Tickets requires a GitHub App installed on the target GitHub organization. All connections from the bot are outbound, so it needs no open port or reverse proxy. The cog works by polling alone, and an optional [webhook relay](#webhook-relay) delivers changes within seconds.

Configure the GitHub App with these permissions:

- **Pull requests**: Read & write (read PR metadata and reviews, request team and individual reviews, remove individual requests)
- **Issues**: Read & write (apply and remove the `Discord Ticket` label, add and remove assignees, read issue timelines)
- **Members**: Read-only (list organization teams and team members)
- **Webhooks**: Disabled, unless you use the [webhook relay](#webhook-relay)
- **Enable Device Flow**: Enabled (under **General → Identifying and authorizing users**, required for **Link GitHub** account verification in `/developerprofile`)

Then run `[p]githubtickets setupapp` as the bot owner and click **Configure GitHub App** to enter the **Organization**, **App ID**, **Installation ID**, and the full contents of the downloaded `.pem` private key inside an ephemeral Discord modal. The bot verifies the credentials against GitHub before saving them (no filesystem access required) and immediately starts syncing. You can also clear stored credentials from the same panel.

For self-hosted setups with filesystem access, the same configuration can alternatively be provided via Red's shared API tokens and a local private key file:

```ini
[p]set api githubtickets organization GTNewHorizons app_id <app_id> installation_id <installation_id>
```

Optionally include `client_id <client_id>` if your GitHub App uses a separate client ID as the JWT issuer (otherwise `app_id` is used), and place the PEM file at `<cog_data_path>/secrets/github-app.pem` with owner-only read permissions.

### Webhook relay

The relay is a small Cloudflare Worker in [`workers/github-relay`](../../workers/github-relay/README.md). GitHub sends webhooks to the Worker, and the bot receives them over a WebSocket that it opens itself. The Worker forwards only the repository name and pull request number and stores nothing. Follow its README to deploy the Worker and enable webhooks in the GitHub App, then connect the bot as the bot owner. Send the command in a DM because it contains a secret:

```ini
[p]set api githubrelay url <relay_url> token <bot_token>
```

`url` is the Worker origin, such as `https://github-relay.example.workers.dev`. The cog connects immediately, and `[p]githubtickets setupapp` shows whether the relay is connected. Remove the relay with `[p]set api remove githubrelay`.

## Permissions and initial setup

Every `[p]githubtickets` configuration command is guild-only and requires Manage Messages. `[p]githubtickets setupapp` additionally requires bot ownership. A member can use the profile and ticket application commands when they have one of the configured participant roles or Manage Messages. A person selected as the direct reviewer can claim or decline that ticket even when they are not otherwise a participant.

The bot needs these permissions in the ticket channel:

- View Channel
- Read Message History
- Send Messages
- Embed Links
- Create Public Threads
- Send Messages in Threads
- Manage Threads
- Manage Messages to remove ticket posts from a previous bot

Configure at least one participant role, the ticket channel, and the GitHub App credentials before normal use. Review teams are synchronized automatically from the configured parent team (`developers` by default).

```ini
[p]githubtickets role add @GTNH-Devs
[p]githubtickets role add @GTNH-Contributors
[p]githubtickets channel #github-tickets
[p]githubtickets team sync
[p]githubtickets team exclude Game Balance Leads
```

## Upgrade note

Upgrading from the earlier category-based schema (v1/v2) performs a clean one-time reset of legacy categories and active tickets while preserving existing developer profiles. Linked GitHub usernames are backfilled with numeric GitHub user IDs during team synchronization. Upgrading from schema v4 to v5 adds a `github_verified` flag defaulting to `0` so existing profiles continue working as unverified until their owners verify them with **Link GitHub**.

## Application commands

### Create a ticket

`/newticket`

Opens an ephemeral form for a pull request link, optional review teams, ping behavior, and an optional direct reviewer. Use a pull request link in the configured GitHub organization such as `https://github.com/GTNewHorizons/GT5-Unofficial/pull/123`.

The bot fetches the PR title, author, state, assignees, and currently requested GitHub review teams (for example teams assigned by `CODEOWNERS`) through the GitHub App before saving or publishing the ticket. Only open PRs ready for review in the configured organization qualify, including contributions from forks. Duplicate active tickets for the same pull request are rejected. For a draft, mark the PR ready for review on GitHub before using `/newticket`.

Teams selected in `/newticket` are merged with any active synced review teams already requested on the PR. Creating a ticket through `/newticket` also queues the `Discord Ticket` label and any newly selected team review requests on GitHub for two-way parity.

Automatic routing requires at least one matched review team (either already requested on the PR or picked in `/newticket`). Direct routing requires a selected reviewer.

The available ping behaviors are:

- No ping creates the ticket without scheduling reviewer pings
- Automatic waits for the volunteer window, then selects eligible reviewers from the ticket's review teams
- Direct then wait pings the selected reviewer immediately and does not fall back to automatic routing
- Direct then automatic pings the selected reviewer immediately, waits for the direct response time, then starts automatic routing

All eligible GitHub assignees join the ticket during initial sync. If nobody takes it, the bot can assign one eligible reviewer who previously submitted a review with comments, an approval or a request for changes. The first claim cancels remaining scheduled pings, including direct routing. Individual GitHub `requested_reviewers` on automatic tickets bypass the volunteer window to schedule a direct reviewer ping (falling back to automatic team routing if matched teams exist).

### See your tickets

`/mytickets`

Shows a private list of the server's active tickets that involve you, with the longest wait first. Available to participants. Each entry links to the pull request and the Discord ticket. Long lists are split into several messages.

- **Waiting for you**: tickets waiting for your review or re-review, unanswered individual GitHub requests, your own PRs where any assigned reviewer requested changes, and tickets waiting for your response to a ping
- **Waiting for others**: your other PRs and tickets where you approved or requested changes. Reviewers see their own status and wait time. Authors see the overall ticket status
- **Open in your teams**: tickets without a reviewer in your GitHub review teams, except your own and those you declined or unassigned yourself from

### Manage your developer profile

`/developerprofile` (or **Developer Profile** in the DM menu)

Opens an ephemeral dashboard (or a direct message dashboard when opened from the DM menu or an onboarding DM) showing the participant's current GitHub link status, synced review teams, and enabled ping notifications, where they can:

- **Link GitHub** (shown as **Verify GitHub** for an unverified link and **Change GitHub** for a verified link) to verify and link their GitHub account through GitHub App Device Flow (the bot shows a short one-time code and an **Open GitHub** link button, then binds the authenticated account's numeric GitHub user ID once approved on GitHub). Unverified links are shown as `(unverified)` until verified. When a user verifies ownership of a GitHub account that is currently linked to an unverified profile on the same server, the verified link automatically reclaims that GitHub account (removing the old profile if all its pings are enabled, or clearing only its GitHub fields otherwise, and clearing pending invite requests for that account). Verified links cannot be reclaimed. If an invite channel is configured and the verified account is not yet a member of the configured GitHub organization, the bot offers an optional ephemeral button to request an organization invite from moderators
- **Link without verification** to link a personal GitHub account by username without authorizing the GitHub App. The bot confirms that the account exists and marks the link as `(unverified)`. An account already linked to another profile on the server cannot be linked this way, and its owner can claim it later by verifying it. Tickets, review teams and pings work the same for both kinds of link, while features that act on proven account ownership require a verified one. The button is disabled while the profile has a verified link
- **Ping Settings** to customize ping notifications (multi-select for automatic review assignments, PR approvals and change requests, PR review comments, and author pushes on claimed PRs, which also covers repeated review requests on any ticket) without altering the linked GitHub account. All four are enabled by default, and choices made before linking an account are kept
- View their synced GitHub review teams
- **Browse Teams** to browse synced review teams and their linked Discord members
- **Find by GitHub username** to find Discord members by GitHub username using flexible matching (handles `@` prefixes, GitHub profile URLs, prefix/substring matches, and close typos)
- **Clear Profile** to remove their profile after confirmation (saving an empty profile removes its stored row)

Participants who message the bot in DMs receive a **Developer Profile** button in the shared DM menu (alongside **Report** when reports are active). Active report drafts still take precedence over the menu. The dashboard uses only the selected server. Every DM dashboard action re-checks live server membership and participant eligibility.

### View another developer profile

`Apps → Developer Profile`

The user context menu shows the selected member's linked GitHub username and synced review teams in an ephemeral response. It does not show presence or automatic ping consent.

## Prefix command overviews

`[p]githubtickets`

The bare root group shows current configuration and its direct command categories. It does not dump deeper commands into the root overview.

In a channel visible to `@everyone`, configuration values are not read. The overview shows only safe command syntax and explains that current values are available in a private moderator channel. All overview output disables mentions.

| Command | Description |
|---|---|
| `[p]githubtickets` | Show configuration and direct command categories |
| `[p]githubtickets setupapp` | Configure or clear the GitHub App connection (bot owner only) |
| `[p]githubtickets rebuild` | Confirm replacement of active tickets posted by a previous bot |
| `[p]githubtickets channel [channel\|clear]` | Show, set, or clear the ticket channel |
| `[p]githubtickets invite` | Show organization invite-request configuration and commands |
| `[p]githubtickets role` | Show participant-role configuration and commands |
| `[p]githubtickets onboardingdm` | Show whether onboarding DMs are enabled |
| `[p]githubtickets onboardingdm <on\|off>` | Enable or disable onboarding DMs when members receive a participant role |
| `[p]githubtickets team` | Show GitHub review-team sync configuration and commands |
| `[p]githubtickets maxpings <count>` | Set the maximum number of automatic pings per ticket |
| `[p]githubtickets timing` | Show routing timing configuration and commands |
| `[p]githubtickets profile` | Show developer-profile maintenance commands |

## Ticket channel

| Command | Description |
|---|---|
| `[p]githubtickets channel [channel\|clear]` | Show, set, or clear the text channel where tickets are published |

## Organization invite requests

| Command | Description |
|---|---|
| `[p]githubtickets invite` | Show organization invite-request configuration and commands |
| `[p]githubtickets invite channel [channel\|clear]` | Show, set, or clear the private text channel for organization invite requests |
| `[p]githubtickets invite ping [role\|member\|clear]` | Show, set, or clear an optional role or member to ping on organization invite requests |

The invite channel must be a text channel hidden from `@everyone`. When configured, participants who link a GitHub account that is not yet a member of the configured GitHub organization receive an ephemeral prompt with a **Request organization invite** button. Nothing is posted to moderators unless the participant explicitly clicks the button. Invite ping defaults to unset (no ping), and duplicate requests for the same Discord member and GitHub account are blocked.

## Rebuild after switching bots

Keep the existing `GitHubTickets/githubtickets.sqlite` database and stop the former bot. Run `[p]githubtickets rebuild` in any server channel where you have Manage Messages. Only you can confirm with **Rebuild tickets** while you still have that permission. Everyone who can see the command can see the prompt and the resulting ticket counts.

The bot checks active records in this server's configured ticket channel. It skips posts by the current bot, posts by humans, tickets that changed location and pending ping deliveries. It cannot reconstruct tickets missing from the database.

Each replacement gets new controls and an empty thread. The bot preserves the author, assignment, review teams, exclusions, ping history and schedule without repeating notifications. Once the new IDs are saved, it permanently deletes the old thread, all replies and the old post. Failed deletions are retried. Do not clear the channel first. Deleting a tracked message or thread closes the ticket.

## Participant roles

| Command | Description |
|---|---|
| `[p]githubtickets role add <role>` | Allow a role to create tickets and use participant actions |
| `[p]githubtickets role remove <role>` | Remove a configured participant role |

Members with Manage Messages always count as participants. Losing a participant role does not cancel an existing assignment, but it prevents new participant-only actions unless the member is the ticket's direct target.

## Onboarding DMs

| Command | Description |
|---|---|
| `[p]githubtickets onboardingdm` | Show whether onboarding DMs are enabled |
| `[p]githubtickets onboardingdm <on\|off>` | Enable or disable onboarding DMs sent when a member gains a participant role |

Onboarding DMs are disabled by default. When enabled, any non-bot member without a verified GitHub account who receives their first configured participant role receives a DM with the Developer Profile dashboard so they can link their GitHub account and choose ping notifications right away. Closed DMs are ignored silently.

When enabling onboarding DMs while existing unverified participants are present, the bot prompts the invoking moderator to confirm a one-time backfill send or skip it. Only the invoking moderator with Manage Messages can confirm, and only one backfill can run per server at a time. When finished, the prompt updates with counts of sent, DM-closed, skipped, and failed deliveries.

## GitHub review teams

| Command | Description |
|---|---|
| `[p]githubtickets team` | Show GitHub review-team sync configuration and commands |
| `[p]githubtickets team parent [slug]` | Show or set the parent GitHub team slug whose leaf sub-teams are synced |
| `[p]githubtickets team sync` | Immediately sync review teams and members from GitHub |
| `[p]githubtickets team exclude <team>` | Exclude a synced team from `/newticket` and automatic routing |
| `[p]githubtickets team include <team>` | Re-include a previously excluded review team |

The bot reconciles GitHub teams and their members once every 24 hours and on demand via `[p]githubtickets team sync`. Only leaf descendant teams strictly underneath the configured parent team (default `developers`) are synced, so the parent team itself and intermediate container teams (such as `Mod Specific Review`) are skipped while leaf teams (such as `ASM / Mixins Review`, `Rendering Review`, `AE2 Review`, `Botania Review`, `NEI Review`, `Thaumcraft Review`) become available for ticket routing.

Teams are tracked by numeric GitHub team ID, so renaming a team on GitHub preserves its exclusion setting and active ticket links. Excluded teams stay hidden from `/newticket` and automatic routing across syncs until re-included with `[p]githubtickets team include <team>`.

## Ping limit and timing

| Command | Description |
|---|---|
| `[p]githubtickets maxpings <count>` | Set the maximum number of automatic pings per ticket |
| `[p]githubtickets timing` | Show all routing timing values and commands |
| `[p]githubtickets timing protection <duration>` | Set the automatic-ping protection period after ticket activity |
| `[p]githubtickets timing volunteer <duration>` | Set the initial period where anyone can claim before automatic routing |
| `[p]githubtickets timing online <duration>` | Set the response time after pinging an Online reviewer |
| `[p]githubtickets timing idle <duration>` | Set the response time after pinging an Idle reviewer |
| `[p]githubtickets timing donotdisturb <duration>` | Set the response time after pinging a Do Not Disturb reviewer |
| `[p]githubtickets timing offline <duration>` | Set the response time after pinging an Offline reviewer |
| `[p]githubtickets timing direct <duration>` | Set the response time for a direct reviewer |

Durations accept a nonnegative integer with an optional `s`, `m`, or `h` suffix. A value without a suffix is interpreted as seconds. The ping limit covers only automatic pings. Direct pings, from `/newticket` or a review requested on GitHub, are always sent and do not count toward it. Setting it to `0` disables automatic pings without closing existing tickets.

Defaults:

- Maximum automatic pings: `3`
- Protection period: `10` seconds
- Initial volunteer window: `2` hours
- Online response time: `2` hours
- Idle response time: `4` hours
- Do Not Disturb response time: `6` hours
- Offline response time: `24` hours
- Direct response time: `24` hours

Automatic routing waits for a complete member cache and access to member and presence data. It prefers Online members, then Idle, Do Not Disturb, and Offline members. It considers only cached server members with a participant role or Manage Messages, a stored profile with a linked GitHub account, automatic pings enabled, and membership in at least one of the ticket's active review teams. The ticket author (matched by Discord ID or GitHub account) is never selected as an automatic reviewer. If no eligible reviewer belongs to any of the ticket's teams, the ticket remains open without an automatic ping. A reviewer who declined, unassigned, timed out, or was already pinged cannot be selected again for the same ticket. When the automatic ping limit is exhausted, the ticket remains open for a manual claim.

Automatic routing reads a member's presence only after checking that automatic pings are enabled in their profile (the default), team match, permissions, and ticket exclusions. Disabling automatic pings or clearing the profile prevents new automatic selections using presence. Unsent queued automatic notifications are checked again before sending and cancelled or routed to another eligible reviewer. A notification whose sending is already underway may still complete. Current presence is used briefly to choose a reviewer and calculate the response deadline. Raw presence tiers are not saved in pending reservations or ping history. Before a fresh send, the target's eligibility and current status are checked again. Previously sent pings are recovered without another status read or duplicate send.

Active tickets retain reviewer IDs, notification times, and deadlines needed for routing. These deadlines derive from status, even though the raw status is not retained. The Discord client's current Gateway cache remains in memory. Changing the profile stops future routing by this feature and does not erase active ticket history.

## Administrative profile maintenance

| Command | Description |
|---|---|
| `[p]githubtickets profile clear <user_id>` | Clear one member's stored developer profile |
| `[p]githubtickets profile pings` | Show all automatic ping report commands |
| `[p]githubtickets profile pings summary` | Show total profiles and enabled/disabled counts with percentages |
| `[p]githubtickets profile pings enabled` | List developer profiles with automatic pings enabled |
| `[p]githubtickets profile pings disabled` | List developer profiles with automatic pings disabled |
| `[p]githubtickets profile github` | Show all GitHub verification report commands |
| `[p]githubtickets profile github summary` | Show total participants and verified/unverified counts with percentages |
| `[p]githubtickets profile github verified` | List participants with a verified GitHub account |
| `[p]githubtickets profile github unverified` | List participants without a verified GitHub account |

The `profile clear` command accepts a user mention or a digits-only Discord user ID. Participants clear their own profile from the `/developerprofile` dashboard. Leaving the server removes the member's profile, but does not rewrite or remove their existing ticket history.

The `profile pings` group shows a command overview without running a report. The three report commands require Manage Messages and a channel hidden from `@everyone`. Public channels are rejected before profiles are read.

Ping reports include every stored developer profile on the current server, even if the owner no longer has a participant role. People without profiles are excluded from percentages. An empty server report shows zero counts and `0.0%` for both preferences. These values describe the profile's automatic ping preference, not Discord notification settings or current eligibility for ticket routing.

The `profile github` group shows a command overview without running a report. Its three report commands require Manage Messages and a private channel hidden from `@everyone`. Public channels are rejected before member lists or profiles are read.

GitHub verification reports cover all non-bot server members who hold at least one configured participant role, including participants without a stored profile. Verified participants have both a linked GitHub username and a verified flag. Unverified participants are broken down in the summary into unverified links and participants who have not linked a GitHub account yet. If no participant roles are configured, reports show zero counts (`0.0%`) or `No users found`. If the server member list is not fully loaded yet, the command reports that status instead of showing incomplete counts.

Lists are sorted alphabetically by Discord username and show the member mention, Discord username, and optional GitHub username (marked `(unverified)` for unverified links). Ping report profiles missing from the member cache remain listed with `Discord username unavailable`. Long lists are sent as numbered message pages. Reports suppress all mentions, so listing someone does not ping them.

## Ticket controls and two-way GitHub sync

Open tickets show **Assign** and **Decline**. Claimed tickets show **Assign** and **Unassign**. Several people can take the same ticket. **Assigned** shows each person's review status and how long it has lasted. **Review requested** lists eligible linked people individually requested on GitHub, with the time of the request. They move to **Assigned** when they take the ticket or submit a review with comments, an approval or a request for changes. Withdrawing the request removes it without assigning the reviewer.

The first matching row determines the ticket color. Unanswered requests do not affect it.

| Status | Condition | Color |
|---|---|---|
| Needs reviewer | Nobody is assigned | Yellow |
| Changes requested | Any assigned reviewer requested changes | Red |
| Re-review requested | An assigned reviewer was asked to review again, even after approval | Blue |
| Approved | At least one assigned reviewer approved, even if others are waiting | Green |
| Waiting for review | All assigned reviewers are waiting or their reviews were dismissed | Blue |

A ticket also shows **Has conflicts** while GitHub reports that the PR cannot be merged because of conflicts. GitHub sends no webhook when another merged PR causes them, so this can take until the next poll.

New commits do not change the status. **Changes requested** and **Approved** show when the bot last noticed new commits, except merges of the base branch. Review comments do not change the status either.

- A participant, a member with Manage Messages, or the selected direct reviewer can assign themselves or decline an open ticket. They can still assign themselves after someone else takes it
- **Unassign** removes you from either group. If you have Manage Messages and are in neither group, it removes the only assignee or asks you privately to choose one of several assignees
- Review requests and review progress stay with the linked GitHub account. Clearing or changing the link removes the old request. An assignment stays on Discord. Reconnecting the same account checks for reviews submitted while disconnected. Unassign cancels pending assignment and request writes and leaves an unrelated GitHub account alone. If you claimed before linking, your first link supplies your review history
- Automatic routing stops at the first assignment and resumes only when the last assigned person leaves
- Closing, merging, converting to draft, or removing the `Discord Ticket` label on GitHub removes the Discord ticket automatically, and moderators can also delete the ticket message or thread directly on Discord
- Declining excludes that member from future pings for the same ticket. Unassigning does the same until someone requests their review again on GitHub
- Ticket activity postpones only automatic pings by the configured protection period

### Outbound sync (Discord to GitHub)

All GitHub writes go through a durable SQLite outbox with automatic retry and backoff:

- Creating a ticket via `/newticket` adds the `Discord Ticket` label and requests any selected review teams not already requested on the PR
- **Assign** adds the linked account as a PR assignee and requests an individual review. At delivery time, the bot checks GitHub for an existing request and any submitted review, including comments, to avoid sending a duplicate request or asking for a re-review. Its own request does not trigger a Discord ping. If GitHub cannot request the person, the assignment stays
- **Unassign** removes the linked account from PR assignees and withdraws its review request. **Decline** also withdraws the review request
- Deleting the ticket message, thread or channel on Discord removes the affected tickets and queues removal of the `Discord Ticket` label from each PR

### Inbound sync (GitHub to Discord)

With a connected [webhook relay](#webhook-relay), the cog checks a pull request about 1 second after GitHub reports a change and again after 30 seconds. Discovery and active ticket sync then run every 5 minutes to recover missed events, and changes made only on Discord, such as linking a GitHub account after a review was requested, can take that long to apply. The cog polls immediately when the relay connects, again after 30 seconds, and retries incomplete polls after 30 seconds. While the relay is disconnected, it uses the intervals below.

The cog polls GitHub and respects rate-limit headers, using conditional requests (`ETag` / `If-None-Match`) for PR state and Issue Timeline checks:

- **Labeled PR discovery (every 30 seconds)**: searches open non-draft PRs with the `Discord Ticket` label in the organization and creates a Discord ticket automatically (using `Automatic` routing when matched review teams exist, direct reviewer pings when linked individual GitHub `requested_reviewers` are present, or no automatic pings otherwise). Requesting a team or user review without the `Discord Ticket` label does not create a ticket. Adding the label again after the bot removed it creates a new ticket on the next poll, while outdated GitHub responses from before the removal are ignored.
- **Active ticket sync (every 30 seconds)**: checks each active ticket's PR snapshot and issue timeline.
  - Closing, merging, converting to draft, or removing the `Discord Ticket` label closes and removes the Discord ticket
  - Title changes and requested review team changes update the Discord ticket message
  - Individual GitHub `requested_reviewers` on open tickets schedule direct reviewer pings in the ticket thread for linked eligible participants (respecting `No ping`, `Direct then wait`, active/pending pings, and previous pings or exclusions, and falling back to automatic team routing if matched review teams exist)
  - Each eligible linked GitHub assignee joins the ticket. Removing one on GitHub removes only that person from **Assigned** and cancels any queued review request for them. Submitting a review with comments, an approval or a request for changes assigns the reviewer on both services if the ticket is open or the reviewer has an active individual request when they submit. A regular PR conversation comment does not count as a review. Removing an assignee overrides earlier reviews, including within the same poll. A qualifying review after removal can claim the ticket again. GitHub timeline order breaks ties within a second
  - The bot checks reviews from before ticket creation once, when establishing the timeline baseline. Current assignees and newer reviews take priority. For historical reviews the bot skips dismissed reviews, reviewers who declined on Discord and truncated timelines. It does not backfill tickets that already had a baseline before the upgrade
  - Approvals, change requests and review comments ping the linked PR author in the thread. The bot skips bots and self-reviews and combines multiple new reviews from the same person in one poll
  - New commits or force-pushes send one thread message mentioning all assigned reviewers who enabled author push notifications. The bot skips the initial baseline, people who just joined, bot force-pushes and the person who force-pushed. Merging the base branch sends a message only if GitHub confirms that it resolved known conflicts
  - A re-review request made after assignment pings only that reviewer and replaces their push or conflict notification for the same change. Re-review requests use the author push preference. Failed notifications retry independently
  - Assigning a linked, eligible participant on GitHub pings them, unless they assigned themselves. Requesting a review from someone already assigned pings them too. An assignment and a request found in the same poll send one ping
  - A new individual review request on a claimed ticket pings the requested reviewer even though someone else holds the ticket. It counts as their ping for the ticket, so routing does not ping them again if the ticket opens up
  - A new individual review request for someone the bot already pinged on the ticket pings them again with the same re-review message and preference. It does not schedule another routing ping or restart the response deadline
  - When one of these events cannot ping its recipient, the bot still posts the message, names their GitHub account and adds the reason: `(unknown Discord user)` when the account is not linked or `(pings disabled)` when they turned off that notification. Nothing is posted about reviews of PRs opened by bots, or about pushes when none of the assigned reviewers have developer profiles. Group messages list reasons only when nobody can be pinged. If a group exceeds Discord’s message or mention limit, the message counts the remaining reviewers and pings only the people shown
  - A new individual review request that pings nobody is posted once as `Review requested from <account>` with the reason. Besides an unlinked account, the reason can be missing access to tickets, pings disabled for the ticket, or the member having opened, declined or left the ticket with **Unassign** after the request. Requests that already existed when the ticket was created are included. Reviewers waiting for their turn to be pinged are not reported, even if someone else claims the ticket first
- **Team reconciliation (every 24 hours)**: refreshes leaf sub-teams and team memberships under the configured parent team and backfills GitHub user IDs and renamed logins on stored profiles

After bot downtime, the poller silently catches up with current GitHub state and reconciles active tickets, logging normally and alerting the maintainer only on real operational errors.

### Cleanup and data handling

Manual and automatic completion immediately remove the local PR content, participant attribution, routing, ping history, exclusions, and ticket-team links. Developer profiles, linked GitHub accounts, and notification preferences remain. Deleting the Discord message and thread then removes the remaining technical cleanup record. If Discord cleanup fails, only location IDs and retry metadata remain in the finishing record for a later attempt.

Deleting the ticket message, thread or channel clears pending GitHub changes and sync history for each affected ticket. The bot queues removal of the `Discord Ticket` label on GitHub. It uses saved Discord IDs for normal updates and does not fetch messages merely to check whether they still exist.

Profile dashboards opened in servers and public profile lookups are ephemeral, while dashboards opened from the DM menu or an onboarding DM remain in the DM conversation. Moderator ping reports are sent to the private channel where the command was invoked. Messages about skipped pings in ticket threads show everyone who can view the thread that the named GitHub account is not linked, has that notification disabled, or declined or was unassigned from the ticket. The ticket channel is the other normal non-ephemeral surface created by this cog.

Technical failures are sent to the shared maintainer destination configured with `!nhcogs errors`. GitHubTickets keeps its ticket state, synced teams, outbox, and retry schedules in its own SQLite database. User-facing interaction failures contain a short generic message.
