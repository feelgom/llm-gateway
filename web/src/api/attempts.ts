import { z } from "zod";
import type { Session } from "../auth/session";
import type { Membership } from "./client";
import type { AppConfig } from "./config";
import { adminApi, GatewayError } from "./playground";

const integer = z.number().int().safe().nonnegative();
const attemptSchema = z.object({
	orgId: z.string(),
	attemptId: z.string(),
	revision: integer.positive(),
	status: z.enum(["reserved", "dispatched", "unknown", "settled"]),
	model: z.string(),
	reservedCost: integer,
	knownCost: integer.nullable(),
});
export type UnresolvedAttempt = z.infer<typeof attemptSchema>;
function requireOwner(actor: Membership) {
	if (!actor.enabled || actor.role !== "owner")
		throw new GatewayError("permission_denied", 403);
}
export async function loadUnresolvedAttempts(
	config: AppConfig,
	session: Session,
	actor: Membership,
	signal: AbortSignal,
) {
	requireOwner(actor);
	const items: UnresolvedAttempt[] = [];
	const seen = new Set<string>();
	let cursor: string | null = null;
	do {
		const page = z
			.object({
				items: z.array(attemptSchema),
				nextCursor: z.string().nullable(),
			})
			.parse(
				await adminApi(config, session, signal)
					.get(`admin/organizations/${actor.orgId}/attempts/unresolved`, {
						searchParams: cursor ? { cursor } : {},
					})
					.json(),
			);
		if (
			page.items.some(
				(item) => item.orgId !== actor.orgId || item.status === "settled",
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
export async function resolveAttempt(
	config: AppConfig,
	session: Session,
	actor: Membership,
	attempt: UnresolvedAttempt,
	fields: { knownCost: number; reason: string; evidenceReference: string },
	signal: AbortSignal,
) {
	requireOwner(actor);
	if (attempt.orgId !== actor.orgId || attempt.status !== "unknown")
		throw new GatewayError("invalid_scope");
	const body = z
		.object({
			knownCost: integer,
			reason: z.string().trim().min(1).max(256),
			evidenceReference: z.string().trim().min(1).max(256),
		})
		.parse(fields);
	const result = attemptSchema.parse(
		await adminApi(config, session, signal)
			.post(
				`admin/organizations/${actor.orgId}/attempts/${encodeURIComponent(attempt.attemptId)}/resolve`,
				{ json: { ...body, expectedRevision: attempt.revision } },
			)
			.json(),
	);
	if (
		result.orgId !== actor.orgId ||
		result.attemptId !== attempt.attemptId ||
		result.status !== "settled"
	)
		throw new GatewayError("invalid_scope");
	return result;
}
