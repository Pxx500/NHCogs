import { DurableObject } from "cloudflare:workers";

const EVENTS = new Set(["pull_request", "pull_request_review"]);
// GitHub does not deliver payloads above 25 MB
const MAX_BODY_BYTES = 25 * 1024 * 1024;
const encoder = new TextEncoder();

export default {
	async fetch(request, env) {
		if (!env.GITHUB_WEBHOOK_SECRET || !env.BOT_TOKEN) {
			console.error({ message: "relay secrets are not configured" });
			return new Response("Relay is not configured", { status: 503 });
		}
		switch (new URL(request.url).pathname) {
			case "/webhook":
				return receiveWebhook(request, env);
			case "/connect":
				return connectBot(request, env);
			default:
				return new Response("Not found", { status: 404 });
		}
	},
};

/** Holds the bot's outbound WebSocket and hibernates while no events arrive. */
export class BotConnection extends DurableObject {
	async fetch() {
		const [client, server] = Object.values(new WebSocketPair());
		this.ctx.acceptWebSocket(server);
		return new Response(null, { status: 101, webSocket: client });
	}

	publish(event) {
		const message = JSON.stringify(event);
		let delivered = 0;
		for (const socket of this.ctx.getWebSockets()) {
			try {
				socket.send(message);
				delivered += 1;
			} catch {
				// The bot reconnects and resynchronizes on its own
			}
		}
		return delivered;
	}

	webSocketClose(socket) {
		// Without a reply the bot waits for its close timeout
		socket.close();
	}
}

async function receiveWebhook(request, env) {
	if (request.method !== "POST") {
		return new Response("Method not allowed", { status: 405, headers: { Allow: "POST" } });
	}
	if (Number(request.headers.get("Content-Length")) > MAX_BODY_BYTES) {
		return new Response("Payload too large", { status: 413 });
	}
	const body = await request.arrayBuffer();
	const signature = request.headers.get("X-Hub-Signature-256");
	if (!(await isSignedByGitHub(body, signature, env.GITHUB_WEBHOOK_SECRET))) {
		return new Response("Invalid signature", { status: 401 });
	}
	if (!EVENTS.has(request.headers.get("X-GitHub-Event"))) {
		return Response.json({ status: "ignored" });
	}

	let payload;
	try {
		payload = JSON.parse(new TextDecoder().decode(body));
	} catch {
		return new Response("Expected a JSON payload", { status: 400 });
	}
	const repository = payload?.repository?.full_name;
	const number = payload?.pull_request?.number;
	if (typeof repository !== "string" || !Number.isSafeInteger(number)) {
		return new Response("Invalid payload", { status: 400 });
	}
	if (payload.repository.private !== false) {
		return Response.json({ status: "ignored" });
	}

	const delivered = await botConnection(env).publish({
		type: "pull_request",
		repository,
		number,
	});
	return Response.json({ status: "relayed", connections: delivered }, { status: 202 });
}

async function connectBot(request, env) {
	if (!(await isEqual(request.headers.get("Authorization") ?? "", `Bearer ${env.BOT_TOKEN}`))) {
		return new Response("Unauthorized", { status: 401 });
	}
	if (request.headers.get("Upgrade")?.toLowerCase() !== "websocket") {
		return new Response("Expected a WebSocket upgrade", { status: 426 });
	}
	return botConnection(env).fetch(request);
}

function botConnection(env) {
	return env.BOT_CONNECTION.getByName("bot");
}

async function isSignedByGitHub(body, signature, secret) {
	const hex = /^sha256=([0-9a-f]{64})$/.exec(signature ?? "")?.[1];
	if (!hex) {
		return false;
	}
	const key = await crypto.subtle.importKey(
		"raw",
		encoder.encode(secret),
		{ name: "HMAC", hash: "SHA-256" },
		false,
		["verify"],
	);
	const bytes = Uint8Array.from(hex.match(/../g), (byte) => Number.parseInt(byte, 16));
	return crypto.subtle.verify("HMAC", key, bytes, body);
}

/** Compares digests so neither content nor length leaks through timing. */
async function isEqual(actual, expected) {
	const [left, right] = await Promise.all(
		[actual, expected].map((value) => crypto.subtle.digest("SHA-256", encoder.encode(value))),
	);
	return crypto.subtle.timingSafeEqual(left, right);
}
