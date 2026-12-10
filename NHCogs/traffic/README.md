# Discord traffic

DiscordTraffic records outbound Discord REST operations made through the bot's authenticated discord.py HTTP client, including operations initiated by other cogs. It provides capture status and a chronological English CSV for investigating an incident in a server.

## Setup and permissions

DiscordTraffic starts when the NHCogs suite loads. It uses its own SQLite history and requires no configuration. Capture begins after the bot's HTTP client has started. Startup and storage failures are logged locally so the bot can continue operating.

All traffic commands require **Manage Messages** in the invoking server channel. The overview lists syntax in public channels. Status and CSV exports require a server text channel that denies **View Channel** to `@everyone`. Choose a channel whose roles and member overrides grant access only to the intended moderators. Threads and direct messages are outside the command's supported destinations.

The bot needs **View Channel** and **Send Messages** in the invoking channel. The overview also needs **Embed Links** and the export needs **Attach Files**.

## Commands

| Command | Result |
| --- | --- |
| `[p]traffic` | Show the traffic command overview |
| `[p]traffic status` | Show current storage health, capture coverage, observer installation time in UTC and retention |
| `[p]traffic export <hours>` | Export a recent window as CSV. Use a whole number followed by `h`, from `1h` through `336h` |
| `[p]traffic export <start_date> <start_time> <end_time>` | Export a window within one UTC date |
| `[p]traffic export <start_date> <start_time> <end_date> <end_time>` | Export a window across UTC dates |

Use `[p]traffic export 6h` for the previous six hours, `[p]traffic export 2026-12-10 17:10 17:20` for ten minutes on one date, or `[p]traffic export 2026-12-10 23:50 2026-12-11 00:10` for twenty minutes across midnight. Use UTC dates in `YYYY-MM-DD` format and 24-hour times in `HH:MM` format. Each interval includes its start and ends just before its end time. The end must follow the start, cannot be in the future, and must be within 14 days of the start.

The bot handles one export per server at a time. Each export uploads up to three CSV files in one Discord message. Each part is limited to 8 MiB or the server's lower upload limit with 64 KiB of headroom. Request a shorter window if the export exceeds that budget. The bot removes its temporary files after the invocation.

## Coverage and retention

Each CSV includes only traffic attributed to the invoking server at capture time plus process-wide capture and gap markers containing no other server's traffic. Requests for direct messages, uncached destinations without verified server scope, Gateway events, webhook sends, interaction responses and followups, CDN requests and third-party HTTP sessions are outside this export. The observer derives attribution from the calling code when available. It records allowed route templates and response metadata without collecting URLs, message content, request or response bodies, credentials or user names from requests.

An operation's duration includes time spent in the HTTP library waiting and retrying. When HTTP attempt tracing is available, attempt rows record individual responses and rate limits. Check the coverage and gap markers when investigating a period with missing rows.

History retains up to 14 days, capped at 2,000,000 rows across the bot. Reaching the cap evicts older rows and records a gap marker. The bot deletes a server's rows when it leaves and resumes capture for the server if it rejoins. Process-wide markers expire with the same retention window.

## Reading an incident export

Sort by UTC `timestamp`, then `seq` for ties. Each row includes the start of its capture run (`capture_started_at`) and the Red, discord.py and Python versions in use at the time (`red_version`, `discord_py_version` and `python_version`). Count `operation_started` rows to measure calls made by cogs. Count `http_attempt_response` rows with `status=429` to measure observed rate-limit responses. Group by `run` and `operation_id` to follow the same call through retries. For example, one operation with HTTP responses 429 and 200 is one call and two attempts. `retry_after_ms` is available when Discord supplies a usable Retry-After header.

Use `cog`, `handler`, and `trigger` to identify the observed caller. `unknown` means the observer could not identify it. A `task_id` can link work in the same asyncio task within a run. A long-lived task can handle many events, so the identifier alone cannot prove which incoming event caused an operation. Check capture markers before interpreting a quiet interval, and allow for calls that cross the beginning or end of the requested window.
