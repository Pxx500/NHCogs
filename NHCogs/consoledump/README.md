# ConsoleDump

ConsoleDump starts with NHCogs and keeps a local in-memory log buffer. No configuration is required. Reloading the cog starts a new buffer. It retains up to 24 hours, 20,000 entries or 32 MiB, whichever limit is reached first.

Use `[p]consoledump <bot|honeypot> <hours 1-24> [debug|info|warning|error|critical]` in a server text channel hidden from `@everyone`. Only a Red bot owner can invoke the command. The bot needs View Channel, Send Messages and Attach Files.

Choose `bot` for all captured Python logs or `honeypot` for Honeypot entries and related tracebacks. The optional level is the minimum severity. For example, `[p]consoledump honeypot 2 warning` exports warnings and more severe entries from the last two hours.

The bot posts a text attachment in the same channel. Anyone who can read it can see logs from all servers. It omits the oldest matching entries first to fit the upload limit. Automated redaction covers common credential formats. Logs can still contain private operational details, so restrict channel membership and review the export before sharing it.
