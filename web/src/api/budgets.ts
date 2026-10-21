import type { Session } from "../auth/session";
import type { Membership } from "./client";
import type { AppConfig } from "./config";
import {
	GatewayError,
	loadPolicies,
	loadPolicyBalance,
	type Policy,
} from "./playground";

export async function reloadBudget(
	config: AppConfig,
	session: Session,
	member: Membership,
	previous: Policy,
	signal: AbortSignal,
) {
	const policy = (await loadPolicies(config, session, member, signal)).find(
		(item) =>
			item.scope === previous.scope && item.subjectId === previous.subjectId,
	);
	if (!policy) throw new GatewayError("policy_missing");
	const balance = await loadPolicyBalance(
		config,
		session,
		member,
		policy,
		signal,
	);
	return { policy, balance };
}
