// Signs and sends a sample event like GitHub does.
// Usage: GITHUB_WEBHOOK_SECRET=... node tools/send-test-event.js <relay URL> [owner/repo] [number]
import { createHmac } from "node:crypto";

const [origin, repository = "GTNewHorizons/Offscreen", number = "9"] = process.argv.slice(2);
const secret = process.env.GITHUB_WEBHOOK_SECRET?.trim();
if (!origin || !secret) {
	console.error("Usage: GITHUB_WEBHOOK_SECRET=... node tools/send-test-event.js <relay URL> [owner/repo] [number]");
	process.exit(2);
}
const body = JSON.stringify({
	repository: { full_name: repository, private: false },
	pull_request: { number: Number(number) },
});
const response = await fetch(new URL("/webhook", origin), {
	method: "POST",
	body,
	headers: {
		"X-GitHub-Event": "pull_request",
		"X-Hub-Signature-256": `sha256=${createHmac("sha256", secret).update(body).digest("hex")}`,
	},
});
console.log(response.status, await response.text());
