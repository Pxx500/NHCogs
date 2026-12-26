# Offline Discord delivery replay

Run the Honeypot punishment modal and NHModeration member-update listener against an isolated Red instance. The replay uses temporary Red configuration, real SQLite files and a loopback HTTP server. Requests from discord.py and the interaction webhook adapter use the same local connector. Every member, role, message and token is synthetic.

From the repository root, with Python 3.11 in a virtual environment:

~~~sh
python -m pip install 'Red-DiscordBot==3.5.24' 'discord.py==2.7.1' 'emoji>=2,<3' Pillow matplotlib
export PYTHONPATH=.
python tools/discord-delivery-replay/replay.py quiet
python tools/discord-delivery-replay/replay.py burst --burst-size 75 --observer
~~~

Each invocation runs one scenario in a fresh process. The JSON result includes delays in milliseconds from modal submission, HTTP attempts by method, server-side audit identities and the number of accepted posts for which the bot received no confirmation. The timeline timestamps request arrival at the loopback server and when its response was ready. The completion marker follows the moderator follow-up. NHModeration publishes the case independently after recording the ban. The replay waits for the publication receipt separately. The optional observer instruments bot-token REST and checks its attempt count against the server. Interaction callbacks and follow-ups are counted separately from the observer. The two restart cases recreate the audit consumer in the same process, retaining the server's deduplication state.

| Scenario | What it exercises |
| --- | --- |
| quiet | One manual punishment with no competing audit |
| burst | Two waves of member role updates. Start the punishment while the first wave drains and the next wave enters |
| route-limit | One 100 ms HTTP 429 on the audit channel |
| global-limit | One 100 ms global HTTP 429 on a bot-token audit send |
| slow-modlog | One 100 ms HTTP 429 when NHModeration publishes the moderation case after the ban |
| disk-full | SQLite reaches its real file size limit while a moderator submits a ban. Check one rejected edit, no partial audit post and a successful ban and confirmation |
| channel-made-public | Make a private edit destination public after intake. The queued edit must disappear without a POST and the moderator workflow must still finish |
| failed-evidence | The evidence destination returns 403. The replay requires zero source deletions and zero bans |
| role-sequences | Replay a tier replacement and three grants in separate windows. Check both posts, the order of role additions and removals, actor and private reason |
| public-role-sequences | Repeat the same changes with a public destination. Check both posts preserve the actor and omit the private reason |
| join-and-roles | A new member joins and receives three roles. Check one accepted post with the member shown once and all four actions in order |
| restart-unsent | Reconstruct the audit consumer with its saved database after intake and before its first send |
| restart-inflight | Unload after server acceptance, before acknowledgement. Start a new consumer, drop the outstanding reply and require recovery with the original nonce and message ID |
| lost-response | Accept the first audit message and close its connection before returning its ID. Model same-nonce deduplication for the immediate retry |

Set `--burst-size 75` for 150 role updates. Use the same size, environment and observer setting on both revisions. Check each trace separately. The output shows transport attempts and real handler work with synthetic service times. A single run does not estimate a production latency percentile.

Use `--require-confirmation` to fail a run that drains its queue with an unconfirmed send. At the baseline revision `eb04474`, a real TCP disconnect after message creation triggers this failure in `lost-response`. The server's accepted-message count, the serialized nonce and the reported operational error distinguish an unconfirmed send from a successful retry.

See [Discord request scheduling](../../NHCogs/discord-scheduling.md) for the scheduler API, examples and [operations by cog](../../NHCogs/discord-scheduling.md#operations-by-cog).

The replay compares these operations with repository revision `eb04474`, which used a dedicated one-second role queue. The [historical operation inventory](https://github.com/Pxx500/NHCogs/blob/39a75f2f28c9ad1547dd3ee1c6505e32d5d1c9a6/tools/discord-delivery-replay/inventory.md) records the call sites at that revision.

Run `python tools/discord-delivery-replay/recovery.py` to exercise the durable publisher separately. The loopback server accepts the first post and closes its connection before returning a response. A fresh publisher discovers the pending part in SQLite and resends it with the original nonce. The replay checks both HTTP attempts, the single accepted message and the empty queue. It also restarts after the safe retry window, confirms that a later message proceeds while the ambiguous one is held, and expires the held payload at 24 hours.

## Foreground latency

Run `python tools/discord-delivery-replay/foreground_trials.py /path/to/empty/output` on an idle host. Each trial runs a real discord.py ban and a separate bot-token channel reply through loopback. The baseline enters the client directly. The other arm gives the same operation to the shared scheduler. Both arms use the same audit publisher, SQLite store, request spacing and response delays. This comparison measures the added foreground cost; compare the punishment replay at the pinned baseline and treatment commits for end-to-end effects.

The runner alternates arm order between trials and starts a fresh process for each combination. It varies empty and parked queues, active delivery, concurrent ban and reply, new SQLite writes, scoped and global limits, restart into a backlog, a staff reply sharing the audit channel, and simultaneous maintenance and audit work, with DiscordTraffic enabled and disabled. A known global wait is included in completion latency. The HTTP-entry clock stops at entry into the client before any time it spends waiting for Discord. It measures the real operation preparation and scheduler overhead together. Each JSON capture includes raw samples, CPU time, event-loop lag and server request counts. The observer must report traced coverage, and the HTTP-entry clock includes its work before the client receives each request. The comparison pairs submission indices that were eligible in both arms. It prints the per-trial change in the 99th percentile for each priority, the median change across trials and sample counts. The command fails if any matched trial adds at least one millisecond.

Use `--compare-only` to recheck captured data. For a single case, run `python tools/discord-delivery-replay/foreground.py global-limit --observer` and add `--direct` for the other arm. These local runs use synthetic delays and do not estimate Discord production latency.

To measure the complete moderator workflow, run `python tools/discord-delivery-replay/moderation_trials.py --busy --observer`. Each submission uses a different synthetic member so it exercises a new ban. The real modal saves private evidence, deletes the source, records the ban in NHModeration and replies to the moderator. The JSON includes elapsed milliseconds from invoking the modal to each stage of every submission. Omit `--busy` to remove competing role changes; omit `--observer` to remove traffic instrumentation. To measure the original implementation, run the **same script by absolute path** with `--baseline` from the baseline checkout with `PYTHONPATH=.`. Keep the dependency versions, sample count and observer setting fixed and alternate checkout order.

### Historical measurements before the NHModeration cutover

On the synthetic two-wave workload, 150 role changes produced 150 audit posts and 150 audit lookups at the baseline. An integrated replay produced 53 posts and 53 lookups, with each member accounted for exactly once. Counting the modal, evidence and moderator reply gives 155 versus 58 total POST attempts. A lost audit response or channel-specific rate limit added one retry without creating another accepted post. The two observed role examples produced two posts; a join followed by three role grants produced one. Counts apply to these fixtures and routing settings.

Run `python tools/discord-delivery-replay/foreground.py shared-route --observer` to place the staff reply and the audit post in the same channel. The server rate-limits the audit post. The check verifies the ban reaches a different route before the staff reply is sent.

On the local test host, the largest added 99th-percentile time from eligible submission to entering the Discord client was 0.081 ms for bans and 0.064 ms for bot-token replies. This used 120 fresh processes, alternating direct and scheduled foreground calls over ten workloads, with DiscordTraffic on and off. The paired comparisons covered 7,674 eligible bans and 7,424 replies per arm.

The full modal benchmark ran 128 actual submissions per process. Both revisions open the Honeypot message registry and case-store connections at startup and close them on unload, as the cog does. Each number below is the median of three trial p99s, in milliseconds from submitting the modal to the actual HTTP request seen by the local server. The values in each cell are baseline / new.

| Competing traffic | DiscordTraffic | Ban request | Moderator confirmation |
| --- | --- | ---: | ---: |
| Quiet | off | 5.2 / 5.7 | 35.3 / 35.2 |
| 150 role changes | off | 6.6 / 5.9 | 41.2 / 40.3 |
| Quiet | on | 5.7 / 5.6 | 35.8 / 55.6 |
| 150 role changes | on | 7.0 / 6.4 | 42.2 / 38.2 |

The new queue spreads audit delivery over a longer interval. During that interval the moderator can still ban a member, but the full confirmation also waits for Red to publish its moderation case and for evidence updates. Without traffic observation, median confirmation p95 during the role workload was 32.9 ms at baseline and 36.8 ms with the new queue. With traffic observation on a quiet server, each of the three runs recorded a higher confirmation p99. These measurements use synthetic network delays and real SQLite writes on one host. The foreground admission budget passed; the end-to-end comparison does not imply a general improvement in confirmation times.

Five fresh alternating pairs rechecked the quiet case with DiscordTraffic enabled, again with 128 modals per process. Baseline confirmation p99 ranged from 34.5 to 44.0 ms (median 39.8 ms). The new implementation ranged from 35.5 to 64.9 ms (median 48.2 ms). This exceeds the measured baseline spread; end-to-end rollout verification remains open even though the foreground admission budget passed.

A separate diagnostic varied the scheduler between adjacent bans in the same process, in random order. Across two disk-backed runs the median confirmation changed by +0.082 ms and −0.026 ms. Even on the old version, the p99 time Red spent waiting for file synchronization varied from 8.4 to 22.8 ms between runs. With temporary data in RAM, both versions confirmed bans in about 22–23 ms at p99. Before deployment, repeat the quiet, observer-enabled comparison on an isolated test instance with storage comparable to the bot host and retain the disk-backed results.

## Upgrade and rollback

The offline `python tools/discord-delivery-replay/admission.py` rehearsal loads the NHCogs suite into Red and unloads DiscordTraffic or NHModeration first. It checks queued cancellation, in-flight completion across extension replacement and restoration of the HTTP client. A local server returns bucket headers to discord.py with observation enabled and disabled, then verifies that another channel sends while the exhausted channel waits. A second scenario cancels an audit lookup during a global 429 and checks that discord.py completes its retry and a ban reaches the server.

Use one audit publisher per server. Steps 1–3 cover the one-time maintenance window for switching from the previous one-second role queue. Routine reloads of the ten-second queue resume pending posts automatically. `[p]` means the bot’s current prefix.

1. Record the installed revision, enabled events, destination IDs, ignored entries and private-channel permissions. Keep a restorable copy of the previous cog version and the instance’s configuration. Pick a quiet interval and record when collection stops and starts. Other servers on the same Red instance also use the installed version.
2. While the previous version is running, allow its role posts to finish and resolve any reported destination or permission problem. As the bot owner, run `[p]unload NHCogs` and stop the Red instance cleanly so the previous writer and outstanding client calls have settled. The suite moderation commands are unavailable during this maintenance interval. On the host, locate this instance’s existing NHModeration data directory. In that directory run the following read-only query on the existing database:

   ```sh
   sqlite3 -readonly moderation.sqlite "SELECT guild_id, COUNT(*) AS remaining FROM role_audit_batches GROUP BY guild_id;"
   ```

   An empty result means the previous queue is empty. A missing file, missing table or query error does not establish that result. If the query returns rows, keep the old version and database together and report the counts. Postpone the format switch while the previous queue still owns those records. Repeat the stopped-instance check after the previous publisher has finished.
3. With the old queue empty, restart Red and confirm that NHCogs is unloaded with `[p]cogs`. Install the chosen NHCogs revision using the deployment method for this instance, then run `[p]load NHCogs`. When using Red Downloader, the offered reload switches the running code; copying the package alone does not. If the prior version resumed collecting before reload, the new version checks the previous queue again on startup. A nonzero count pauses audit intake and publication for each affected guild and reports its count to staff. Events arriving in that guild during the pause are not collected. Other guilds can progress. Correct the previous queue under the procedure above and reload to repeat the check.
4. If ExtendedModLog is the current publisher, stage native settings while native events are disabled, unload ExtendedModLog and then enable the intended native events. On a controlled server verify one private edit, one role change sequence, the moderation action and its confirmation. The optional read-only `[p]nhmod audit queue` command in a private moderator channel shows waiting and held posts, oldest age, pending KiB, unaccepted intake since reload and the previous queue count. Check that the queue drains and the logs arrive in their configured channels.
5. For a downgrade, first let the new publisher finish its pending posts, then stop the instance cleanly. In the same directory inspect the new database:

   ```sh
   sqlite3 -readonly audit-delivery.sqlite "SELECT guild_id, held, COUNT(*) AS posts FROM audit_parts GROUP BY guild_id, held;"
   ```

   `held = 1` means an earlier send may already have been accepted. The publisher stops retrying that post and sends later entries automatically. If Discord later reports the bot’s own message with the same identifier, server and channel, the bot clears the record. Otherwise it expires 24 hours after intake. The publisher prunes expired records while running or on startup and reports aggregate counts. No moderator needs to resend, approve or close a post. If preparing a downgrade, keep the current version running until its queue empties and repeat the stopped-instance check.
6. Once both stopped-instance checks return no rows, restore the previous package and its compatible configuration, restart Red and confirm that exactly one logger is active for each affected server. Recheck a single event and a moderation action. Record the interval with no active logger and any reported expiry counts.

The offline upgrade rehearsal used the previous writer to create one open and one sealed role post. On the same database the new publisher paused that guild and reported two posts. The previous writer then delivered both original identifiers in order. With both tables empty the new publisher started, and the previous version subsequently reopened the history database on downgrade.
