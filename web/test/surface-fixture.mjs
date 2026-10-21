// Synthetic HTTP boundary for Task7 UI QA; never packaged in web/dist.
import assert from "node:assert/strict";
import { createHash, randomBytes } from "node:crypto";
import { readFile, writeFile } from "node:fs/promises";
import { createServer } from "node:http";
import { dirname, resolve } from "node:path";
import { fileURLToPath } from "node:url";

const dist = resolve(dirname(fileURLToPath(import.meta.url)), "../dist");
const output = process.argv[2];
assert(output, "Evidence directory required");
const token = randomBytes(24).toString("hex");
const secret = `sk-gw-${randomBytes(32).toString("hex")}`;
const member = (orgId) => ({
	orgId,
	userSub: "synthetic-owner",
	role: fixtureRole,
	enabled: true,
	version: 7,
	teamMemberships: ["team-a", "team-b"].map((teamId) => ({
		teamId,
		enabled: true,
		isAdmin: true,
		version: 2,
	})),
});
let fixtureRole = "owner";
let profile = { name: "헤더 검증 사용자", email: "header.qa@example.test" };
let base = "";
const policies = new Map();
const managementRows = new Map();
let challenge = "";
let mode = "normal";
const keys = [];
const held = new Set();
const observations = {
	synthetic: true,
	creates: 0,
	edits: 0,
	policyReads: 0,
	policyWrites: 0,
	revokes: 0,
	chats: 0,
	models: 0,
	disconnects: 0,
	invalidContracts: 0,
	keyWrites: [],
	adminReads: [],
};
const json = (res, value, status = 200) => {
	res
		.writeHead(status, {
			"content-type": "application/json",
			"cache-control": "no-store",
		})
		.end(JSON.stringify(value));
};
const failure = (res, code, status) =>
	json(
		res,
		{ error: { code, message: code, type: "gateway_error", param: null } },
		status,
	);
const server = createServer(async (req, res) => {
	try {
		const url = new URL(req.url, base);
		const chunks = [];
		for await (const chunk of req) chunks.push(chunk);
		const body = Buffer.concat(chunks).toString();
		if (url.pathname === "/__fixture/state") {
			if (req.method === "POST") {
				const settings = JSON.parse(body);
				mode = settings.mode ?? mode;
				if (settings.role) fixtureRole = settings.role;
				if (settings.profile) profile = settings.profile;
				if (settings.seedKeys) keys.push(...settings.seedKeys);
				if (mode === "release") {
					for (const finish of held) finish();
					held.clear();
					mode = "normal";
				}
			}
			json(res, { ...observations, mode, held: held.size });
			return;
		}
		if (url.pathname === "/config.json") {
			json(res, {
				apiBaseUrl: base,
				gatewayUrl: base,
				cognitoDomain: base,
				clientId: "synthetic-client",
				redirectUri: `${base}/callback`,
			});
			return;
		}
		if (url.pathname === "/oauth2/authorize") {
			challenge = url.searchParams.get("code_challenge");
			res
				.writeHead(302, {
					location: `${base}/callback?code=synthetic-code&state=${encodeURIComponent(url.searchParams.get("state"))}`,
				})
				.end();
			return;
		}
		if (url.pathname === "/oauth2/token") {
			assert.equal(
				createHash("sha256")
					.update(new URLSearchParams(body).get("code_verifier"))
					.digest("base64url"),
				challenge,
			);
			json(res, {
				access_token: token,
				token_type: "Bearer",
				expires_in: 3600,
			});
			return;
		}
		if (url.pathname === "/logout") {
			res.writeHead(302, { location: base }).end();
			return;
		}
		if (url.pathname.startsWith("/admin/")) {
			assert.equal(req.headers.authorization, `Bearer ${token}`);
			if (mode === "unauthorized") {
				failure(res, "unauthorized", 401);
				return;
			}
			if (url.pathname === "/admin/me") {
				json(res, {
					userSub: "synthetic-owner",
					...profile,
					memberships: [member("org-a"), member("org-b")],
				});
				return;
			}
			if (url.pathname === "/admin/organizations") {
				json(res, {
					items: [
						{
							orgId: "org-a",
							name: "테스트 조직 A",
							enabled: true,
							version: 1,
						},
						{
							orgId: "org-b",
							name: "테스트 조직 B",
							enabled: true,
							version: 1,
						},
					],
					nextCursor: null,
				});
				return;
			}
			const [, , , orgId, resource, keyId] = url.pathname.split("/");
			if (req.method === "GET") {
				observations.adminReads.push({
					orgId,
					resource,
					role: fixtureRole,
					query: Object.fromEntries(url.searchParams),
				});
			}

			if (
				mode === "conflict" &&
				["POST", "PATCH", "DELETE"].includes(req.method)
			) {
				failure(res, "version_conflict", 409);
				return;
			}

			if (!resource) {
				const current = managementRows.get(orgId) ?? {
					orgId,
					name: orgId === "org-a" ? "테스트 조직 A" : "테스트 조직 B",
					enabled: true,
					version: 1,
				};
				if (req.method === "PATCH") {
					const patch = JSON.parse(body);
					assert.equal(patch.expectedVersion, current.version);
					const saved = { ...current, ...patch, version: current.version + 1 };
					managementRows.set(orgId, saved);
					json(res, saved);
				} else json(res, current);
				return;
			}
			if (resource === "members" && req.method !== "GET") {
				const patch = JSON.parse(body);
				const userSub = keyId ?? patch.userSub;
				const saved = {
					...member(orgId),
					...patch,
					userSub,
					version: (patch.expectedVersion ?? 0) + 1,
					teamMemberships: (patch.teamMemberships ?? []).map((t) => ({
						...t,
						enabled: t.enabled ?? true,
						version: (t.expectedVersion ?? 0) + 1,
					})),
				};
				managementRows.set(`${orgId}/members/${userSub}`, saved);
				json(res, saved);
				return;
			}
			if (resource === "members") {
				if (fixtureRole === "member") {
					failure(res, "permission_denied", 403);
					return;
				}
				if (mode === "empty-members") {
					json(res, { items: [], nextCursor: null });
					return;
				}
				if (!url.searchParams.has("cursor")) {
					json(res, { items: [], nextCursor: "members-2" });
					return;
				}
				json(res, {
					items: [
						managementRows.get(`${orgId}/members/synthetic-owner`) ??
							member(orgId),
						{
							...member(orgId),
							userSub: "synthetic-target",
							name: "김테스트",
							email: "target@example.test",
							role: "member",
							version: 13,
						},
						{
							...member(orgId),
							userSub: "synthetic-fallback",
							role: "member",
							version: 4,
						},
					],
					nextCursor: null,
				});
				return;
			}
			if (resource === "policies") {
				if (fixtureRole !== "owner") {
					failure(res, "permission_denied", 403);
					return;
				}
				const defaults = [
					{
						orgId,
						scope: "organization",
						subjectId: orgId,
						monthlyBudgetMicrodollars: mode === "zero-org" ? 0 : 5000000,
						rpm: 60,
						version: 1,
					},
					...["team-a", "team-b"].map((subjectId) => ({
						orgId,
						scope: "team",
						subjectId,
						monthlyBudgetMicrodollars: mode === "zero-team" ? 0 : null,
						rpm: 30,
						version: 1,
					})),
					...keys
						.filter((key) => key.orgId === orgId)
						.map((key) => ({
							orgId,
							scope: "key",
							subjectId: key.keyId,
							monthlyBudgetMicrodollars: null,
							rpm: null,
							version: 1,
						})),
				];
				if (req.method === "PATCH") {
					const data = JSON.parse(body);
					const policyId = `${orgId}:${data.scope}:${data.subjectId}`;
					const current = policies.get(policyId) ??
						defaults.find(
							(item) =>
								item.scope === data.scope && item.subjectId === data.subjectId,
						) ?? { version: 0, rpm: null };
					if (current.version !== data.expectedVersion) {
						failure(res, "version_conflict", 409);
						return;
					}
					assert.equal(data.rpm, current.rpm);
					assert(
						data.scope !== "organization" ||
							data.monthlyBudgetMicrodollars !== null,
					);
					assert(
						data.monthlyBudgetMicrodollars === null ||
							Number.isSafeInteger(data.monthlyBudgetMicrodollars),
					);
					const updated = { ...data, orgId, version: current.version + 1 };
					delete updated.expectedVersion;
					policies.set(policyId, updated);
					observations.policyWrites++;
					json(res, updated);
					return;
				}
				observations.policyReads++;
				const combined = new Map(
					defaults.map((item) => [
						`${orgId}:${item.scope}:${item.subjectId}`,
						item,
					]),
				);
				for (const [id, policy] of policies)
					if (policy.orgId === orgId) combined.set(id, policy);
				json(res, { items: [...combined.values()], nextCursor: null });
				return;
			}
			if (resource === "teams") {
				if (req.method !== "GET") {
					const patch = JSON.parse(body);
					const teamId = keyId ?? `team-${managementRows.size}`;
					const saved = {
						orgId,
						teamId,
						name: "새 팀",
						enabled: true,
						...managementRows.get(`${orgId}/teams/${teamId}`),
						...patch,
						version: (patch.expectedVersion ?? 0) + 1,
					};
					managementRows.set(`${orgId}/teams/${teamId}`, saved);
					json(res, saved);
					return;
				}
				json(res, {
					items: ["team-a", "team-b"].map(
						(teamId) =>
							managementRows.get(`${orgId}/teams/${teamId}`) ?? {
								orgId,
								teamId,
								name: teamId === "team-a" ? "개발 팀" : "검증 팀",
								enabled: true,
								version: 1,
							},
					),
					nextCursor: null,
				});
				return;
			}
			if (resource === "models" || resource === "usage") {
				if (resource === "usage" && fixtureRole === "member") {
					failure(res, "permission_denied", 403);
					return;
				}
				if (mode === `error-${resource}`) {
					failure(res, "runtime_unavailable", 503);
					return;
				}
				const pageTwo = url.searchParams.has("cursor");
				const teamId = url.searchParams.get("teamId") ?? "team-a";
				const tag = `${orgId}-${teamId}-${pageTwo ? "page2" : "page1"}`;
				const model = {
					orgId,
					alias: "gemini-default",
					provider: "gemini",
					providerModelId: "gemini-2.5-flash",
					enabled: true,
					contextTokenCeiling: 1048576,
					outputTokenCeiling: 65536,
					standardPricing: {
						inputMicrodollarsPerMillion: 300000,
						outputMicrodollarsPerMillion: 2500000,
						cachedInputMicrodollarsPerMillion: 30000,
					},
					credentialReference: "QA_INTERNAL_CREDENTIAL_SENTINEL",
					verification: { marker: "QA_INTERNAL_VERIFICATION_SENTINEL" },
				};
				const event = {
					attemptId: `attempt-${tag}`,
					requestId: `request-${tag}`,
					orgId,
					teamId,
					keyId: "qa-key",
					model: "gemini-default",
					provider: "gemini",
					createdAt: "2026-10-18T10:00:00Z",
					status: "settled",
					tokens: { input: 1200, output: 80 },
					knownCost: 560,
					latencyMs: 220,
					errorCode: null,
					reservedCost: 999999999,
				};
				const items =
					mode === `empty-${resource}`
						? []
						: resource === "models"
							? [
									model,
									{
										...model,
										alias: "null-price-model",
										enabled: false,
										standardPricing: null,
									},
								]
							: [
									event,
									{
										...event,
										attemptId: `unknown-${tag}`,
										requestId: `unknown-${tag}`,
										status: "unknown",
										tokens: { input: null, output: null },
										knownCost: null,
										latencyMs: null,
										errorCode: "usage_unavailable",
									},
								];
				const payload = {
					items,
					nextCursor:
						resource === "usage" && items.length && !pageTwo
							? "qa-page-2"
							: null,
				};
				const finish = () => json(res, payload);
				if (mode === `hold-${resource}`) {
					held.add(finish);
					res.on("close", () => {
						observations.disconnects++;
					});
				} else finish();
				return;
			}
			if (resource === "balance") {
				if (fixtureRole !== "owner") {
					failure(res, "permission_denied", 403);
					return;
				}
				if (mode === "error-balance") {
					failure(res, "runtime_unavailable", 503);
					return;
				}
				if (mode === "empty-balance") {
					json(res, {
						limit: null,
						used: 0,
						reserved: 0,
						revision: 0,
						available: null,
					});
					return;
				}
				const scope = url.searchParams.get("scope") ?? "organization";
				const subjectId = url.searchParams.get("subjectId") ?? orgId;
				const saved = policies.get(`${orgId}:${scope}:${subjectId}`);
				const limit = saved
					? saved.monthlyBudgetMicrodollars
					: scope === "organization"
						? mode === "zero-org"
							? 0
							: 5000000
						: scope === "team" && mode === "zero-team"
							? 0
							: null;
				json(res, {
					limit,
					used: 1200,
					reserved: 3400,
					revision: 2,
					available: limit === null ? null : limit - 4600,
				});
				return;
			}
			if (resource === "keys") {
				if (["POST", "PATCH"].includes(req.method))
					observations.keyWrites.push({
						method: req.method,
						...JSON.parse(body),
					});
				if (req.method === "POST") {
					const data = JSON.parse(body);
					assert(
						[
							"synthetic-owner",
							"synthetic-target",
							"synthetic-fallback",
						].includes(data.ownerUserSub),
					);
					if (data.ownerUserSub !== "synthetic-owner")
						assert.equal(
							data.targetMembershipVersion,
							data.ownerUserSub === "synthetic-target" ? 13 : 4,
						);
					assert.equal(data.expectedVersion, 7);
					assert.equal(data.policyVersion, 1);
					assert.deepEqual(data.allowedModels, ["gemini-default"]);
					assert(data.teamId === "team-a" || data.teamId === "team-b");
					const key = {
						...data,
						orgId,
						keyId: `key-${observations.creates + 1}`,
						version: 1,
						enabled: true,
					};
					delete key.expectedVersion;
					delete key.targetMembershipVersion;
					keys.push(key);
					observations.creates++;
					const finish = () => json(res, { ...key, secret }, 201);
					if (mode === "late-create") held.add(finish);
					else finish();
					return;
				}
				if (req.method === "PATCH") {
					const data = JSON.parse(body);
					const key = keys.find(
						(item) => item.orgId === orgId && item.keyId === keyId,
					);
					assert(key);
					if (data.expectedVersion !== key.version) {
						failure(res, "version_conflict", 409);
						return;
					}
					Object.assign(key, {
						name: data.name,
						allowedModels: data.allowedModels,
						expiresAt: data.expiresAt,
						version: key.version + 1,
					});
					observations.edits++;
					json(res, key);
					return;
				}
				if (req.method === "DELETE") {
					const key = keys.find(
						(item) => item.orgId === orgId && item.keyId === keyId,
					);
					assert(key);
					assert.equal(
						url.searchParams.get("expectedVersion"),
						String(key.version),
					);
					key.enabled = false;
					key.version++;
					observations.revokes++;
					res.writeHead(204).end();
					return;
				}
				json(res, {
					items:
						mode === "empty-keys"
							? []
							: keys.filter((key) => key.orgId === orgId),
					nextCursor: null,
				});
				return;
			}
		}
		if (url.pathname.startsWith("/v1/")) {
			if (
				req.headers.authorization !== `Bearer ${secret}` ||
				mode === "expired"
			) {
				failure(res, "invalid_api_key", 401);
				return;
			}
			if (mode === "denied") {
				failure(res, "permission_denied", 403);
				return;
			}
			if (url.pathname === "/v1/models") {
				observations.models++;
				if (mode === "error-models") {
					failure(res, "runtime_unavailable", 503);
					return;
				}
				const finish = () =>
					json(res, {
						object: "list",
						data: [
							{
								id: "gemini-default",
								object: "model",
								created: 0,
								owned_by: "gateway",
							},
						],
					});
				if (mode === "hold-models") {
					held.add(finish);
					res.on("close", () => {
						held.delete(finish);
						observations.disconnects++;
					});
				} else finish();
				return;
			}
			if (url.pathname === "/v1/chat/completions") {
				observations.chats++;
				assert.equal(req.method, "POST");
				const data = JSON.parse(body);
				assert.equal(data.stream, true);
				assert.equal(data.model, "gemini-default");
				assert.equal(data.max_tokens, 512);
				if (mode === "budget") {
					failure(res, "budget_exceeded", 429);
					return;
				}
				res.writeHead(200, {
					"content-type": "text/event-stream",
					"cache-control": "no-store",
				});
				const first = {
					choices: [
						{
							delta: {
								content: "합성 응답: <img src=x onerror=alert(1)> ",
								tool_calls: [
									{
										index: 0,
										function: { name: "lookup", arguments: '{"query":' },
									},
								],
							},
						},
					],
				};
				res.write(`data: ${JSON.stringify(first)}\n\n`);
				const finish = () => {
					res.write(
						`data: ${JSON.stringify({ choices: [{ delta: { content: "완료", tool_calls: [{ index: 0, function: { arguments: '"테스트"}' } }] } }], usage: { prompt_tokens: 12, completion_tokens: 8, total_tokens: 20 } })}\n\n`,
					);
					res.end("data: [DONE]\n\n");
				};
				if (mode === "unknown") {
					res.end(
						'event: error\ndata: {"error":{"code":"usage_unavailable"}}\n\n',
					);
					return;
				}
				if (mode === "hold") {
					held.add(finish);
					res.on("close", () => {
						held.delete(finish);
						observations.disconnects++;
					});
					return;
				}
				finish();
				return;
			}
		}
		const asset = url.pathname.startsWith("/assets/")
			? resolve(dist, `.${url.pathname}`)
			: resolve(dist, "index.html");
		assert(asset.startsWith(`${dist}/`));
		res.writeHead(200, {
			"content-type": asset.endsWith(".js")
				? "application/javascript"
				: asset.endsWith(".css")
					? "text/css"
					: "text/html",
		});
		res.end(await readFile(asset));
	} catch (error) {
		observations.invalidContracts++;
		if (!res.headersSent) failure(res, "fixture_contract_failure", 500);
		else res.end();
		if (!(error instanceof Error)) throw error;
	}
});
server.listen(0, "127.0.0.1", async () => {
	const address = server.address();
	assert(address && typeof address !== "string");
	base = `http://127.0.0.1:${address.port}`;
	await writeFile(
		resolve(output, "surface-resource.json"),
		JSON.stringify(
			{
				synthetic: true,
				pid: process.pid,
				port: address.port,
				url: base,
				dist,
			},
			null,
			2,
		),
	);
	console.log(JSON.stringify({ synthetic: true, url: base, pid: process.pid }));
});
process.on("SIGTERM", () => {
	server.closeAllConnections();
	server.close();
});
