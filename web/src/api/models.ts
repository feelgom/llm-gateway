import { z } from "zod";
import type { Session } from "../auth/session";
import type { AppConfig } from "./config";
import { adminApi, GatewayError } from "./playground";

const integer = z.number().int().safe().nonnegative();
export const modelSchema = z.object({
	orgId: z.string(),
	alias: z.string(),
	provider: z.enum(["bedrock", "openai", "anthropic", "gemini", "openrouter"]),
	providerModelId: z.string(),
	enabled: z.boolean(),
	version: integer.positive().optional(),
	verificationStatus: z
		.enum(["verified", "unverified", "expired"])
		.default("unverified"),
	maxInputMicrodollarsPerMillion: integer.optional(),
	maxOutputMicrodollarsPerMillion: integer.optional(),
	maxFixedMicrodollars: integer.optional(),
	maxRequestMicrodollars: integer.optional(),
	priceVersion: integer.positive().optional(),
	priceDate: z.string().optional(),
	contextTokenCeiling: integer.positive(),
	outputTokenCeiling: integer.positive(),
	standardPricing: z
		.object({
			inputMicrodollarsPerMillion: integer,
			outputMicrodollarsPerMillion: integer,
			cachedInputMicrodollarsPerMillion: integer,
		})
		.nullable()
		.default(null),
});
export type Model = z.infer<typeof modelSchema>;

export async function loadModels(
	config: AppConfig,
	session: Session,
	orgId: string,
	signal: AbortSignal,
): Promise<Model[]> {
	const api = adminApi(config, session, signal);
	const models: Model[] = [];
	const seen = new Set<string>();
	let cursor: string | null = null;
	do {
		const page = z
			.object({
				items: z.array(modelSchema),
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
		models.push(...page.items);
		cursor = page.nextCursor;
		if (cursor && seen.has(cursor)) throw new GatewayError("invalid_cursor");
		if (cursor) seen.add(cursor);
	} while (cursor);
	return models;
}

export type ModelFields = {
	alias: string;
	provider: Model["provider"];
	providerModelId: string;
	contextTokenCeiling: number;
	outputTokenCeiling: number;
	maxInputMicrodollarsPerMillion: number;
	maxOutputMicrodollarsPerMillion: number;
	maxFixedMicrodollars: number;
	maxRequestMicrodollars: number;
	priceVersion: number;
	priceDate: string;
	standardPricing: Model["standardPricing"];
	secret?: string;
};
export async function saveModel(
	config: AppConfig,
	session: Session,
	orgId: string,
	existing: Model | null,
	fields: ModelFields | { enabled: boolean },
	signal: AbortSignal,
) {
	if (existing && existing.orgId !== orgId)
		throw new GatewayError("invalid_scope");
	const api = adminApi(config, session, signal);
	if (existing && !existing.version) throw new GatewayError("invalid_version");
	const path = `admin/organizations/${encodeURIComponent(orgId)}/models`;
	const result = modelSchema.parse(
		await (existing
			? api.patch(`${path}/${encodeURIComponent(existing.alias)}`, {
					json: {
						...fields,
						alias: undefined,
						...("provider" in fields && fields.provider === "bedrock"
							? { credentialReference: null }
							: {}),
						expectedVersion: existing.version,
					},
				})
			: api.post(path, {
					json: { ...fields, enabled: false, credentialReference: null },
				})
		).json(),
	);
	if (
		result.orgId !== orgId ||
		result.alias !==
			(existing?.alias ?? ("alias" in fields ? fields.alias : ""))
	)
		throw new GatewayError("invalid_scope");
	return result;
}
