import { createHash } from "node:crypto";
import { once } from "node:events";
import { createServer } from "node:http";
import { afterAll, beforeAll, describe, expect, it } from "vitest";
import { loadContext } from "../src/api/client";
import type { AppConfig } from "../src/api/config";
import {
	completeLogin,
	loginUrl,
	logoutUrl,
	readSession,
	SessionError,
} from "../src/auth/session";

class MemoryStorage implements Storage {
	private readonly data = new Map<string, string>();
	get length() {
		return this.data.size;
	}
	clear() {
		this.data.clear();
	}
	getItem(key: string) {
		return this.data.get(key) ?? null;
	}
	key(index: number) {
		return [...this.data.keys()][index] ?? null;
	}
	removeItem(key: string) {
		this.data.delete(key);
	}
	setItem(key: string, value: string) {
		this.data.set(key, value);
	}
}
let challenge = "";
let mode = 200;
let authenticated = false;
const server = createServer(async (req, res) => {
	res.setHeader("content-type", "application/json");
	if (req.url === "/oauth2/token") {
		const parts: Buffer[] = [];
		for await (const part of req) parts.push(Buffer.from(part));
		const body = new URLSearchParams(Buffer.concat(parts).toString());
		if (
			createHash("sha256")
				.update(body.get("code_verifier") ?? "")
				.digest("base64url") !== challenge
		) {
			res.writeHead(400).end("{}");
			return;
		}
		res.end(
			JSON.stringify({
				access_token: "local-only-access-token",
				id_token: "not-an-api-token",
				token_type: "Bearer",
				expires_in: 60,
			}),
		);
		return;
	}
	authenticated =
		req.headers.authorization === "Bearer local-only-access-token";
	if (mode !== 200) {
		res.writeHead(mode).end("{}");
		return;
	}
	if (req.url === "/admin/me")
		res.end(JSON.stringify({ userSub: "synthetic-user", memberships: [] }));
	else res.end(JSON.stringify({ items: [], nextCursor: null }));
});
let config: AppConfig;
beforeAll(async () => {
	server.listen(0, "127.0.0.1");
	await once(server, "listening");
	const address = server.address();
	if (!address || typeof address === "string")
		throw new TypeError("TCP listener required");
	const base = `http://127.0.0.1:${address.port}`;
	config = {
		apiBaseUrl: base,
		gatewayUrl: base,
		cognitoDomain: base,
		clientId: "local-client",
		redirectUri: `${base}/callback`,
	};
});
afterAll(() => {
	server.closeAllConnections();
	server.close();
});

describe("auth", () => {
	it("exchanges a PKCE code and uses only access token when loading context", async () => {
		const storage = new MemoryStorage();
		const url = new URL(await loginUrl(config, storage));
		challenge = url.searchParams.get("code_challenge") ?? "";
		mode = 200;
		const session = await completeLogin(
			config,
			new URLSearchParams({
				code: "one-use-code",
				state: url.searchParams.get("state") ?? "",
			}).toString(),
			storage,
		);
		const context = await loadContext(
			config,
			session,
			new AbortController().signal,
		);
		expect(authenticated).toBe(true);
		expect(context.organization).toBeNull();
		expect(
			JSON.stringify(
				[...Array(storage.length)].map((_, i) =>
					storage.getItem(storage.key(i) ?? ""),
				),
			),
		).not.toContain("not-an-api-token");
		expect(storage.getItem("llm-gateway.pkce")).toBeNull();
	});
	it("rejects a mismatched state before token exchange", async () => {
		const storage = new MemoryStorage();
		await loginUrl(config, storage);
		await expect(
			completeLogin(config, "?code=code&state=wrong", storage),
		).rejects.toBeInstanceOf(SessionError);
		expect(storage.length).toBe(0);
	});
	it("rejects a replayed callback when pending state has been consumed", async () => {
		const storage = new MemoryStorage();
		await expect(
			completeLogin(config, "?code=replay&state=old", storage),
		).rejects.toBeInstanceOf(SessionError);
	});
	it("removes only auth keys when session expires", () => {
		const storage = new MemoryStorage();
		storage.setItem("unrelated", "retained");
		storage.setItem(
			"llm-gateway.session",
			JSON.stringify({ accessToken: "expired", expiresAt: 100 }),
		);
		expect(readSession(storage, 101)).toBeNull();
		expect(storage.getItem("llm-gateway.session")).toBeNull();
		expect(storage.getItem("unrelated")).toBe("retained");
	});
	it("clears auth and uses configured origin when logging out", async () => {
		const storage = new MemoryStorage();
		await loginUrl(config, storage);
		const url = new URL(logoutUrl(config, storage));
		expect(storage.length).toBe(0);
		expect(url.searchParams.get("logout_uri")).toBe(
			new URL(config.redirectUri).origin,
		);
	});
	it.each([401, 403, 500])(
		"rejects status %s instead of returning empty success",
		async (status) => {
			mode = status;
			await expect(
				loadContext(
					config,
					{
						accessToken: "local-only-access-token",
						expiresAt: Date.now() + 60_000,
					},
					new AbortController().signal,
				),
			).rejects.toMatchObject({ response: { status } });
		},
	);
	it("rejects expired sessions before API access", async () => {
		await expect(
			loadContext(
				config,
				{ accessToken: "expired", expiresAt: 0 },
				new AbortController().signal,
			),
		).rejects.toBeInstanceOf(SessionError);
	});
});
