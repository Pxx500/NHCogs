# GitHub relay

A Cloudflare Worker that forwards GitHub App webhooks to the GitHub Tickets cog. The bot opens the connection, so its host needs no open port or reverse proxy.

```text
GitHub -- POST /webhook --> Worker <-- WebSocket /connect -- bot
```

The Worker verifies GitHub's signature, keeps `pull_request` and `pull_request_review` events from public repositories and sends every connected bot this message:

```json
{"type":"pull_request","repository":"owner/repo","number":9}
```

Events are not stored. The bot catches up by polling GitHub after it reconnects. The webhook response reports how many connections received the event.

## Deploy

```sh
npm ci
npm test
npx cf auth login
npm run deploy
```

Add two secrets in the Cloudflare dashboard under **Workers & Pages > github-relay > Settings > Variables and Secrets**, using the **Secret** type. The Worker answers `503` until both exist.

| Secret | Purpose |
| --- | --- |
| `GITHUB_WEBHOOK_SECRET` | Verifies that GitHub sent the webhook |
| `BOT_TOKEN` | Authenticates the bot |

Use a different random value for each.

## Connect GitHub and the bot

1. In the GitHub App settings, enable **Active**, set the webhook URL to `<relay URL>/webhook` and enter `GITHUB_WEBHOOK_SECRET` as the secret.
2. Under **Permissions & events**, subscribe to **Pull request** and **Pull request review**.
3. Configure the bot as described in the [GitHub Tickets README](../../NHCogs/githubtickets/README.md#webhook-relay).

GitHub lists every delivery and the Worker's response under **Advanced > Recent Deliveries**.

## Try it without the bot

`tools/listen.js` prints events the way the bot receives them. `tools/send-test-event.js` signs and sends a sample event, which connected bots treat as a real one.

```sh
BOT_TOKEN=<token> node tools/listen.js <relay URL>
GITHUB_WEBHOOK_SECRET=<secret> node tools/send-test-event.js <relay URL> owner/repo 9
```
