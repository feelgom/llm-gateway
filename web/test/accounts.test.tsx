import { once } from "node:events";
import { createServer } from "node:http";
import { renderToStaticMarkup } from "react-dom/server";
import { afterAll, beforeAll, beforeEach, describe, expect, it } from "vitest";
import type { Membership } from "../src/api/client";
import type { AppConfig } from "../src/api/config";
import {
	createAccountKey,
	dollarsToMicrodollars,
	editAccountKey,
	gatewayMessage,
	loadMembers,
	loadPolicies,
	loadPolicyBalance,
	microdollarsToDollars,
	type Policy,
	savePolicy,
} from "../src/api/playground";
import { Accounts } from "../src/pages/Accounts";

const actor: Membership = {
	orgId: "org-a",
	userSub: "actor",
	role: "owner",
	enabled: true,
	version: 7,
	teamMemberships: [],
};
const target: Membership = {
	...actor,
	userSub: "target",
	role: "member",
	version: 13,
	name: null,
	email: "target@example.test",
	teamMemberships: [
		{ teamId: "team-a", enabled: true, isAdmin: false, version: 1 },
	],
};
const session = { accessToken: "synthetic", expiresAt: Date.now() + 600000 };
const fields = {
	name: "target key",
	allowedModels: ["model-a", "model-b"],
	expiresAt: "2099-01-01T00:00:00Z",
};
const key = {
	...fields,
	orgId: "org-a",
	keyId: "key-a",
	teamId: "team-a",
	ownerUserSub: "target",
	enabled: true,
	policyVersion: 1,
	version: 3,
};
const policy: Policy = {
	orgId: "org-a",
	scope: "account",
	subjectId: "target",
	monthlyBudgetMicrodollars: null,
	rpm: null,
	version: 0,
};
let mode = "normal";
let requests = 0;
let body: Record<string, unknown> = {};
let config: AppConfig;
const server = createServer(async (req, res) => {
	requests++;
	const parts: Buffer[] = [];
	for await (const part of req) parts.push(Buffer.from(part));
	if (parts.length) body = JSON.parse(Buffer.concat(parts).toString());
	res.setHeader("content-type", "application/json");
	if (mode !== "cached") res.setHeader("cache-control", "no-store");
	if (mode === "conflict") {
		res
			.writeHead(409)
			.end(JSON.stringify({ error: { code: "version_conflict" } }));
		return;
	}
	if (req.url?.includes("members")) {
		res.end(
			JSON.stringify({
				items: req.url.includes("cursor=")
					? [{ ...target, orgId: mode === "cross-org" ? "org-b" : "org-a" }]
					: [],
				nextCursor: req.url.includes("cursor=") ? null : "next",
			}),
		);
		return;
	}
	if (req.url?.includes("policies")) {
		res.end(
			JSON.stringify(
				req.method === "PATCH"
					? {
							...policy,
							...body,
							version: 1,
							subjectId: mode === "cross-scope" ? "other" : "target",
						}
					: { items: [policy], nextCursor: null },
			),
		);
		return;
	}
	if (req.url?.includes("balance")) {
		body = { url: req.url };
		res.end(
			JSON.stringify({
				limit: null,
				used: 1,
				reserved: 2,
				available: null,
				revision: 1,
			}),
		);
		return;
	}
	res.end(
		JSON.stringify({
			...key,
			ownerUserSub: mode === "cross-owner" ? "other" : "target",
			...(req.method === "POST" ? { secret: "one-time-synthetic" } : {}),
		}),
	);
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
	requests = 0;
	body = {};
});
const signal = () => new AbortController().signal;
describe("account administration", () => {
	it("keeps actor and target membership versions separate", async () => {
		const result = await createAccountKey(
			config,
			session,
			actor,
			target,
			"team-a",
			fields,
			signal(),
		);
		expect(body).toMatchObject({
			expectedVersion: 7,
			targetMembershipVersion: 13,
			ownerUserSub: "target",
		});
		expect(result.secret).toBe("one-time-synthetic");
	});
	it("edits metadata with key version and no ownership fields", async () => {
		await editAccountKey(config, session, actor, key, fields, signal());
		expect(body).toEqual({ ...fields, expectedVersion: 3 });
	});
	it.each(["cross-owner", "cached"])(
		"rejects %s secret response",
		async (value) => {
			mode = value;
			await expect(
				createAccountKey(
					config,
					session,
					actor,
					target,
					"team-a",
					fields,
					signal(),
				),
			).rejects.toBeDefined();
		},
	);
	it("rejects edited metadata for another owner", async () => {
		mode = "cross-owner";
		await expect(
			editAccountKey(config, session, actor, key, fields, signal()),
		).rejects.toMatchObject({ code: "invalid_scope" });
	});
	it("loads members past an empty page and preserves optional identity", async () => {
		expect(await loadMembers(config, session, actor, signal())).toEqual([
			target,
		]);
		expect(requests).toBe(2);
	});
	it("rejects foreign organization members", async () => {
		mode = "cross-org";
		await expect(
			loadMembers(config, session, actor, signal()),
		).rejects.toMatchObject({ code: "invalid_scope" });
	});
	it("blocks member route and requests", async () => {
		const member = { ...actor, role: "member" as const };
		expect(
			renderToStaticMarkup(
				<Accounts
					config={config}
					session={session}
					member={member}
					teamId="team-a"
				/>,
			),
		).toContain("계정 관리 권한이 없습니다");
		await expect(
			loadMembers(config, session, member, signal()),
		).rejects.toMatchObject({ status: 403 });
		expect(requests).toBe(0);
	});
	it("blocks all admin policy requests before HTTP", async () => {
		const admin = { ...actor, role: "admin" as const };
		for (const pending of [
			loadPolicies(config, session, admin, signal()),
			loadPolicyBalance(config, session, admin, policy, signal()),
			savePolicy(config, session, admin, policy, 1, signal()),
		])
			await expect(pending).rejects.toMatchObject({ status: 403 });
		expect(requests).toBe(0);
	});
	it("preserves unlimited rpm and initial account version", async () => {
		await savePolicy(config, session, actor, policy, 100001, signal());
		expect(body).toEqual({
			scope: "account",
			subjectId: "target",
			rpm: null,
			expectedVersion: 0,
			monthlyBudgetMicrodollars: 100001,
		});
	});
	it("preserves existing rpm when editing a budget", async () => {
		await savePolicy(
			config,
			session,
			actor,
			{ ...policy, version: 3, rpm: 17 },
			100001,
			signal(),
		);
		expect(body).toMatchObject({ rpm: 17, expectedVersion: 3 });
	});
	it("requests the exact balance scope", async () => {
		await loadPolicyBalance(config, session, actor, policy, signal());
		expect(body).toEqual({
			url: "/admin/organizations/org-a/balance?scope=account&subjectId=target",
		});
	});
	it("rejects cross-scope policy writes", async () => {
		mode = "cross-scope";
		await expect(
			savePolicy(config, session, actor, policy, 1, signal()),
		).rejects.toMatchObject({ code: "invalid_scope" });
	});
	it("does not retry conflict and explains reload", async () => {
		mode = "conflict";
		const failure = await savePolicy(
			config,
			session,
			actor,
			policy,
			1,
			signal(),
		).catch((error) => error);
		expect(requests).toBe(1);
		expect(gatewayMessage(failure)).toContain("새로고침");
	});
	it("rejects unlimited organization before HTTP", async () => {
		await expect(
			savePolicy(
				config,
				session,
				actor,
				{ ...policy, scope: "organization", subjectId: "org-a" },
				null,
				signal(),
			),
		).rejects.toBeDefined();
		expect(requests).toBe(0);
	});
	it("aborted work never returns a secret", async () => {
		const controller = new AbortController();
		controller.abort();
		await expect(
			createAccountKey(
				config,
				session,
				actor,
				target,
				"team-a",
				fields,
				controller.signal,
			),
		).rejects.toMatchObject({ name: "AbortError" });
		expect(requests).toBe(0);
	});
});
describe("exact USD conversion", () => {
	it.each([
		["0", 0],
		["0.000001", 1],
		["0.100001", 100001],
		["9007199254.740991", Number.MAX_SAFE_INTEGER],
	])("converts %s exactly", (value, expected) => {
		expect(dollarsToMicrodollars(value)).toBe(expected);
		expect(dollarsToMicrodollars(microdollarsToDollars(expected))).toBe(
			expected,
		);
	});
	it.each([
		"",
		"-1",
		"1e3",
		"NaN",
		"1.0000001",
		"9007199254.740992",
		" 1",
		"1.",
	])("rejects %s", (value) => {
		expect(() => dollarsToMicrodollars(value)).toThrow();
	});
});
