# Offline Discord delivery replay

Run the Honeypot punishment modal and NHModeration member-update listener against an isolated Red instance. The replay uses temporary Red configuration, real SQLite files and a loopback HTTP server. Requests from discord.py and the interaction webhook adapter use the same local connector. Every member, role, message and token is synthetic.

From the repository root, with Python 3.11 in a virtual environment:

~~~sh
python -m pip install 'Red-DiscordBot==3.5.24' 'discord.py==2.7.1' 'emoji>=2,<3' Pillow matplotlib
export PYTHONPATH=.
python tools/discord-delivery-replay/replay.py quiet
python tools/discord-delivery-replay/replay.py burst --burst-size 75 --observer
~~~

Each invocation runs one scenario in a fresh process. The JSON result includes delays in milliseconds from modal submission, HTTP attempts by method, server-side audit identities and the number of accepted posts for which the bot received no confirmation. The timeline timestamps request arrival at the loopback server and when its response was ready. The completion marker follows the moderator follow-up. The optional observer instruments bot-token REST and checks its attempt count against the server. Interaction callbacks and follow-ups are counted separately from the observer. The two restart cases recreate the audit consumer in the same process, retaining the server's deduplication state.

| Scenario | What it exercises |
| --- | --- |
| quiet | One manual punishment with no competing audit |
| burst | Two waves of member role updates. Start the punishment while the first wave drains and the next wave enters |
| route-limit | One 100 ms HTTP 429 on the audit channel |
| global-limit | One 100 ms global HTTP 429 on a bot-token audit send |
| slow-modlog | One 100 ms HTTP 429 when Red publishes the moderation case after the ban |
| failed-evidence | The evidence destination returns 403. The replay requires zero source deletions and zero bans |
| role-sequences | Replay a tier replacement and three grants with real gateway attribution. Five changes must yield two role posts |
| restart-unsent | Reconstruct the audit consumer with its saved database after intake and before its first send |
| restart-inflight | Stop the worker after server acceptance, before acknowledgement. Start a new consumer and require the same nonce and message ID |
| lost-response | Accept the first audit message and close its connection before returning its ID. Model same-nonce deduplication for the immediate retry |

Set `--burst-size 75` for 150 role updates. Use the same size, environment and observer setting on both revisions. Check each trace separately. The output shows transport attempts and real handler work with synthetic service times. A single run does not estimate a production latency percentile.

Use `--require-confirmation` to fail a run that drains its queue with an unconfirmed send. At the baseline revision `eb04474`, a real TCP disconnect after message creation triggers this failure in `lost-response`. The server's accepted-message count, the serialized nonce and the reported operational error distinguish an unconfirmed send from a successful retry.

See [the operation inventory](inventory.md) for the other workflows and their intended priorities.

Run `python tools/discord-delivery-replay/recovery.py` to exercise the durable publisher separately. The loopback server accepts the first post and closes its connection before returning a response. A fresh publisher discovers the pending part in SQLite and resends it with the original nonce. The replay checks both HTTP attempts, the single accepted message and the empty queue.
