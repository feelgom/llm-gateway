import { z } from "zod";
import type { Session } from "../auth/session";
import type { Membership } from "./client";
import type { AppConfig } from "./config";
import { adminApi, GatewayError } from "./playground";
import { integer, type UsagePeriod } from "./usage";

const values = z.object({
	version: integer.positive().optional(),
	knownCost: integer.nullable().optional(),
	reservedCost: integer.optional(),
});
const auditSchema = z.object({
	eventId: z.string(),
	orgId: z.string(),
	actorUserSub: z.string(),
	action: z.string(),
	targetId: z.string(),
	createdAt: z.iso.datetime({ offset: true }),
	before: values.nullable(),
	after: values.nullable(),
	reason: z.string().nullable(),
	evidenceReference: z.string().nullable(),
});
export async function loadAudit(
	config: AppConfig,
	session: Session,
	member: Membership,
	period: UsagePeriod,
	cursor: string | null,
	signal: AbortSignal,
) {
	if (!member.enabled || member.role === "member")
		throw new GatewayError("permission_denied", 403);
	const searchParams = new URLSearchParams({ ...period, limit: "50" });
	if (cursor) searchParams.set("cursor", cursor);
	const page = z
		.object({ items: z.array(auditSchema), nextCursor: z.string().nullable() })
		.parse(
			await adminApi(config, session, signal)
				.get(`admin/organizations/${member.orgId}/audit`, { searchParams })
				.json<unknown>(),
		);
	if (page.items.some((item) => item.orgId !== member.orgId))
		throw new GatewayError("invalid_scope");
	if (cursor && page.nextCursor === cursor)
		throw new GatewayError("invalid_cursor");
	return page;
}
