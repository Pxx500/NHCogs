import { bindings, defineConfig, exports } from "cf/config";

export default defineConfig({
	worker: {
		name: "github-relay",
		entrypoint: "./src/index.js",
		compatibilityDate: "2026-12-17",
		observability: { enabled: true, traces: { enabled: true } },
		env: {
			GITHUB_WEBHOOK_SECRET: bindings.secret(),
			BOT_TOKEN: bindings.secret(),
			BOT_CONNECTION: bindings.durableObject({
				worker: "github-relay",
				exportName: "BotConnection",
			}),
		},
		exports: {
			BotConnection: exports.durableObject({ storage: "sqlite" }),
		},
	},
});
