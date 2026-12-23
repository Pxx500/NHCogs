// Prints events the way the bot receives them. Usage: BOT_TOKEN=... node tools/listen.js <relay URL>
import WebSocket from "ws";

const [origin] = process.argv.slice(2);
const token = process.env.BOT_TOKEN?.trim();
if (!origin || !token) {
	console.error("Usage: BOT_TOKEN=... node tools/listen.js <relay URL>");
	process.exit(2);
}
const url = new URL("/connect", origin);
url.protocol = url.protocol.replace("http", "ws");
const socket = new WebSocket(url, { headers: { Authorization: `Bearer ${token}` } });
const time = () => new Date().toLocaleTimeString();
socket.on("open", () => console.log(`${time()} connected, waiting for events (Ctrl+C to stop)`));
socket.on("message", (data) => console.log(`${time()} ${data}`));
socket.on("error", (error) => console.error(`${time()} ${error.message}`));
socket.on("close", (code) => console.log(`${time()} disconnected (${code})`));
