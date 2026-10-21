import ky from "ky";
import { z } from "zod";
import { type Session, SessionError } from "../auth/session";
import { type Membership, membership } from "./client";
import type { AppConfig } from "./config";

const id = z.string().regex(/^[A-Za-z0-9_-]{1,128}$/);
const integer = z.number().int().safe().nonnegative();
export const keySchema = z.object({
	keyId: id,
	orgId: id,
	teamId: id,
	ownerUserSub: id,
	name: z.string(),
	allowedModels: z.array(id),
	expiresAt: z.iso.datetime({ offset: true }),
	enabled: z.boolean(),
	version: integer.positive(),
	policyVersion: integer.positive(),
});
export type VirtualKey = z.infer<typeof keySchema>;
export const balanceSchema = z.object({
	limit: integer.nullable(),
	used: integer,
	reserved: integer,
	available: z.number().int().safe().nullable(),
	revision: integer,
});
export type Balance = z.infer<typeof balanceSchema>;
const errorSchema = z.object({ error: z.object({ code: z.string() }) });
export class GatewayError extends Error {
	constructor(
		readonly code: string,
		readonly status = 0,
	) {
		super("Gateway request failed");
		this.name = "GatewayError";
	}
}
export function gatewayMessage(
	error: unknown,
	context: "request" | "inference" = "request",
): string {
	if (error instanceof SessionError)
		return "로그인 시간이 만료되었습니다. 다시 로그인해 주세요.";
	if (error instanceof GatewayError) {
		if (error.status === 409)
			return "정보가 변경되었습니다. 새로고침한 뒤 다시 확인해 주세요. 자동으로 재시도하지 않습니다.";
		switch (error.code) {
			case "invalid_api_key":
				return "키가 만료되었거나 폐기되었습니다. API 키를 확인해 주세요.";
			case "budget_exceeded":
				return "예산이 부족합니다. 미정산 예약 금액도 한도에 포함됩니다.";
			case "rate_limit_exceeded":
			case "gateway_capacity_exceeded":
				return "요청이 많습니다. 잠시 기다린 뒤 직접 다시 시도해 주세요.";
			case "version_conflict":
			case "admission_state_changed":
				return "권한 또는 정보가 변경되었습니다. 새로고침한 뒤 다시 확인해 주세요.";
			case "permission_denied":
				return "이 팀이나 모델을 사용할 권한이 없습니다.";
			default:
				if (error.status === 401)
					return "인증이 만료되었습니다. 다시 로그인하거나 키를 확인해 주세요.";
				if (error.status === 403) return "이 작업을 수행할 권한이 없습니다.";
				if (error.status === 400 || error.status === 413)
					return "입력 값과 요청 크기를 확인해 주세요.";
		}
	}
	return {
		request: "요청 결과를 확인하지 못했습니다. 잠시 후 다시 확인해 주세요.",
		inference:
			"요청 결과를 확인하지 못했습니다. 사용량이 미확정이면 예약금이 유지됩니다. 자동으로 재전송하지 않습니다.",
	}[context];
}

async function checked(response: Response): Promise<Response> {
	if (!response.ok) {
		const parsed = errorSchema.safeParse(
			await response.json().catch((error: unknown) => {
				if (error instanceof SyntaxError) return null;
				throw error;
			}),
		);
		throw new GatewayError(
			parsed.success ? parsed.data.error.code : "request_failed",
			response.status,
		);
	}
	return response;
}
export function adminApi(
	config: AppConfig,
	session: Session,
	signal: AbortSignal,
) {
	if (session.expiresAt <= Date.now()) throw new SessionError("expired");
	return ky.create({
		prefixUrl: config.apiBaseUrl,
		headers: { Authorization: `Bearer ${session.accessToken}` },
		signal,
		retry: 0,
		timeout: 10000,
		credentials: "omit",
		cache: "no-store",
		throwHttpErrors: false,
		hooks: {
			afterResponse: [(_request, _options, response) => checked(response)],
		},
	});
}
export async function loadKeys(
	config: AppConfig,
	session: Session,
	member: Membership,
	signal: AbortSignal,
) {
	const api = adminApi(config, session, signal);
	const keys: VirtualKey[] = [];
	const seen = new Set<string>();
	let cursor: string | null = null;
	do {
		const page = z
			.object({ items: z.array(keySchema), nextCursor: z.string().nullable() })
			.parse(
				await api
					.get(`admin/organizations/${member.orgId}/keys`, {
						searchParams: cursor ? { cursor } : {},
					})
					.json<unknown>(),
			);
		if (page.items.some((key) => key.orgId !== member.orgId))
			throw new GatewayError("invalid_scope");
		keys.push(...page.items);
		cursor = page.nextCursor;
		if (cursor && seen.has(cursor)) throw new GatewayError("invalid_cursor");
		if (cursor) seen.add(cursor);
	} while (cursor);
	return keys;
}
export async function createKey(
	config: AppConfig,
	session: Session,
	member: Membership,
	teamId: string,
	name: string,
	alias: string,
	expiresAt: string,
	signal: AbortSignal,
) {
	const response = await adminApi(config, session, signal).post(
		`admin/organizations/${member.orgId}/keys`,
		{
			json: {
				teamId,
				ownerUserSub: member.userSub,
				name,
				allowedModels: [alias],
				expiresAt,
				policyVersion: 1,
				expectedVersion: member.version,
			},
		},
	);
	if (
		!response.headers
			.get("cache-control")
			?.split(",")
			.some((value) => value.trim() === "no-store")
	)
		throw new GatewayError("unsafe_secret_response");
	const key = keySchema
		.extend({ secret: z.string().min(1) })
		.parse(await response.json());
	if (
		key.orgId !== member.orgId ||
		key.teamId !== teamId ||
		key.ownerUserSub !== member.userSub
	)
		throw new GatewayError("invalid_scope");
	return key;
}
export async function revokeKey(
	config: AppConfig,
	session: Session,
	key: VirtualKey,
	signal: AbortSignal,
) {
	await adminApi(config, session, signal).delete(
		`admin/organizations/${key.orgId}/keys/${key.keyId}`,
		{ searchParams: { expectedVersion: key.version } },
	);
}
export async function loadAliases(
	config: AppConfig,
	session: Session,
	orgId: string,
	signal: AbortSignal,
) {
	const api = adminApi(config, session, signal);
	const aliases: string[] = [];
	const seen = new Set<string>();
	let cursor: string | null = null;
	do {
		const page = z
			.object({
				items: z.array(
					z.object({ orgId: id, alias: id, enabled: z.boolean() }),
				),
				nextCursor: z.string().nullable(),
			})
			.parse(
				await api
					.get(`admin/organizations/${orgId}/models`, {
						searchParams: cursor ? { cursor } : {},
					})
					.json<unknown>(),
			);
		if (page.items.some((model) => model.orgId !== orgId))
			throw new GatewayError("invalid_scope");
		aliases.push(
			...page.items
				.filter((model) => model.enabled)
				.map((model) => model.alias),
		);
		cursor = page.nextCursor;
		if (cursor && seen.has(cursor)) throw new GatewayError("invalid_cursor");
		if (cursor) seen.add(cursor);
	} while (cursor);
	return aliases;
}
export function gatewayBase(config: AppConfig) {
	return `${config.gatewayUrl.replace(/\/$/, "")}/v1`;
}
function publicApi(config: AppConfig, key: string, signal: AbortSignal) {
	return ky.create({
		prefixUrl: gatewayBase(config),
		headers: { Authorization: `Bearer ${key}` },
		signal,
		retry: 0,
		timeout: false,
		credentials: "omit",
		cache: "no-store",
		throwHttpErrors: false,
		hooks: {
			afterResponse: [(_request, _options, response) => checked(response)],
		},
	});
}
export async function loadModels(
	config: AppConfig,
	key: string,
	signal: AbortSignal,
) {
	return z
		.object({
			object: z.literal("list"),
			data: z.array(z.object({ id: z.string().min(1) })),
		})
		.parse(
			await publicApi(
				config,
				key,
				AbortSignal.any([signal, AbortSignal.timeout(45000)]),
			)
				.get("models")
				.json<unknown>(),
		).data;
}
const chunkSchema = z.object({
	choices: z.array(
		z.object({
			delta: z.object({
				content: z.string().nullable().optional(),
				tool_calls: z
					.array(
						z.object({
							index: integer,
							function: z
								.object({
									name: z.string().optional(),
									arguments: z.string().optional(),
								})
								.optional(),
						}),
					)
					.optional(),
			}),
		}),
	),
	usage: z
		.object({
			prompt_tokens: integer,
			completion_tokens: integer,
			total_tokens: integer,
		})
		.nullable()
		.optional(),
});
type Chunk = z.infer<typeof chunkSchema>;
export type StreamResult = {
	readonly text: string;
	readonly tools: readonly {
		readonly index: number;
		readonly name: string;
		readonly arguments: string;
	}[];
	readonly usage?: NonNullable<Chunk["usage"]>;
};
export function mergeChunk(previous: StreamResult, chunk: Chunk): StreamResult {
	let text = previous.text;
	const tools = previous.tools.map((tool) => ({ ...tool }));
	for (const choice of chunk.choices) {
		text += choice.delta.content ?? "";
		for (const fragment of choice.delta.tool_calls ?? []) {
			let tool = tools.find((item) => item.index === fragment.index);
			if (!tool) {
				tool = { index: fragment.index, name: "", arguments: "" };
				tools.push(tool);
			}
			tool.name += fragment.function?.name ?? "";
			tool.arguments += fragment.function?.arguments ?? "";
		}
	}
	return {
		...previous,
		text,
		tools,
		...(chunk.usage ? { usage: chunk.usage } : {}),
	};
}
export async function readStream(
	response: Response,
	signal: AbortSignal,
	onChunk: (chunk: Chunk) => void,
) {
	if (!response.body) throw new GatewayError("usage_unavailable");
	const reader = response.body.getReader();
	const decoder = new TextDecoder("utf-8", { fatal: true });
	let buffer = "";
	const cancel = () => {
		void reader.cancel();
	};
	signal.addEventListener("abort", cancel, { once: true });
	try {
		while (true) {
			signal.throwIfAborted();
			const part = await reader.read();
			signal.throwIfAborted();
			if (part.done) throw new GatewayError("usage_unavailable");
			buffer += decoder.decode(part.value, { stream: true });
			let boundary = buffer.match(/\r?\n\r?\n/);
			while (boundary?.index !== undefined) {
				const frame = buffer.slice(0, boundary.index);
				buffer = buffer.slice(boundary.index + boundary[0].length);
				const data = frame
					.split(/\r?\n/)
					.filter((line) => line.startsWith("data:"))
					.map((line) => line.slice(5).replace(/^ /, ""))
					.join("\n");
				const isError = frame
					.split(/\r?\n/)
					.some((line) => /^event: ?error$/.test(line));
				if (isError && data === "[DONE]")
					throw new GatewayError("invalid_stream");
				if (data === "[DONE]") return;
				if (data) {
					let value: unknown;
					try {
						value = JSON.parse(data);
					} catch (error) {
						if (error instanceof SyntaxError)
							throw new GatewayError("invalid_stream");
						throw error;
					}
					const failure = errorSchema.safeParse(value);
					if (failure.success) throw new GatewayError(failure.data.error.code);
					if (isError) throw new GatewayError("invalid_stream");
					const parsed = chunkSchema.safeParse(value);
					if (!parsed.success) throw new GatewayError("invalid_stream");
					onChunk(parsed.data);
				}
				boundary = buffer.match(/\r?\n\r?\n/);
			}
			if (buffer.length > 1048576) throw new GatewayError("invalid_stream");
		}
	} finally {
		signal.removeEventListener("abort", cancel);
		await reader.cancel();
		reader.releaseLock();
	}
}
export async function streamChat(
	config: AppConfig,
	key: string,
	model: string,
	prompt: string,
	signal: AbortSignal,
	onChunk: (chunk: Chunk) => void,
) {
	const deadline = AbortSignal.any([signal, AbortSignal.timeout(850000)]);
	const response = await publicApi(config, key, deadline).post(
		"chat/completions",
		{
			json: {
				model,
				messages: [{ role: "user", content: prompt }],
				stream: true,
				max_tokens: 512,
			},
		},
	);
	await readStream(response, deadline, onChunk);
}

export function requireManager(member: Membership, ownerOnly = false) {
	if (
		!member.enabled ||
		(member.role !== "owner" && (ownerOnly || member.role !== "admin"))
	)
		throw new GatewayError("permission_denied", 403);
}
export async function loadMembers(
	config: AppConfig,
	session: Session,
	actor: Membership,
	signal: AbortSignal,
) {
	requireManager(actor);
	const items: Membership[] = [];
	const seen = new Set<string>();
	let cursor: string | null = null;
	do {
		const page = z
			.object({ items: z.array(membership), nextCursor: z.string().nullable() })
			.parse(
				await adminApi(config, session, signal)
					.get(`admin/organizations/${actor.orgId}/members`, {
						searchParams: cursor ? { cursor } : {},
					})
					.json(),
			);
		if (page.items.some((item) => item.orgId !== actor.orgId))
			throw new GatewayError("invalid_scope");
		items.push(...page.items);
		cursor = page.nextCursor;
		if (cursor && seen.has(cursor)) throw new GatewayError("invalid_cursor");
		if (cursor) seen.add(cursor);
	} while (cursor);
	return items;
}
export async function createAccountKey(
	config: AppConfig,
	session: Session,
	actor: Membership,
	target: Membership,
	teamId: string,
	fields: Pick<VirtualKey, "name" | "allowedModels" | "expiresAt">,
	signal: AbortSignal,
) {
	requireManager(actor);
	if (
		target.orgId !== actor.orgId ||
		!target.enabled ||
		!target.teamMemberships.some(
			(team) => team.teamId === teamId && team.enabled,
		)
	)
		throw new GatewayError("invalid_scope");
	const response = await adminApi(config, session, signal).post(
		`admin/organizations/${actor.orgId}/keys`,
		{
			json: {
				...fields,
				teamId,
				ownerUserSub: target.userSub,
				policyVersion: 1,
				expectedVersion: actor.version,
				...(target.userSub !== actor.userSub
					? { targetMembershipVersion: target.version }
					: {}),
			},
		},
	);
	if (
		!response.headers
			.get("cache-control")
			?.split(",")
			.some((value) => value.trim() === "no-store")
	)
		throw new GatewayError("unsafe_secret_response");
	const key = keySchema
		.extend({ secret: z.string().min(1) })
		.parse(await response.json());
	if (
		key.orgId !== actor.orgId ||
		key.ownerUserSub !== target.userSub ||
		key.teamId !== teamId
	)
		throw new GatewayError("invalid_scope");
	return key;
}
export async function editAccountKey(
	config: AppConfig,
	session: Session,
	actor: Membership,
	key: VirtualKey,
	fields: Pick<VirtualKey, "name" | "allowedModels" | "expiresAt">,
	signal: AbortSignal,
) {
	requireManager(actor);
	if (key.orgId !== actor.orgId) throw new GatewayError("invalid_scope");
	const updated = keySchema.parse(
		await adminApi(config, session, signal)
			.patch(`admin/organizations/${actor.orgId}/keys/${key.keyId}`, {
				json: { ...fields, expectedVersion: key.version },
			})
			.json(),
	);
	if (
		updated.orgId !== actor.orgId ||
		updated.keyId !== key.keyId ||
		updated.ownerUserSub !== key.ownerUserSub ||
		updated.teamId !== key.teamId
	)
		throw new GatewayError("invalid_scope");
	return updated;
}
const policySchema = z.object({
	orgId: id,
	scope: z.enum(["organization", "team", "account", "key"]),
	subjectId: id,
	monthlyBudgetMicrodollars: integer.nullable(),
	rpm: integer.positive().max(1000000).nullable(),
	version: integer,
});
export type Policy = z.infer<typeof policySchema>;
export async function loadPolicies(
	config: AppConfig,
	session: Session,
	actor: Membership,
	signal: AbortSignal,
) {
	requireManager(actor, true);
	const items: Policy[] = [];
	const seen = new Set<string>();
	let cursor: string | null = null;
	do {
		const page = z
			.object({
				items: z.array(policySchema),
				nextCursor: z.string().nullable(),
			})
			.parse(
				await adminApi(config, session, signal)
					.get(`admin/organizations/${actor.orgId}/policies`, {
						searchParams: cursor ? { cursor } : {},
					})
					.json(),
			);
		if (
			page.items.some(
				(item) =>
					item.orgId !== actor.orgId ||
					(item.scope === "organization" &&
						(item.subjectId !== actor.orgId ||
							item.monthlyBudgetMicrodollars === null)),
			)
		)
			throw new GatewayError("invalid_scope");
		items.push(...page.items);
		cursor = page.nextCursor;
		if (cursor && seen.has(cursor)) throw new GatewayError("invalid_cursor");
		if (cursor) seen.add(cursor);
	} while (cursor);
	return items;
}
export async function loadPolicyBalance(
	config: AppConfig,
	session: Session,
	actor: Membership,
	policy: Policy,
	signal: AbortSignal,
) {
	requireManager(actor, true);
	if (
		policy.orgId !== actor.orgId ||
		(policy.scope === "organization" && policy.subjectId !== actor.orgId)
	)
		throw new GatewayError("invalid_scope");
	return balanceSchema.parse(
		await adminApi(config, session, signal)
			.get(`admin/organizations/${actor.orgId}/balance`, {
				searchParams: { scope: policy.scope, subjectId: policy.subjectId },
			})
			.json(),
	);
}
export async function savePolicy(
	config: AppConfig,
	session: Session,
	actor: Membership,
	policy: Policy,
	amount: number | null,
	signal: AbortSignal,
) {
	requireManager(actor, true);
	if (
		policy.orgId !== actor.orgId ||
		(policy.scope === "organization" &&
			(amount === null || policy.subjectId !== actor.orgId))
	)
		throw new GatewayError("invalid_scope");
	const updated = policySchema.parse(
		await adminApi(config, session, signal)
			.patch(`admin/organizations/${actor.orgId}/policies`, {
				json: {
					scope: policy.scope,
					subjectId: policy.subjectId,
					monthlyBudgetMicrodollars: integer.nullable().parse(amount),
					rpm: policy.rpm,
					expectedVersion: policy.version,
				},
			})
			.json(),
	);
	if (
		updated.orgId !== policy.orgId ||
		updated.scope !== policy.scope ||
		updated.subjectId !== policy.subjectId
	)
		throw new GatewayError("invalid_scope");
	return updated;
}
export function dollarsToMicrodollars(value: string): number {
	if (!/^(0|[1-9]\d*)(\.\d{1,6})?$/.test(value))
		throw new Error(
			"금액은 0 이상의 달러이며 소수점 6자리까지 입력할 수 있습니다.",
		);
	const [whole = "", fraction = ""] = value.split(".");
	const amount = BigInt(whole) * 1000000n + BigInt(fraction.padEnd(6, "0"));
	if (amount > BigInt(Number.MAX_SAFE_INTEGER))
		throw new Error("금액이 지원 범위를 초과했습니다.");
	return Number(amount);
}
export function microdollarsToDollars(value: number): string {
	const amount = BigInt(value);
	const absolute = amount < 0n ? -amount : amount;
	return `${amount < 0n ? "-" : ""}${absolute / 1000000n}.${String(absolute % 1000000n).padStart(6, "0")}`;
}
