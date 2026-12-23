import assert from "node:assert/strict";
import { createHmac } from "node:crypto";
import { readFileSync } from "node:fs";
import { after, before, test } from "node:test";

import { Miniflare } from "miniflare";

const SECRET = "webhook-secret";
const TOKEN = "bot-token";
const SOURCE = readFileSync(new URL("../src/index.js", import.meta.url), "utf8");
const ORIGIN = "https://relay.test";
const PAYLOAD = {
	action: "review_requested",
	repository: { full_name: "GTNewHorizons/Offscreen", private: false },
	pull_request: { number: 9, title: "not relayed" },
};

let relay;

function createRelay(secrets) {
	const env = { BOT_CONNECTION: { type: "durable-object", worker: "github-relay", exportName: "BotConnection" } };
	for (const [name, value] of Object.entries(secrets)) {
		env[name] = { type: "text", value };
	}
	return new Miniflare({
		workers: [
			{
				config: {
					name: "github-relay",
					compatibilityDate: "2026-12-17",
					env,
					exports: { BotConnection: { type: "durable-object", storage: "sqlite" } },
					manifest: {
						mainModule: "index.js",
						modules: { "index.js": { type: "esm", contents: SOURCE } },
					},
				},
			},
		],
	});
}

before(() => {
	relay = createRelay({ GITHUB_WEBHOOK_SECRET: SECRET, BOT_TOKEN: TOKEN });
});
after(() => relay.dispose());

function webhook(payload, { event = "pull_request", secret = SECRET, headers = {} } = {}) {
	const body = typeof payload === "string" ? payload : JSON.stringify(payload);
	const signature = createHmac("sha256", secret).update(body).digest("hex");
	return relay.dispatchFetch(`${ORIGIN}/webhook`, {
		method: "POST",
		body,
		headers: { "X-GitHub-Event": event, "X-Hub-Signature-256": `sha256=${signature}`, ...headers },
	});
}

async function connect(t) {
	const response = await relay.dispatchFetch(`${ORIGIN}/connect`, {
		headers: { Upgrade: "websocket", Authorization: `Bearer ${TOKEN}` },
	});
	assert.equal(response.status, 101);
	const socket = response.webSocket;
	const messages = [];
	socket.addEventListener("message", ({ data }) => messages.push(JSON.parse(data)));
	socket.accept();
	t.after(async () => {
		const closed = new Promise((resolve) => socket.addEventListener("close", resolve));
		socket.close(1000);
		await closed;
	});
	return messages;
}

async function waitFor(messages, count) {
	const deadline = Date.now() + 2000;
	while (messages.length < count && Date.now() < deadline) {
		await new Promise((resolve) => setTimeout(resolve, 10));
	}
	assert.equal(messages.length, count);
}

test("relays only the pull request identity to every connection", async (t) => {
	const first = await connect(t);
	const second = await connect(t);
	for (const event of ["pull_request", "pull_request_review"]) {
		const response = await webhook(PAYLOAD, { event });
		assert.equal(response.status, 202);
		assert.deepEqual(await response.json(), { status: "relayed", connections: 2 });
	}
	await waitFor(first, 2);
	await waitFor(second, 2);
	const expected = { type: "pull_request", repository: "GTNewHorizons/Offscreen", number: 9 };
	assert.deepEqual(first, [expected, expected]);
	assert.deepEqual(second, [expected, expected]);
});

test("accepts events while no bot is connected", async () => {
	const response = await webhook(PAYLOAD);
	assert.equal(response.status, 202);
	assert.deepEqual(await response.json(), { status: "relayed", connections: 0 });
});

test("rejects unsigned and forged deliveries", async (t) => {
	const messages = await connect(t);
	for (const options of [
		{ secret: "wrong" },
		{ headers: { "X-Hub-Signature-256": "" } },
		{ headers: { "X-Hub-Signature-256": "sha256=zz" } },
	]) {
		const response = await webhook(PAYLOAD, options);
		assert.equal(response.status, 401);
		await response.text();
	}
	assert.deepEqual(messages, []);
});

test("ignores other events and repositories not known to be public", async (t) => {
	const messages = await connect(t);
	const ignored = [
		webhook({ zen: "ping" }, { event: "ping" }),
		webhook({ ...PAYLOAD, repository: { ...PAYLOAD.repository, private: true } }),
		webhook({ ...PAYLOAD, repository: { full_name: "GTNewHorizons/Unknown" } }),
	];
	for (const response of await Promise.all(ignored)) {
		assert.equal(response.status, 200);
		assert.deepEqual(await response.json(), { status: "ignored" });
	}
	assert.deepEqual(messages, []);
});

test("rejects malformed signed payloads", async () => {
	for (const payload of ["not json", "null", { repository: PAYLOAD.repository }]) {
		const response = await webhook(payload);
		assert.equal(response.status, 400);
		await response.text();
	}
});

test("requires the bot token and a WebSocket upgrade", async () => {
	const cases = [
		[{ Upgrade: "websocket" }, 401],
		[{ Upgrade: "websocket", Authorization: "Bearer wrong" }, 401],
		[{ Authorization: `Bearer ${TOKEN}` }, 426],
	];
	for (const [headers, status] of cases) {
		const response = await relay.dispatchFetch(`${ORIGIN}/connect`, { headers });
		assert.equal(response.status, status);
		await response.text();
	}
});

test("rejects unknown routes and methods", async () => {
	for (const [path, status] of [["/", 404], ["/webhook", 405]]) {
		const response = await relay.dispatchFetch(`${ORIGIN}${path}`);
		assert.equal(response.status, status);
		await response.text();
	}
});

test("fails closed until both secrets are configured", async (t) => {
	const unconfigured = createRelay({ GITHUB_WEBHOOK_SECRET: SECRET });
	t.after(() => unconfigured.dispose());
	const response = await unconfigured.dispatchFetch(`${ORIGIN}/connect`, {
		headers: { Upgrade: "websocket", Authorization: "Bearer undefined" },
	});
	assert.equal(response.status, 503);
	await response.text();
});
