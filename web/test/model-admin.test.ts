import { once } from "node:events";
import { createServer } from "node:http";
import { afterAll, beforeAll, beforeEach, describe, expect, it } from "vitest";
import { loadUnresolvedAttempts, resolveAttempt } from "../src/api/attempts";
import { reloadBudget } from "../src/api/budgets";
import type { Membership } from "../src/api/client";
import type { AppConfig } from "../src/api/config";
import { type ModelFields, saveModel } from "../src/api/models";
import {
	dollarsToMicrodollars,
	type Policy,
	savePolicy,
} from "../src/api/playground";
import { positiveInteger } from "../src/pages/Models";

const actor: Membership = {
	orgId: "org-test",
	userSub: "owner",
	role: "owner",
	enabled: true,
	version: 1,
	teamMemberships: [],
};
const session = {
	accessToken: "synthetic-test-session",
	expiresAt: Date.now() + 600000,
};
const fields: ModelFields = {
	alias: "synthetic-model",
	provider: "openai",
	providerModelId: "synthetic-model-id",
	contextTokenCeiling: 10000,
	outputTokenCeiling: 100,
	maxInputMicrodollarsPerMillion: 1,
	maxOutputMicrodollarsPerMillion: 2,
	maxFixedMicrodollars: 0,
	maxRequestMicrodollars: 10,
	priceVersion: 1,
	priceDate: "2026-10-20",
	standardPricing: null,
};
const attempt = {
	orgId: actor.orgId,
	attemptId: "synthetic-unknown-only",
	model: fields.alias,
	revision: 4,
	status: "unknown" as const,
	knownCost: null,
	reservedCost: 10,
};
const policy: Policy = {
	orgId: actor.orgId,
	scope: "organization",
	subjectId: actor.orgId,
	monthlyBudgetMicrodollars: 10,
	rpm: null,
	version: 2,
};
let config: AppConfig;
let mode = "normal";
let requests: {
	method: string;
	path: string;
	body: Record<string, unknown>;
}[] = [];
const server = createServer(async (req, res) => {
	const chunks: Buffer[] = [];
	for await (const chunk of req) chunks.push(Buffer.from(chunk));
	const body = chunks.length
		? JSON.parse(Buffer.concat(chunks).toString())
		: {};
	requests.push({ method: req.method ?? "", path: req.url ?? "", body });
	res.setHeader("content-type", "application/json");
	if (
		(mode === "conflict" && req.method === "PATCH") ||
		mode === "enable-unready"
	) {
		res.writeHead(mode === "conflict" ? 409 : 503).end(
			JSON.stringify({
				error: {
					code:
						mode === "conflict"
							? "version_conflict"
							: "verification_unavailable",
				},
			}),
		);
		return;
	}
	if (req.url?.includes("/policies")) {
		res.end(
			JSON.stringify({
				items: [{ ...policy, version: 3, monthlyBudgetMicrodollars: 20 }],
				nextCursor: null,
			}),
		);
		return;
	}
	if (req.url?.includes("/balance")) {
		res.end(
			JSON.stringify({
				limit: 20,
				used: 3,
				reserved: 4,
				available: 13,
				revision: 5,
			}),
		);
		return;
	}
	if (req.url?.includes("/unresolved")) {
		res.end(
			JSON.stringify({
				items: req.url.includes("cursor=") ? [attempt] : [],
				nextCursor: req.url.includes("cursor=") ? null : "second",
			}),
		);
		return;
	}
	if (req.url?.includes("/resolve")) {
		res.end(
			JSON.stringify({
				...attempt,
				status: "settled",
				revision: 5,
				knownCost: body.knownCost,
			}),
		);
		return;
	}
	res.end(
		JSON.stringify({
			...fields,
			...body,
			orgId: mode === "foreign" ? "foreign" : actor.orgId,
			alias: fields.alias,
			enabled: body.enabled ?? false,
			version: req.method === "POST" ? 1 : 2,
			verificationStatus: "unverified",
			secret: "response-secret-must-be-discarded",
			verification: { fingerprint: "internal-proof" },
			credentialReference: "internal-reference",
		}),
	);
});
beforeAll(async () => {
	server.listen(0, "127.0.0.1");
	await once(server, "listening");
	const address = server.address();
	if (!address || typeof address === "string")
		throw new Error("server address");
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
	requests = [];
});
const signal = () => new AbortController().signal;
describe("model management over local HTTP", () => {
	it.each(["bedrock", "openai", "anthropic", "gemini", "openrouter"] as const)(
		"creates %s disabled without a client proof and strips credential response",
		async (provider) => {
			const result = await saveModel(
				config,
				session,
				actor.orgId,
				null,
				{
					...fields,
					provider,
					...(provider === "bedrock" ? {} : { secret: "synthetic-write-only" }),
				},
				signal(),
			);
			expect(requests[0]?.body).toMatchObject({
				provider,
				enabled: false,
				credentialReference: null,
			});
			expect(requests[0]?.body).not.toHaveProperty("verification");
			expect(result.enabled).toBe(false);
			expect(JSON.stringify(result)).not.toMatch(
				/response-secret|internal-proof|internal-reference|credentialReference|"secret"/,
			);
		},
	);
	it("fences edits, disable and enable with the last response version", async () => {
		const current = await saveModel(
			config,
			session,
			actor.orgId,
			null,
			fields,
			signal(),
		);
		await saveModel(
			config,
			session,
			actor.orgId,
			current,
			{ ...fields, outputTokenCeiling: 200 },
			signal(),
		);
		expect(requests[1]?.body).toMatchObject({
			expectedVersion: 1,
			outputTokenCeiling: 200,
		});
		expect(requests[1]?.body).not.toHaveProperty("alias");
		await saveModel(
			config,
			session,
			actor.orgId,
			current,
			{ enabled: false },
			signal(),
		);
		expect(requests[2]?.body).toEqual({ enabled: false, expectedVersion: 1 });
		mode = "enable-unready";
		await expect(
			saveModel(
				config,
				session,
				actor.orgId,
				current,
				{ enabled: true },
				signal(),
			),
		).rejects.toMatchObject({ code: "verification_unavailable" });
		expect(requests).toHaveLength(4);
	});
	it("rejects a cross-organization response", async () => {
		mode = "foreign";
		await expect(
			saveModel(config, session, actor.orgId, null, fields, signal()),
		).rejects.toMatchObject({ code: "invalid_scope" });
	});
	it.each(["0", "-1", "1.2", "1e3", " 3", "9007199254740992"])(
		"rejects unsafe integer %s",
		(value) => {
			expect(() => positiveInteger(value)).toThrow();
		},
	);
	it("preserves exact microUSD and positive token integer values", () => {
		expect(dollarsToMicrodollars("0.000001")).toBe(1);
		expect(positiveInteger("8192")).toBe(8192);
		expect(() => dollarsToMicrodollars("0.0000001")).toThrow();
	});
});
describe("owner attempt adjustment", () => {
	it("loads every page and submits only explicit cost and evidence with revision", async () => {
		expect(
			await loadUnresolvedAttempts(config, session, actor, signal()),
		).toEqual([attempt]);
		expect(requests[1]?.path).toContain("cursor=second");
		const result = await resolveAttempt(
			config,
			session,
			actor,
			attempt,
			{ knownCost: 1, reason: "확인", evidenceReference: "test-receipt" },
			signal(),
		);
		expect(requests[2]?.body).toEqual({
			knownCost: 1,
			reason: "확인",
			evidenceReference: "test-receipt",
			expectedRevision: 4,
		});
		expect(result.status).toBe("settled");
	});
	it.each(["admin", "member"] as const)(
		"rejects %s before HTTP",
		async (role) => {
			await expect(
				loadUnresolvedAttempts(config, session, { ...actor, role }, signal()),
			).rejects.toMatchObject({ status: 403 });
			expect(requests).toHaveLength(0);
		},
	);
	it("does not resolve dispatched or missing evidence", async () => {
		await expect(
			resolveAttempt(
				config,
				session,
				actor,
				{ ...attempt, status: "dispatched" },
				{ knownCost: 0, reason: "확인", evidenceReference: "ref" },
				signal(),
			),
		).rejects.toBeDefined();
		await expect(
			resolveAttempt(
				config,
				session,
				actor,
				attempt,
				{ knownCost: 0, reason: " ", evidenceReference: "ref" },
				signal(),
			),
		).rejects.toBeDefined();
		expect(requests).toHaveLength(0);
	});
});
describe("budget conflict refresh", () => {
	it("reads latest policy and balance after 409 without replaying a write", async () => {
		mode = "conflict";
		await expect(
			savePolicy(config, session, actor, policy, 30, signal()),
		).rejects.toMatchObject({ status: 409 });
		const latest = await reloadBudget(config, session, actor, policy, signal());
		expect(latest.policy.version).toBe(3);
		expect(latest.balance).toMatchObject({
			limit: 20,
			reserved: 4,
			available: 13,
		});
		expect(requests.map((item) => item.method)).toEqual([
			"PATCH",
			"GET",
			"GET",
		]);
	});
});
