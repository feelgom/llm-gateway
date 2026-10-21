import { createHash } from "node:crypto";
import { type DynamoDBDocumentClient, GetCommand } from "@aws-sdk/lib-dynamodb";
import { Ajv } from "ajv";

export class GatewayError extends Error {
	constructor(
		readonly status: number,
		readonly code: string,
	) {
		super(code);
	}
}

type Key = {
	readonly digest: string;
	readonly enabled: boolean;
	readonly expiresAt: string;
	readonly orgId: string;
	readonly teamId: string;
	readonly ownerUserSub: string;
};
type Organization = { readonly orgId: string; readonly enabled: boolean };
type Team = Organization & { readonly teamId: string };
type Member = Organization & {
	readonly userSub: string;
	readonly teamMemberships: readonly {
		readonly teamId: string;
		readonly enabled: boolean;
	}[];
};
const id = { type: "string", pattern: "^[A-Za-z0-9_-]{1,128}$" } as const;
const version = {
	type: "integer",
	minimum: 1,
	maximum: Number.MAX_SAFE_INTEGER,
} as const;
const enabled = { type: "boolean" } as const;
const name = { type: "string", minLength: 1, maxLength: 256 } as const;
const ajv = new Ajv({ allErrors: false });
function schema(properties: Record<string, unknown>) {
	return {
		type: "object",
		properties,
		required: Object.keys(properties),
		additionalProperties: false,
	};
}
const orgProperties = { orgId: id, name, enabled, version };
const parseKey = ajv.compile<Key>(
	schema({
		keyId: id,
		orgId: id,
		teamId: id,
		ownerUserSub: id,
		name,
		allowedModels: { type: "array", items: id },
		expiresAt: {
			type: "string",
			pattern: "^\\d{4}-\\d{2}-\\d{2}T.+(Z|[+-]\\d{2}:\\d{2})$",
		},
		enabled,
		policyVersion: version,
		version,
		digest: { type: "string", pattern: "^[a-f0-9]{64}$" },
	}),
);
const parseOrg = ajv.compile<Organization>(
	schema({ ...orgProperties, ownerCount: version }),
);
const parseTeam = ajv.compile<Team>(schema({ ...orgProperties, teamId: id }));
const parseMember = ajv.compile<Member>(
	schema({
		orgId: id,
		userSub: id,
		role: { enum: ["owner", "admin", "member"] },
		enabled,
		version,
		teamMemberships: {
			type: "array",
			items: schema({ teamId: id, isAdmin: enabled, enabled, version }),
		},
	}),
);

export class Intake {
	constructor(
		readonly db: DynamoDBDocumentClient,
		readonly table: string,
	) {}
	async read(pk: string, sk: string, signal: AbortSignal): Promise<unknown> {
		const result = await this.db.send(
			new GetCommand({
				TableName: this.table,
				Key: { pk, sk },
				ConsistentRead: true,
			}),
			{ abortSignal: signal },
		);
		if (!result.Item) return undefined;
		return Object.fromEntries(
			Object.entries(result.Item).filter(
				([key]) =>
					!["pk", "sk", "orgPk", "orgSk", "ttlEpochSeconds"].includes(key),
			),
		);
	}
	async authorize(
		authorization: string | undefined,
		now: number,
		signal: AbortSignal,
	): Promise<void> {
		if (
			!authorization ||
			!/^Bearer sk-gw-[A-Za-z0-9_-]{43}$/.test(authorization)
		)
			throw new GatewayError(401, "invalid_api_key");
		const digest = createHash("sha256")
			.update(authorization.slice(7))
			.digest("hex");
		const key = await this.read(`KEY#${digest}`, "META", signal);
		if (key === undefined) throw new GatewayError(401, "invalid_api_key");
		if (!parseKey(key) || !Number.isFinite(Date.parse(key.expiresAt)))
			throw new GatewayError(503, "policy_unavailable");
		// Date.parse normalizes impossible calendar dates; persisted authority must not.
		const day = key.expiresAt.slice(0, 10);
		if (
			Number(day.slice(0, 4)) < 1 ||
			new Date(`${day}T00:00:00Z`).toISOString().slice(0, 10) !== day
		)
			throw new GatewayError(503, "policy_unavailable");
		if (
			key.digest !== digest ||
			!key.enabled ||
			Date.parse(key.expiresAt) <= now * 1000
		)
			throw new GatewayError(401, "invalid_api_key");
		const pk = `ORG#${key.orgId}`;
		const org = await this.read(pk, "META", signal);
		if (org === undefined) throw new GatewayError(403, "permission_denied");
		if (!parseOrg(org)) throw new GatewayError(503, "policy_unavailable");
		const member = await this.read(pk, `MEMBER#${key.ownerUserSub}`, signal);
		if (member === undefined) throw new GatewayError(403, "permission_denied");
		if (
			!parseMember(member) ||
			new Set(member.teamMemberships.map((t) => t.teamId)).size !==
				member.teamMemberships.length
		)
			throw new GatewayError(503, "policy_unavailable");
		const team = await this.read(pk, `TEAM#${key.teamId}`, signal);
		if (team === undefined) throw new GatewayError(403, "permission_denied");
		if (!parseTeam(team)) throw new GatewayError(503, "policy_unavailable");
		if (
			!org.enabled ||
			!member.enabled ||
			!team.enabled ||
			org.orgId !== key.orgId ||
			member.orgId !== org.orgId ||
			member.userSub !== key.ownerUserSub ||
			team.orgId !== org.orgId ||
			team.teamId !== key.teamId ||
			!member.teamMemberships.some((t) => t.teamId === key.teamId && t.enabled)
		)
			throw new GatewayError(403, "permission_denied");
	}
}

export function bodyBytes(body: string | undefined, base64: boolean): Buffer {
	if (body === undefined) throw new GatewayError(400, "invalid_request_error");
	if (body.length > (base64 ? 1398104 : 1048576))
		throw new GatewayError(413, "request_too_large");
	if (
		base64 &&
		!/^(?:[A-Za-z0-9+/]{4})*(?:[A-Za-z0-9+/]{2}==|[A-Za-z0-9+/]{3}=)?$/.test(
			body,
		)
	)
		throw new GatewayError(400, "invalid_request_error");
	const bytes = Buffer.from(body, base64 ? "base64" : "utf8");
	if (bytes.length > 1048576) throw new GatewayError(413, "request_too_large");
	try {
		const decoded = new TextDecoder("utf-8", { fatal: true }).decode(bytes);
		const value: unknown = JSON.parse(decoded);
		if (value === null || typeof value !== "object" || Array.isArray(value))
			throw new GatewayError(400, "invalid_request_error");
	} catch (error) {
		if (error instanceof SyntaxError || error instanceof TypeError)
			throw new GatewayError(400, "invalid_request_error");
		throw error;
	}
	return bytes;
}
