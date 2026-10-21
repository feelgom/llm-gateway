import { once } from "node:events";
import { createServer } from "node:http";
import { renderToStaticMarkup } from "react-dom/server";
import { afterAll, beforeAll, beforeEach, expect, it } from "vitest";
import type { AppConfig } from "../src/api/config";
import { managementApi, managementMessage } from "../src/api/management";
import { GatewayError } from "../src/api/playground";
import { OrganizationManagement } from "../src/pages/OrganizationManagement";

const member = {
	orgId: "org-a",
	userSub: "actor",
	role: "owner" as const,
	enabled: true,
	version: 3,
	teamMemberships: [],
};
const org = { orgId: "org-a", name: "조직", enabled: true, version: 4 };
const session = { accessToken: "synthetic", expiresAt: Date.now() + 600000 };
let status = 200;
let code = "version_conflict";
let count = 0;
let body: {
	userSub?: string;
	teamMemberships?: { expectedVersion?: number }[];
	[key: string]: unknown;
} = {};
let cross = false;
let config: AppConfig;
const server = createServer(async (req, res) => {
	count++;
	const chunks: Buffer[] = [];
	for await (const part of req) chunks.push(Buffer.from(part));
	body = chunks.length ? JSON.parse(Buffer.concat(chunks).toString()) : {};
	res.setHeader("content-type", "application/json");
	if (status !== 200) {
		res.writeHead(status).end(JSON.stringify({ error: { code } }));
		return;
	}
	let value: unknown = req.url?.includes("/members")
		? { ...member, ...body }
		: req.url?.includes("/teams")
			? { ...org, teamId: "team-a", enabled: false, ...body }
			: { ...org, ...body };
	if (req.url?.includes("/members") && Array.isArray(body.teamMemberships))
		value = {
			...member,
			...body,
			teamMemberships: body.teamMemberships.map((t) => ({
				...t,
				version: t.expectedVersion ?? 1,
			})),
		};
	if (cross) value = { ...org, teamId: "team-a", orgId: "org-b" };
	if (req.method === "GET" && /\/(teams|members)/.test(req.url ?? ""))
		value = { items: [value], nextCursor: null };
	res.end(JSON.stringify(value));
});
beforeAll(async () => {
	server.listen(0, "127.0.0.1");
	await once(server, "listening");
	const address = server.address();
	if (!address || typeof address === "string") throw new Error("address");
	config = { apiBaseUrl: `http://127.0.0.1:${address.port}` } as AppConfig;
});
afterAll(() => server.close());
beforeEach(() => {
	status = 200;
	code = "version_conflict";
	count = 0;
	cross = false;
});
function api() {
	return managementApi(config, session, "org-a", new AbortController().signal);
}
it("loads disabled teams independently of active context", async () => {
	expect((await api().teams())[0]?.enabled).toBe(false);
});
it("sends exact membership and embedded versions for an explicit edit", async () => {
	await api().saveMember("actor", {
		expectedVersion: 3,
		role: "admin",
		enabled: false,
		teamMemberships: [
			{ teamId: "team-a", enabled: false, isAdmin: false, expectedVersion: 8 },
		],
	});
	expect(body).toEqual({
		expectedVersion: 3,
		role: "admin",
		enabled: false,
		teamMemberships: [
			{ teamId: "team-a", enabled: false, isAdmin: false, expectedVersion: 8 },
		],
	});
	expect(count).toBe(1);
});
it("assigns an existing subject and creates named resources", async () => {
	await api().saveMember(
		"actor",
		{ role: "member", teamMemberships: [] },
		true,
	);
	expect(body.userSub).toBe("actor");
	await api().saveTeam(null, { name: "새 팀" });
	expect(body).toEqual({ name: "새 팀" });
	await api().createOrganization("새 조직");
	expect(body).toEqual({ name: "새 조직" });
});
it.each([401, 403, 409])(
	"preserves HTTP %i and never retries mutation",
	async (denial) => {
		status = denial;
		await expect(
			api().saveOrganization({ name: "변경", expectedVersion: 4 }),
		).rejects.toMatchObject({ status: denial });
		expect(count).toBe(1);
	},
);
it("provides actionable final-owner guidance", () => {
	expect(managementMessage(new GatewayError("last_owner", 409))).toContain(
		"다른 구성원을 소유자로 지정",
	);
});
it("rejects cross-organization pages and responses", async () => {
	cross = true;
	await expect(api().teams()).rejects.toMatchObject({ code: "invalid_scope" });
	await expect(
		api().saveTeam("team-a", { expectedVersion: 1, name: "x" }),
	).rejects.toMatchObject({ code: "invalid_scope" });
});
it("aborted request cannot mutate", async () => {
	const controller = new AbortController();
	controller.abort();
	await expect(
		managementApi(config, session, "org-a", controller.signal).saveOrganization(
			{ expectedVersion: 4, name: "x" },
		),
	).rejects.toBeDefined();
	expect(count).toBe(0);
});
it("hides management from ordinary members", () => {
	expect(
		renderToStaticMarkup(
			<OrganizationManagement
				config={config}
				session={session}
				member={{ ...member, role: "member" }}
				onReload={async () => {}}
				onSessionExpired={() => {}}
			/>,
		),
	).toContain("관리 권한이 없습니다");
});
