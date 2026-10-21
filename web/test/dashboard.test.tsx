import { once } from "node:events";
import { createServer } from "node:http";
import { renderToStaticMarkup } from "react-dom/server";
import { afterAll, beforeAll, beforeEach, describe, expect, it } from "vitest";
import type { Membership } from "../src/api/client";
import type { AppConfig } from "../src/api/config";
import { loadDashboard } from "../src/api/dashboard";
import { microdollarsToDollars } from "../src/api/playground";
import { Dashboard } from "../src/pages/Dashboard";

const actor: Membership = {
	orgId: "org-a",
	userSub: "actor",
	role: "owner",
	enabled: true,
	version: 1,
	teamMemberships: [
		{ teamId: "team-a", enabled: true, isAdmin: false, version: 1 },
	],
};
const key = {
	orgId: "org-a",
	keyId: "key-a",
	teamId: "team-a",
	ownerUserSub: "actor",
	name: "key",
	allowedModels: ["model-a"],
	expiresAt: "2099-01-01T00:00:00Z",
	enabled: true,
	version: 1,
	policyVersion: 1,
};
const session = { accessToken: "synthetic", expiresAt: Date.now() + 600000 };
let mode = "normal";
let paths: string[] = [];
let config: AppConfig;
const server = createServer((req, res) => {
	const url = new URL(req.url ?? "/", "http://localhost");
	paths.push(url.pathname + url.search);
	res.setHeader("content-type", "application/json");
	if (mode === "error") {
		res.writeHead(503).end(JSON.stringify({ error: { code: "unavailable" } }));
		return;
	}
	if (url.pathname.endsWith("/balance")) {
		res.end(
			JSON.stringify({
				limit: 0,
				used: 100001,
				reserved: 2,
				available: mode === "invalid-balance" ? "-1" : -100003,
				revision: 1,
			}),
		);
		return;
	}
	const second = url.searchParams.has("cursor");
	let items: unknown[] = [];
	if (second && mode !== "empty") {
		if (url.pathname.endsWith("/keys"))
			items = [
				key,
				{ ...key, keyId: "key-b", teamId: "team-b", enabled: false },
				{ ...key, keyId: "key-c", ownerUserSub: "other" },
			];
		if (url.pathname.endsWith("/models"))
			items = [
				{ orgId: "org-a", alias: "model-a", enabled: true },
				{ orgId: "org-a", alias: "model-b", enabled: false },
			];
		if (url.pathname.endsWith("/members"))
			items = [
				actor,
				{ ...actor, userSub: "disabled", enabled: false },
				{ ...actor, userSub: "no-team", teamMemberships: [] },
			];
		if (mode === "foreign" && url.pathname.endsWith("/keys"))
			items = [{ ...key, orgId: "org-b" }];
	}
	res.end(JSON.stringify({ items, nextCursor: second ? null : "page-2" }));
});
beforeAll(async () => {
	server.listen(0, "127.0.0.1");
	await once(server, "listening");
	const address = server.address();
	if (!address || typeof address === "string") throw new Error("TCP required");
	const base = `http://127.0.0.1:${address.port}`;
	config = {
		apiBaseUrl: base,
		gatewayUrl: base,
		cognitoDomain: base,
		clientId: "test",
		redirectUri: base,
	};
});
afterAll(() => {
	server.closeAllConnections();
	server.close();
});
beforeEach(() => {
	mode = "normal";
	paths = [];
});
const signal = () => new AbortController().signal;

describe("dashboard scope and role boundaries", () => {
	it("loads every page and scopes keys and members without changing organization balance", async () => {
		const result = await loadDashboard(
			config,
			session,
			actor,
			"team-a",
			signal(),
		);
		expect(result).toMatchObject({
			keyCount: 2,
			memberCount: 2,
			modelCount: 1,
			balance: { limit: 0, used: 100001, reserved: 2, available: -100003 },
		});
		expect(paths.filter((path) => path.includes("cursor=page-2"))).toHaveLength(
			3,
		);
		expect(paths.filter((path) => path.includes("balance"))).toEqual([
			"/admin/organizations/org-a/balance",
		]);
		expect(microdollarsToDollars(result.balance?.available ?? 0)).toBe(
			"-0.100003",
		);
	});
	it("counts all organization keys and members when no team is selected", async () => {
		expect(
			await loadDashboard(config, session, actor, "", signal()),
		).toMatchObject({ keyCount: 3, memberCount: 3, modelCount: 1 });
	});
	it("never requests owner-only balance for an admin", async () => {
		const result = await loadDashboard(
			config,
			session,
			{ ...actor, role: "admin" },
			"",
			signal(),
		);
		expect(result.balance).toBeNull();
		expect(result.memberCount).toBe(3);
		expect(paths.some((path) => path.includes("balance"))).toBe(false);
	});
	it("never requests members or balance for a member and counts only their selected-team keys", async () => {
		const result = await loadDashboard(
			config,
			session,
			{ ...actor, role: "member" },
			"team-a",
			signal(),
		);
		expect(result).toEqual({
			keyCount: 1,
			memberCount: null,
			modelCount: 1,
			balance: null,
		});
		expect(paths.some((path) => /members|balance/.test(path))).toBe(false);
	});
	it("blocks disabled membership before any HTTP request", async () => {
		await expect(
			loadDashboard(
				config,
				session,
				{ ...actor, enabled: false },
				"",
				signal(),
			),
		).rejects.toMatchObject({ status: 403 });
		expect(paths).toEqual([]);
	});
	it("returns real empty counts only after successful pagination", async () => {
		mode = "empty";
		expect(
			await loadDashboard(config, session, actor, "", signal()),
		).toMatchObject({ keyCount: 0, memberCount: 0, modelCount: 0 });
	});
	it.each(["error", "invalid-balance", "foreign"])(
		"rejects %s rather than fabricating zero statistics",
		async (value) => {
			mode = value;
			await expect(
				loadDashboard(config, session, actor, "", signal()),
			).rejects.toBeDefined();
		},
	);
	it("aborts requests without returning stale data", async () => {
		const controller = new AbortController();
		controller.abort();
		await expect(
			loadDashboard(config, session, actor, "", controller.signal),
		).rejects.toMatchObject({ name: "AbortError" });
		expect(paths).toEqual([]);
	});
	it("renders loading instead of initial zero statistics", () => {
		const html = renderToStaticMarkup(
			<Dashboard
				onSessionExpired={() => {}}
				config={config}
				session={session}
				member={actor}
				teamId=""
				teams={[]}
			/>,
		);
		expect(html).toContain('role="status"');
		expect(html).toContain("대시보드 확인 중");
		expect(html).not.toContain("metric-value");
	});
});
