import { once } from "node:events";
import { createServer } from "node:http";
import { afterAll, beforeAll, beforeEach, describe, expect, it } from "vitest";
import type { Membership } from "../src/api/client";
import type { AppConfig } from "../src/api/config";
import {
	createKey,
	GatewayError,
	loadKeys,
	loadModels,
	revokeKey,
	streamChat,
} from "../src/api/playground";
import { sdkExamples } from "../src/pages/Guide";

const member: Membership = {
	orgId: "org-a",
	userSub: "user-a",
	role: "member",
	enabled: true,
	teamMemberships: [
		{ teamId: "team-a", enabled: true, isAdmin: false, version: 2 },
	],
	version: 7,
};
const session = {
	accessToken: "synthetic-auth",
	expiresAt: Date.now() + 600000,
};
const key = {
	keyId: "key-a",
	orgId: "org-a",
	teamId: "team-a",
	ownerUserSub: "user-a",
	name: "key",
	allowedModels: ["gemini-default"],
	expiresAt: "2099-01-01T00:00:00Z",
	enabled: true,
	policyVersion: 1,
	version: 3,
};
let scenario = "normal";
let received: unknown;
let authorization: string | undefined;
let count = 0;
let cursorCount = 0;
const server = createServer(async (req, res) => {
	count++;
	authorization = req.headers.authorization;
	res.setHeader("content-type", "application/json");
	if (scenario === "budget") {
		res.writeHead(429).end(
			JSON.stringify({
				error: { code: "budget_exceeded", message: "private-body" },
			}),
		);
		return;
	}
	if (scenario === "held-stream") {
		res.writeHead(200, { "content-type": "text/event-stream" });
		res.write('data: {"choices":[{"delta":{"content":"first"}}]}\n\n');
		return;
	}
	if (req.method === "POST") {
		const chunks: Buffer[] = [];
		for await (const chunk of req) chunks.push(Buffer.from(chunk));
		received = JSON.parse(Buffer.concat(chunks).toString());
		if (req.url === "/v1/chat/completions") {
			res.setHeader("content-type", "text/event-stream");
			res.end(
				'data: {"choices":[{"delta":{"content":"ok"}}]}\n\ndata: [DONE]\n\n',
			);
			return;
		}
		if (scenario !== "cached") res.setHeader("cache-control", "no-store");
		res.writeHead(201).end(
			JSON.stringify({
				...key,
				orgId: scenario === "cross-org" ? "org-b" : "org-a",
				secret: "synthetic-one-use",
			}),
		);
		return;
	}
	if (req.method === "DELETE") {
		received = req.url;
		res.writeHead(204).end();
		return;
	}
	if (scenario === "pagination") {
		cursorCount++;
		res.end(
			JSON.stringify({
				items: cursorCount === 1 ? [] : [key],
				nextCursor: cursorCount === 1 ? "page-2" : null,
			}),
		);
		return;
	}
	if (scenario === "cursor-loop") {
		res.end(JSON.stringify({ items: [], nextCursor: "same" }));
		return;
	}
	res.end(
		JSON.stringify({
			items: [{ ...key, orgId: scenario === "cross-org" ? "org-b" : "org-a" }],
			nextCursor: null,
		}),
	);
});
let config: AppConfig;
beforeAll(async () => {
	server.listen(0, "127.0.0.1");
	await once(server, "listening");
	const address = server.address();
	if (!address || typeof address === "string")
		throw new TypeError("TCP required");
	const base = `http://127.0.0.1:${address.port}`;
	config = {
		apiBaseUrl: base,
		gatewayUrl: base,
		cognitoDomain: base,
		clientId: "synthetic",
		redirectUri: `${base}/callback`,
	};
});
beforeEach(() => {
	scenario = "normal";
	count = 0;
	cursorCount = 0;
	received = null;
});
afterAll(() => {
	server.closeAllConnections();
	server.close();
});
const signal = () => new AbortController().signal;
describe("key ownership", () => {
	it("uses current membership version and self ownership when issuing a key", async () => {
		// Given: member version differs from the new key's policy version.
		// When: a new key is issued over HTTP.
		const result = await createKey(
			config,
			session,
			member,
			"team-a",
			"new-key",
			"gemini-default",
			key.expiresAt,
			signal(),
		);
		// Then: server receives the caller's authority and only creation returns a secret.
		expect(received).toEqual({
			teamId: "team-a",
			ownerUserSub: "user-a",
			name: "new-key",
			allowedModels: ["gemini-default"],
			expiresAt: key.expiresAt,
			policyVersion: 1,
			expectedVersion: 7,
		});
		expect(result.secret).toBe("synthetic-one-use");
	});
	it("uses the key version when revoking instead of membership version", async () => {
		// Given / When: key version 3 is revoked by membership version 7.
		await revokeKey(config, session, key, signal());
		// Then: revocation fences the key itself.
		expect(received).toBe(
			"/admin/organizations/org-a/keys/key-a?expectedVersion=3",
		);
	});
	it.each(["cross-org", "cached"])(
		"rejects unsafe creation response when %s",
		async (mode) => {
			// Given: wrong scope or cacheable secret response.
			scenario = mode;
			// When / Then: unsafe secret is not released to the UI.
			await expect(
				createKey(
					config,
					session,
					member,
					"team-a",
					"new",
					"gemini-default",
					key.expiresAt,
					signal(),
				),
			).rejects.toBeInstanceOf(GatewayError);
		},
	);
	it("rejects a cross org list when the server returns another scope", async () => {
		// Given / When / Then: scope validation happens at the API boundary.
		scenario = "cross-org";
		await expect(
			loadKeys(config, session, member, signal()),
		).rejects.toMatchObject({ code: "invalid_scope" });
	});
	it("follows an empty page when a next cursor exists", async () => {
		// Given: filtered first page is empty but not terminal.
		scenario = "pagination";
		// When / Then: the actual next page is returned.
		expect(await loadKeys(config, session, member, signal())).toEqual([key]);
	});
	it("rejects a cursor loop when pagination repeats", async () => {
		// Given / When / Then: repeated cursors terminate with a failure.
		scenario = "cursor-loop";
		await expect(
			loadKeys(config, session, member, signal()),
		).rejects.toMatchObject({ code: "invalid_cursor" });
	});
	it("does not retry a budget rejection or expose raw error text", async () => {
		// Given: public gateway refuses the virtual key's request.
		scenario = "budget";
		// When: models request fails once.
		const failure = await loadModels(config, "virtual-only", signal()).catch(
			(error: unknown) => error,
		);
		// Then: safe code/status survive, private body and retry do not.
		expect(failure).toMatchObject({
			code: "budget_exceeded",
			status: 429,
			message: "Gateway request failed",
		});
		expect(count).toBe(1);
	});
	it("sends a virtual key to the configured public gateway when chatting", async () => {
		// Given / When: the stream is called using a virtual key.
		await streamChat(
			config,
			"virtual-only",
			"gemini-default",
			"hello",
			signal(),
			() => {},
		);
		// Then: neither admin access token nor provider options are forwarded.
		expect(authorization).toBe("Bearer virtual-only");
		expect(received).toEqual({
			model: "gemini-default",
			messages: [{ role: "user", content: "hello" }],
			stream: true,
			max_tokens: 512,
		});
	});
	it("aborts a real HTTP stream when the user stops after its first delta", async () => {
		// Given: a real TCP response keeps the stream open after one delta.
		scenario = "held-stream";
		const controller = new AbortController();
		let chunks = 0;
		// When: the consumer stops after receiving that delta.
		const pending = streamChat(
			config,
			"virtual-only",
			"gemini-default",
			"hello",
			controller.signal,
			() => {
				chunks++;
				controller.abort();
			},
		);
		// Then: cancellation fails the request once and cannot become a completion.
		await expect(pending).rejects.toMatchObject({ name: "AbortError" });
		expect(chunks).toBe(1);
		expect(count).toBe(1);
	});
	it("uses configured gateway and environment credentials in SDK examples", () => {
		// Given: a nondefault deployment endpoint.
		const examples = sdkExamples(
			{
				...config,
				gatewayUrl: "https://deployed.example/",
			},
			"chosen-alias",
		);
		// When / Then: executable SDK configuration disables retries without credentials.
		expect(examples.Python).toContain('base_url="https://deployed.example/v1"');
		expect(examples.Python).toContain("max_retries=0");
		expect(examples.JavaScript).toContain(
			'baseURL: "https://deployed.example/v1"',
		);
		expect(examples.JavaScript).toContain("maxRetries: 0");
		expect(examples.Python).toContain('model="chosen-alias"');
		expect(examples.JavaScript).toContain('model: "chosen-alias"');
		expect(examples.curl).toContain('"model":"chosen-alias"');
		expect(examples.curl).toContain("--retry 0 --max-time 850");
		expect(examples.curl).toContain("--header @-");
		expect(Object.values(examples).join("\n")).not.toContain(
			session.accessToken,
		);
	});
});
