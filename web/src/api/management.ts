import { z } from "zod";
import type { Session } from "../auth/session";
import { membership, organization, team } from "./client";
import type { AppConfig } from "./config";
import { adminApi, GatewayError, gatewayMessage } from "./playground";

export function managementMessage(error: unknown) {
	if (error instanceof GatewayError && error.code === "last_owner")
		return "마지막 소유자는 해제할 수 없습니다. 다른 구성원을 소유자로 지정한 뒤 다시 시도해 주세요.";
	return gatewayMessage(error);
}

export function managementApi(
	config: AppConfig,
	session: Session,
	orgId: string,
	signal: AbortSignal,
) {
	const api = adminApi(config, session, signal);
	const root = `admin/organizations/${orgId}`;
	async function list<T extends { orgId: string }>(
		path: string,
		schema: z.ZodType<T>,
	) {
		const items: T[] = [];
		const seen = new Set<string>();
		let cursor: string | null = null;
		do {
			const page = z
				.object({ items: z.array(schema), nextCursor: z.string().nullable() })
				.parse(
					await api
						.get(path, { searchParams: cursor ? { cursor } : {} })
						.json(),
				);
			if (page.items.some((item) => item.orgId !== orgId))
				throw new GatewayError("invalid_scope");
			items.push(...page.items);
			cursor = page.nextCursor;
			if (cursor && seen.has(cursor)) throw new GatewayError("invalid_cursor");
			if (cursor) seen.add(cursor);
		} while (cursor);
		return items;
	}
	async function write<T extends { orgId: string }>(
		path: string,
		schema: z.ZodType<T>,
		body: unknown,
		create = false,
	) {
		const result = schema.parse(
			await api(path, { method: create ? "POST" : "PATCH", json: body }).json(),
		);
		if (result.orgId !== orgId) throw new GatewayError("invalid_scope");
		return result;
	}
	return {
		organization: async () => {
			const result = organization.parse(await api.get(root).json());
			if (result.orgId !== orgId) throw new GatewayError("invalid_scope");
			return result;
		},
		teams: () => list(`${root}/teams`, team),
		members: () => list(`${root}/members`, membership),
		createOrganization: async (name: string) =>
			organization.parse(
				await api.post("admin/organizations", { json: { name } }).json(),
			),
		saveOrganization: (body: {
			expectedVersion: number;
			name?: string;
			enabled?: boolean;
		}) => write(root, organization, body),
		saveTeam: async (
			teamId: string | null,
			body: { name?: string; enabled?: boolean; expectedVersion?: number },
		) => {
			const result = await write(
				`${root}/teams${teamId ? `/${teamId}` : ""}`,
				team,
				body,
				!teamId,
			);
			if (teamId && result.teamId !== teamId)
				throw new GatewayError("invalid_scope");
			return result;
		},
		saveMember: async (userSub: string, body: MemberFields, create = false) => {
			const result = await write(
				`${root}/members${create ? "" : `/${userSub}`}`,
				membership,
				create ? { ...body, userSub } : body,
				create,
			);
			if (result.userSub !== userSub) throw new GatewayError("invalid_scope");
			return result;
		},
	};
}
export type MemberFields = {
	role?: "owner" | "admin" | "member";
	enabled?: boolean;
	expectedVersion?: number;
	teamMemberships?: {
		teamId: string;
		isAdmin: boolean;
		enabled?: boolean;
		expectedVersion?: number;
	}[];
};
