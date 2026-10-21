import { once } from "node:events";
import { createServer } from "node:http";
import { renderToStaticMarkup } from "react-dom/server";
import {
	afterAll,
	beforeAll,
	beforeEach,
	describe,
	expect,
	it,
	vi,
} from "vitest";
import { type Context, loadContext, type Membership } from "../src/api/client";
import type { AppConfig } from "../src/api/config";
import { loadModels } from "../src/api/models";
import { loadUsage, recentUsagePeriod, usagePeriod } from "../src/api/usage";
import { SessionError } from "../src/auth/session";
import { Models } from "../src/pages/Models";
import { Usage } from "../src/pages/Usage";

const member: Membership = {
	orgId: "org-a",
	userSub: "actor",
	role: "owner",
	enabled: true,
	version: 1,
	teamMemberships: [],
};
const session = { accessToken: "synthetic", expiresAt: Date.now() + 600000 };
const model = {
	orgId: "org-a",
	alias: "model-a",
	provider: "gemini",
	providerModelId: "gemini-example",
	enabled: true,
	contextTokenCeiling: 1000000,
	outputTokenCeiling: 8192,
	standardPricing: {
		inputMicrodollarsPerMillion: 300000,
		outputMicrodollarsPerMillion: 2500000,
		cachedInputMicrodollarsPerMillion: 30000,
	},
	maxInputMicrodollarsPerMillion: 999999999,
	credentialReference: "synthetic-private-reference",
	verification: { fingerprint: "synthetic-internal-proof" },
};
const usage = {
	attemptId: "attempt-a",
	requestId: "request-a",
	orgId: "org-a",
	teamId: "team-a",
	keyId: "key-a",
	model: "model-a",
	provider: "gemini",
	createdAt: "2026-10-18T12:00:00Z",
	status: "unknown",
	tokens: {
		input: null,
		output: null,
		cacheRead: 8,
		cacheWrite: null,
		reasoning: 9,
	},
	knownCost: null,
	reservedCost: 999999999,
	latencyMs: null,
	errorCode: null,
};
const period = {
	from: "2026-10-12T00:00:00.000Z",
	to: "2026-10-19T00:00:00.000Z",
};
const organization = {
	orgId: "org-a",
	name: "Organization",
	enabled: true,
	version: 1,
};
const context: Context = {
	profile: { name: null, email: null },
	organization,
	organizations: [organization],
	membership: member,
	teams: [],
};
let mode = "normal";
let paths: URL[] = [];
let config: AppConfig;
const server = createServer((req, res) => {
	const url = new URL(req.url ?? "/", "http://localhost");
	paths.push(url);
	res.setHeader("content-type", "application/json");
	if (mode === "unauthorized") {
		res.writeHead(401).end(JSON.stringify({ error: { code: "unauthorized" } }));
		return;
	}
	if (mode === "error" || mode === "forbidden") {
		res.writeHead(mode === "error" ? 503 : 403).end(
			JSON.stringify({
				error: {
					code: mode === "error" ? "usage_unavailable" : "permission_denied",
				},
			}),
		);
		return;
	}
	if (url.pathname.endsWith("/me")) {
		res.end(
			JSON.stringify({
				userSub: "actor",
				memberships: mode === "no-org" ? [] : [member],
				...(mode === "legacy"
					? {}
					: { name: "사용자", email: "actor@example.test" }),
			}),
		);
		return;
	}
	if (url.pathname === "/admin/organizations") {
		res.end(
			JSON.stringify({
				items: mode === "no-org" ? [] : [organization],
				nextCursor: null,
			}),
		);
		return;
	}
	if (url.pathname.endsWith("/teams")) {
		res.end(JSON.stringify({ items: [], nextCursor: null }));
		return;
	}
	if (url.pathname.endsWith("/models")) {
		const second = url.searchParams.has("cursor");
		res.end(
			JSON.stringify({
				items:
					mode === "empty"
						? []
						: [
								{
									...model,
									alias: second ? "model-b" : "model-a",
									orgId: mode === "foreign" ? "org-b" : "org-a",
									enabled: !second,
									standardPricing: second ? null : model.standardPricing,
								},
							],
				nextCursor:
					mode === "empty"
						? null
						: mode === "cycle" || !second
							? "models-2"
							: null,
			}),
		);
		return;
	}
	if (url.pathname.endsWith("/usage/requests")) {
		const response = {
			items:
				mode === "empty"
					? []
					: [
							{
								...usage,
								orgId: mode === "foreign" ? "org-b" : "org-a",
								teamId: mode === "foreign-team" ? "team-b" : "team-a",
								tokens:
									mode === "invalid"
										? { input: -1, output: null }
										: usage.tokens,
							},
						],
			nextCursor:
				mode === "cycle" || !url.searchParams.has("cursor") ? "usage-2" : null,
		};
		if (mode === "delayed")
			setTimeout(() => res.end(JSON.stringify(response)), 100);
		else res.end(JSON.stringify(response));
		return;
	}
	res.writeHead(404).end("{}");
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
const readUsage = (teamId = "", cursor: string | null = null) =>
	loadUsage(config, session, member, teamId, period, cursor, signal());

describe("profile compatibility", () => {
	it("maps actual top-level profile without changing membership authority", async () => {
		const value = await loadContext(config, session, signal());
		expect(value.profile).toEqual({
			name: "사용자",
			email: "actor@example.test",
		});
		expect(value.membership).toEqual(member);
	});
	it("retains nullable fallback for legacy /me", async () => {
		mode = "legacy";
		expect((await loadContext(config, session, signal())).profile).toEqual({
			name: null,
			email: null,
		});
	});
	it("retains profile even when no organization is accessible", async () => {
		mode = "no-org";
		expect(await loadContext(config, session, signal())).toMatchObject({
			organization: null,
			profile: { name: "사용자", email: "actor@example.test" },
		});
	});
});

describe("model catalog", () => {
	it("loads all pages including disabled models and nullable actual pricing, stripping internal fields", async () => {
		const value = await loadModels(config, session, "org-a", signal());
		expect(value).toHaveLength(2);
		expect(value[0]?.standardPricing).toEqual(model.standardPricing);
		expect(value[1]).toMatchObject({
			alias: "model-b",
			enabled: false,
			standardPricing: null,
		});
		expect(paths[1]?.searchParams.get("cursor")).toBe("models-2");
		expect(JSON.stringify(value)).not.toMatch(
			/credentialReference|fingerprint|synthetic-private|synthetic-internal/,
		);
	});
	it("returns empty only for successful empty response", async () => {
		mode = "empty";
		expect(await loadModels(config, session, "org-a", signal())).toEqual([]);
	});
	it.each(["error", "foreign", "cycle"])("rejects %s", async (value) => {
		mode = value;
		await expect(
			loadModels(config, session, "org-a", signal()),
		).rejects.toBeDefined();
	});
	it("renders loading without fake catalog rows", () => {
		const html = renderToStaticMarkup(
			<Models
				config={config}
				session={session}
				context={context}
				teamId=""
				onSessionExpired={() => {}}
			/>,
		);
		expect(html).toContain("모델 확인 중");
		expect(html).not.toContain("<table");
	});
});

describe("UTC periods", () => {
	it("defaults to the last seven days in UTC regardless of local timezone", () => {
		vi.useFakeTimers();
		try {
			vi.setSystemTime(new Date("2026-10-19T03:45:59Z"));
			expect(recentUsagePeriod()).toEqual({
				from: "2026-10-12T03:45:00.000Z",
				to: "2026-10-19T03:45:00.000Z",
			});
		} finally {
			vi.useRealTimers();
		}
	});
	it("accepts an exact 90-day half-open UTC interval", () => {
		expect(usagePeriod("2026-07-21T00:00", "2026-10-19T00:00")).toEqual({
			from: "2026-07-21T00:00:00.000Z",
			to: "2026-10-19T00:00:00.000Z",
		});
	});
	it.each([
		["2026-10-19T00:00", "2026-10-19T00:00"],
		["2026-10-20T00:00", "2026-10-19T00:00"],
		["2026-07-20T23:59", "2026-10-19T00:00"],
		["", "2026-10-19T00:00"],
		["2026-02-30T00:00", "2026-03-02T00:00"],
	])("rejects invalid interval %s to %s", (from, to) => {
		expect(usagePeriod(from, to)).toBeNull();
	});
});

describe("usage requests", () => {
	it("sends exact scoped period, limit and cursor and preserves missing accounting values", async () => {
		const first = await readUsage("team-a");
		expect(first.items[0]).toMatchObject({
			knownCost: null,
			latencyMs: null,
			tokens: { input: null, output: null },
		});
		expect(first.items[0]).not.toHaveProperty("reservedCost");
		expect(first.items[0]?.tokens.reasoning).toBe(9);
		expect(Object.fromEntries(paths[0]?.searchParams ?? [])).toEqual({
			...period,
			limit: "50",
			teamId: "team-a",
		});
		expect((await readUsage("team-a", first.nextCursor)).nextCursor).toBeNull();
		expect(paths[1]?.searchParams.get("cursor")).toBe("usage-2");
	});
	it("omits team filter for the organization and does not carry an old cursor to a new scope", async () => {
		await readUsage("team-a", "usage-2");
		await readUsage();
		expect(paths[1]?.searchParams.has("teamId")).toBe(false);
		expect(paths[1]?.searchParams.has("cursor")).toBe(false);
	});
	it.each(["owner", "admin"] as const)("allows %s reads", async (role) => {
		await expect(
			loadUsage(
				config,
				session,
				{ ...member, role },
				"",
				period,
				null,
				signal(),
			),
		).resolves.toHaveProperty("items");
	});
	it.each([
		{ ...member, role: "member" as const },
		{ ...member, enabled: false },
	])("blocks unauthorized memberships before HTTP", async (actor) => {
		await expect(
			loadUsage(config, session, actor, "", period, null, signal()),
		).rejects.toMatchObject({ status: 403 });
		expect(paths).toHaveLength(0);
	});
	it.each(["foreign", "foreign-team", "invalid", "forbidden", "error"])(
		"rejects %s without fabricating empty rows",
		async (value) => {
			mode = value;
			await expect(readUsage("team-a")).rejects.toBeDefined();
		},
	);
	it("distinguishes a successful empty page from 503", async () => {
		mode = "empty";
		expect((await readUsage()).items).toEqual([]);
		mode = "error";
		await expect(readUsage()).rejects.toMatchObject({
			status: 503,
			code: "usage_unavailable",
		});
	});
	it("rejects a repeated continuation", async () => {
		mode = "cycle";
		await expect(readUsage("", "usage-2")).rejects.toMatchObject({
			code: "invalid_cursor",
		});
	});
	it("aborts an in-flight response", async () => {
		mode = "delayed";
		const controller = new AbortController();
		const pending = loadUsage(
			config,
			session,
			member,
			"",
			period,
			null,
			controller.signal,
		);
		setTimeout(() => controller.abort(), 20);
		await expect(pending).rejects.toMatchObject({ name: "AbortError" });
	});
	it("renders the real period form and loading rather than synthetic rows", () => {
		const html = renderToStaticMarkup(
			<Usage
				config={config}
				session={session}
				context={context}
				teamId=""
				onSessionExpired={() => {}}
			/>,
		);
		expect(html).toContain('type="datetime-local"');
		expect(html).toContain("기간 적용");
		expect(html).toContain("사용 내역 확인 중");
		expect(html).not.toContain("<table");
	});
	it("denies the direct member page", () => {
		const html = renderToStaticMarkup(
			<Usage
				config={config}
				session={session}
				context={{ ...context, membership: { ...member, role: "member" } }}
				teamId=""
				onSessionExpired={() => {}}
			/>,
		);
		expect(html).toContain("접근 권한이 없습니다");
		expect(html).not.toContain("기간 적용");
	});
});

describe("admin page session failures", () => {
	it.each(["models", "usage"])(
		"preserves HTTP 401 for %s session expiry",
		async (page) => {
			mode = "unauthorized";
			const pending =
				page === "models"
					? loadModels(config, session, "org-a", signal())
					: readUsage();
			await expect(pending).rejects.toMatchObject({
				name: "GatewayError",
				status: 401,
			});
			expect(paths).toHaveLength(1);
		},
	);
	it.each(["models", "usage"])(
		"rejects locally expired session before %s API access",
		async (page) => {
			const expired = { ...session, expiresAt: 0 };
			const pending =
				page === "models"
					? loadModels(config, expired, "org-a", signal())
					: loadUsage(config, expired, member, "", period, null, signal());
			await expect(pending).rejects.toBeInstanceOf(SessionError);
			expect(paths).toHaveLength(0);
		},
	);
});
