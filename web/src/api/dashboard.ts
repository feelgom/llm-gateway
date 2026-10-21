import { z } from "zod";
import type { Session } from "../auth/session";
import type { Membership } from "./client";
import type { AppConfig } from "./config";
import {
	adminApi,
	balanceSchema,
	GatewayError,
	loadAliases,
	loadKeys,
	loadMembers,
} from "./playground";
import { integer, tokensSchema, type UsagePeriod } from "./usage";

export async function loadDashboard(
	config: AppConfig,
	session: Session,
	member: Membership,
	teamId: string,
	signal: AbortSignal,
) {
	if (!member.enabled) throw new GatewayError("permission_denied", 403);
	const [keys, aliases, members, balance] = await Promise.all([
		loadKeys(config, session, member, signal),
		loadAliases(config, session, member.orgId, signal),
		member.role === "member"
			? null
			: loadMembers(config, session, member, signal),
		member.role === "owner"
			? adminApi(config, session, signal)
					.get(`admin/organizations/${member.orgId}/balance`)
					.json<unknown>()
					.then((value) => balanceSchema.parse(value))
			: null,
	]);
	return {
		keyCount: keys.filter(
			(key) =>
				(!teamId || key.teamId === teamId) &&
				(member.role !== "member" || key.ownerUserSub === member.userSub),
		).length,
		modelCount: aliases.length,
		memberCount:
			members?.filter(
				(item) =>
					!teamId ||
					item.teamMemberships.some(
						(team) => team.teamId === teamId && team.enabled,
					),
			).length ?? null,
		balance,
	};
}

export async function loadUsageSummary(
	config: AppConfig,
	session: Session,
	member: Membership,
	teamId: string,
	period: UsagePeriod,
	signal: AbortSignal,
	keyId = "",
) {
	if (!member.enabled || member.role === "member")
		throw new GatewayError("permission_denied", 403);
	const searchParams = new URLSearchParams(period);
	if (teamId) searchParams.set("teamId", teamId);
	if (keyId) searchParams.set("keyId", keyId);
	const summary = summarySchema.parse(
		await adminApi(config, session, signal)
			.get(`admin/organizations/${member.orgId}/usage`, { searchParams })
			.json<unknown>(),
	);
	if (
		summary.orgId !== member.orgId ||
		summary.teamId !== (teamId || null) ||
		summary.keyId !== (keyId || null) ||
		Date.parse(summary.from) !== Date.parse(period.from) ||
		Date.parse(summary.to) !== Date.parse(period.to)
	)
		throw new GatewayError("invalid_scope");
	return summary;
}

const metricsSchema = z.object({
	requestCount: integer,
	unknownCount: integer,
	knownCostMicrodollars: integer.nullable(),
	errorCount: integer,
	errorRate: z.number().min(0).max(1).nullable(),
	tokens: tokensSchema,
	unknownTokens: tokensSchema,
	latencySampleCount: integer,
	latencyP50Ms: z.number().nonnegative().nullable(),
	latencyP95Ms: z.number().nonnegative().nullable(),
	asOf: z.iso.datetime({ offset: true }).nullable(),
});
export const summarySchema = metricsSchema.extend({
	orgId: z.string(),
	from: z.iso.datetime({ offset: true }),
	to: z.iso.datetime({ offset: true }),
	teamId: z.string().nullable(),
	keyId: z.string().nullable(),
	queriedAt: z.iso.datetime({ offset: true }),
	daily: z.array(metricsSchema.extend({ date: z.iso.date() })),
});
export type UsageSummary = z.infer<typeof summarySchema>;
