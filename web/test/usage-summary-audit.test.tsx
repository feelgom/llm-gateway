import { once } from "node:events";
import { createServer } from "node:http";
import { renderToStaticMarkup } from "react-dom/server";
import { afterAll, beforeAll, beforeEach, describe, expect, it } from "vitest";
import { loadAudit } from "../src/api/audit";
import type { Membership } from "../src/api/client";
import type { AppConfig } from "../src/api/config";
import { loadUsageSummary, summarySchema } from "../src/api/dashboard";
import { kstTime, loadUsage, recentUsagePeriod } from "../src/api/usage";
import { UsageSummaryView } from "../src/components/UsageSummary";

const member: Membership = {
	orgId: "org-a",
	userSub: "actor",
	role: "owner",
	enabled: true,
	version: 1,
	teamMemberships: [],
};
const session = { accessToken: "synthetic", expiresAt: Date.now() + 600000 };
const period = {
	from: "2026-10-01T00:00:00.000Z",
	to: "2026-10-08T00:00:00.000Z",
};
const tokens = {
	input: null,
	output: null,
	cacheRead: null,
	cacheWrite: null,
	reasoning: null,
};
const metrics = {
	requestCount: 2,
	unknownCount: 2,
	knownCostMicrodollars: null,
	errorCount: 1,
	errorRate: 0.5,
	tokens,
	unknownTokens: {
		input: 2,
		output: 2,
		cacheRead: 2,
		cacheWrite: 2,
		reasoning: 2,
	},
	latencySampleCount: 1,
	latencyP50Ms: 22,
	latencyP95Ms: 22,
	asOf: "2026-10-02T15:00:00Z",
};
const audit = {
	eventId: "event-a",
	orgId: "org-a",
	actorUserSub: "actor",
	action: "key_created",
	targetId: "key-a",
	createdAt: "2026-10-02T15:00:00Z",
	before: null,
	after: { version: 1 },
	reason: null,
	evidenceReference: null,
};
let mode = "normal";
let paths: URL[] = [];
let config: AppConfig;
const server = createServer((req, res) => {
	const url = new URL(req.url ?? "/", "http://localhost");
	paths.push(url);
	res.setHeader("Content-Type", "application/json");
	if (["401", "403", "400", "503"].includes(mode)) {
		res
			.writeHead(Number(mode))
			.end(JSON.stringify({ error: { code: "invalid_request" } }));
		return;
	}
	let body: unknown;
	if (url.pathname.endsWith("/audit"))
		body = {
			items:
				mode === "empty"
					? []
					: [{ ...audit, orgId: mode === "foreign" ? "org-b" : "org-a" }],
			nextCursor: mode === "cycle" ? "same" : null,
		};
	else if (url.pathname.endsWith("/requests"))
		body = {
			items: [
				{
					attemptId: "attempt-a",
					requestId: "request-a",
					orgId: "org-a",
					teamId: "team-a",
					keyId: mode === "foreign" ? "key-b" : "key-a",
					model: "model",
					provider: "gemini",
					createdAt: audit.createdAt,
					status: "unknown",
					tokens: { ...tokens, cacheRead: 8, reasoning: 9 },
					knownCost: null,
					latencyMs: null,
					errorCode: null,
				},
			],
			nextCursor: null,
		};
	else
		body = {
			...metrics,
			...period,
			orgId: mode === "foreign" ? "org-b" : "org-a",
			teamId:
				mode === "foreign-team" ? "team-b" : url.searchParams.get("teamId"),
			keyId: mode === "foreign-key" ? "key-b" : url.searchParams.get("keyId"),
			queriedAt: "2026-10-09T00:00:00Z",
			daily: [{ ...metrics, date: mode === "invalid" ? "bad" : "2026-10-03" }],
			...(mode === "foreign-period" ? { from: "2026-09-01T00:00:00Z" } : {}),
		};
	if (mode === "delayed") setTimeout(() => res.end(JSON.stringify(body)), 100);
	else res.end(JSON.stringify(body));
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
const summary = () =>
	loadUsageSummary(
		config,
		session,
		member,
		"team-a",
		period,
		signal(),
		"key-a",
	);

describe("usage summary and audit over loopback HTTP", () => {
	it("sends summary scope and preserves all-unknown values and real sample counts", async () => {
		const data = await summary();
		expect(Object.fromEntries(paths[0]?.searchParams ?? [])).toEqual({
			...period,
			teamId: "team-a",
			keyId: "key-a",
		});
		expect(data).toMatchObject({
			knownCostMicrodollars: null,
			tokens,
			unknownTokens: { reasoning: 2 },
			latencyP95Ms: 22,
			latencySampleCount: 1,
		});
		const html = renderToStaticMarkup(<UsageSummaryView data={data} />);
		expect(html).toContain("미확정");
		expect(html).toContain("미집계 요청 2");
		expect(html).toContain("데이터 최종 갱신");
		expect(html).toContain("조회 시각");
		expect(html).toContain("일별 집계");
		expect(html).not.toContain("<rect");
	});
	it("renders partial known daily cost and an accessible alternative without summing token categories", async () => {
		const original = await summary();
		const data = summarySchema.parse({
			...original,
			knownCostMicrodollars: 1250000,
			tokens: { ...tokens, input: 10, cacheRead: 8 },
			daily: [{ ...original.daily[0], knownCostMicrodollars: 1250000 }],
		});
		const html = renderToStaticMarkup(<UsageSummaryView data={data} />);
		expect(html).toContain("1.250000");
		expect(html).toContain("<rect");
		expect(html).toContain('scope="row"');
		expect(html).toContain("범주는 겹칠 수 있어 합산하지 않습니다");
	});
	it("renders empty data and zero latency samples without inventing freshness or rates", async () => {
		const original = await summary();
		const data = summarySchema.parse({
			...original,
			requestCount: 0,
			unknownCount: 0,
			errorCount: 0,
			errorRate: null,
			asOf: null,
			latencySampleCount: 0,
			latencyP50Ms: null,
			latencyP95Ms: null,
			daily: [],
		});
		const html = renderToStaticMarkup(<UsageSummaryView data={data} />);
		expect(html).toContain("조회된 사용량이 없습니다");
		expect(html).toContain("기록 없음");
		expect(html).toContain("집계 없음");
		expect(html).not.toContain("<svg");
	});
	it.each([
		"foreign",
		"foreign-team",
		"foreign-key",
		"foreign-period",
		"invalid",
	])("rejects %s summary", async (value) => {
		mode = value;
		await expect(summary()).rejects.toBeDefined();
	});
	it.each(["400", "401", "403", "503"])(
		"preserves HTTP %s instead of zero metrics or empty audit",
		async (value) => {
			mode = value;
			await expect(summary()).rejects.toMatchObject({ status: Number(value) });
			await expect(
				loadAudit(config, session, member, period, null, signal()),
			).rejects.toMatchObject({ status: Number(value) });
		},
	);
	it("keeps audit organization-only and carries its own cursor", async () => {
		const result = await loadAudit(
			config,
			session,
			member,
			period,
			"audit-page",
			signal(),
		);
		expect(result.items[0]?.after).toEqual({ version: 1 });
		expect(Object.fromEntries(paths[0]?.searchParams ?? [])).toEqual({
			...period,
			limit: "50",
			cursor: "audit-page",
		});
		expect(paths[0]?.pathname).toBe("/admin/organizations/org-a/audit");
	});
	it.each(["foreign", "cycle"])("rejects %s audit", async (value) => {
		mode = value;
		await expect(
			loadAudit(config, session, member, period, "same", signal()),
		).rejects.toBeDefined();
	});
	it("accepts actual empty audit", async () => {
		mode = "empty";
		expect(
			await loadAudit(config, session, member, period, null, signal()),
		).toEqual({ items: [], nextCursor: null });
	});
	it("sends request key filter and preserves cache/reasoning", async () => {
		const page = await loadUsage(
			config,
			session,
			member,
			"team-a",
			period,
			null,
			signal(),
			"key-a",
		);
		expect(paths[0]?.searchParams.get("keyId")).toBe("key-a");
		expect(page.items[0]?.tokens).toMatchObject({ cacheRead: 8, reasoning: 9 });
		mode = "foreign";
		await expect(
			loadUsage(
				config,
				session,
				member,
				"team-a",
				period,
				null,
				signal(),
				"key-a",
			),
		).rejects.toMatchObject({ code: "invalid_scope" });
	});
	it("aborts an in-flight old-scope summary and independently loads the new scope", async () => {
		mode = "delayed";
		const controller = new AbortController();
		const pending = loadUsageSummary(
			config,
			session,
			member,
			"team-old",
			period,
			controller.signal,
		);
		const rejected = expect(pending).rejects.toMatchObject({
			name: "AbortError",
		});
		await once(server, "request");
		controller.abort();
		mode = "normal";
		expect((await summary()).teamId).toBe("team-a");
		await rejected;
	});
	it("aborts an in-flight audit without publishing its old page", async () => {
		mode = "delayed";
		const controller = new AbortController();
		const pending = loadAudit(
			config,
			session,
			member,
			period,
			"old",
			controller.signal,
		);
		const rejected = expect(pending).rejects.toMatchObject({
			name: "AbortError",
		});
		await once(server, "request");
		controller.abort();
		await rejected;
	});
	it("denies member access before issuing HTTP requests", async () => {
		const restricted = { ...member, role: "member" } as const;
		await expect(
			loadUsageSummary(config, session, restricted, "", period, signal()),
		).rejects.toMatchObject({ status: 403 });
		await expect(
			loadAudit(config, session, restricted, period, null, signal()),
		).rejects.toMatchObject({ status: 403 });
		expect(paths).toEqual([]);
	});
	it("uses exact UTC durations and displays the next KST calendar day", () => {
		for (const days of [7, 30, 90]) {
			const value = recentUsagePeriod(days);
			expect(Date.parse(value.to) - Date.parse(value.from)).toBe(
				days * 86400000,
			);
		}
		expect(kstTime("2026-10-02T15:00:00Z")).toContain("2026. 10. 3.");
	});
});
