import { z } from "zod";
import type { Session } from "../auth/session";
import type { Membership } from "./client";
import type { AppConfig } from "./config";
import { adminApi, GatewayError } from "./playground";

export const integer = z.number().int().safe().nonnegative();
export const tokensSchema = z.object({
	input: integer.nullable(),
	output: integer.nullable(),
	cacheRead: integer.nullable(),
	cacheWrite: integer.nullable(),
	reasoning: integer.nullable(),
});

const usageSchema = z.object({
	attemptId: z.string(),
	requestId: z.string(),
	orgId: z.string(),
	teamId: z.string(),
	keyId: z.string(),
	model: z.string(),
	provider: z.enum(["bedrock", "openai", "anthropic", "gemini", "openrouter"]),
	createdAt: z.iso.datetime({ offset: true }),
	status: z.enum(["reserved", "dispatched", "settled", "unknown", "released"]),
	tokens: tokensSchema,
	knownCost: integer.nullable(),
	latencyMs: integer.nullable(),
	errorCode: z.string().nullable(),
});
export type UsageEvent = z.infer<typeof usageSchema>;
export type UsagePeriod = { readonly from: string; readonly to: string };

export function usagePeriod(from: string, to: string): UsagePeriod | null {
	const local = z.iso.datetime({ local: true, precision: -1 });
	if (!local.safeParse(from).success || !local.safeParse(to).success)
		return null;
	const start = Date.parse(`${from}Z`);
	const end = Date.parse(`${to}Z`);
	if (
		!Number.isFinite(start) ||
		!Number.isFinite(end) ||
		end <= start ||
		end - start > 90 * 86400000
	)
		return null;
	return {
		from: new Date(start).toISOString(),
		to: new Date(end).toISOString(),
	};
}

export function recentUsagePeriod(days = 7): UsagePeriod {
	const to = new Date();
	to.setUTCSeconds(0, 0);
	return {
		from: new Date(to.getTime() - days * 86400000).toISOString(),
		to: to.toISOString(),
	};
}

export async function loadUsage(
	config: AppConfig,
	session: Session,
	member: Membership,
	teamId: string,
	period: UsagePeriod,
	cursor: string | null,
	signal: AbortSignal,
	keyId = "",
) {
	if (!member.enabled || member.role === "member")
		throw new GatewayError("permission_denied", 403);
	const searchParams = new URLSearchParams({
		from: period.from,
		to: period.to,
		limit: "50",
	});
	if (teamId) searchParams.set("teamId", teamId);
	if (cursor) searchParams.set("cursor", cursor);
	if (keyId) searchParams.set("keyId", keyId);
	const page = z
		.object({ items: z.array(usageSchema), nextCursor: z.string().nullable() })
		.parse(
			await adminApi(config, session, signal)
				.get(`admin/organizations/${member.orgId}/usage/requests`, {
					searchParams,
				})
				.json<unknown>(),
		);
	if (
		page.items.some(
			(item) =>
				item.orgId !== member.orgId ||
				(teamId && item.teamId !== teamId) ||
				(keyId && item.keyId !== keyId),
		)
	)
		throw new GatewayError("invalid_scope");
	if (cursor && page.nextCursor === cursor)
		throw new GatewayError("invalid_cursor");
	return page;
}

export function kstTime(value: string): string {
	return new Date(value).toLocaleString("ko-KR", {
		timeZone: "Asia/Seoul",
		hour12: false,
	});
}
