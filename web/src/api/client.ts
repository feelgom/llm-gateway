import ky, { HTTPError, TimeoutError } from "ky";
import { z } from "zod";
import { type Session, SessionError } from "../auth/session";
import type { AppConfig } from "./config";

const id = z.string().regex(/^[A-Za-z0-9_-]{1,128}$/);
const version = z.number().int().positive().max(Number.MAX_SAFE_INTEGER);
const teamMembership = z.object({
	teamId: id,
	isAdmin: z.boolean(),
	enabled: z.boolean(),
	version,
});
export const membership = z.object({
	orgId: id,
	userSub: id,
	email: z.string().nullable().optional(),
	name: z.string().nullable().optional(),
	role: z.enum(["owner", "admin", "member"]),
	enabled: z.boolean(),
	teamMemberships: z.array(teamMembership),
	version,
});
const meSchema = z.object({
	userSub: id,
	memberships: z.array(membership),
	name: z.string().nullable().default(null),
	email: z.string().nullable().default(null),
});
export const organization = z.object({
	orgId: id,
	name: z.string().min(1).max(256),
	enabled: z.boolean(),
	version,
});
export const team = organization
	.omit({ orgId: true })
	.extend({ orgId: id, teamId: id });
const organizationsSchema = z.object({
	items: z.array(organization),
	nextCursor: z.string().nullable(),
});
const teamsSchema = z.object({
	items: z.array(team),
	nextCursor: z.string().nullable(),
});
export type Organization = z.infer<typeof organization>;
export type Team = z.infer<typeof team>;
export type Membership = z.infer<typeof membership>;
export type Context = {
	readonly profile: {
		readonly name: string | null;
		readonly email: string | null;
	};
	readonly organizations: readonly Organization[];
	readonly organization: Organization | null;
	readonly membership: Membership | null;
	readonly teams: readonly Team[];
};

export class ApiError extends Error {
	constructor(readonly status: number) {
		super(`API ${status}`);
		this.name = "ApiError";
	}
}

export function failureMessage(error: unknown): string {
	if (
		error instanceof SessionError ||
		(error instanceof HTTPError && error.response.status === 401)
	)
		return "로그인 시간이 만료되었습니다. 다시 로그인해 주세요.";
	if (
		(error instanceof HTTPError && error.response.status === 403) ||
		(error instanceof ApiError && error.status === 403)
	)
		return "이 조직에 접근할 권한이 없습니다. 관리자에게 문의해 주세요.";
	if (
		error instanceof HTTPError ||
		error instanceof ApiError ||
		error instanceof TimeoutError ||
		error instanceof TypeError ||
		error instanceof z.ZodError
	)
		return "정보를 불러오지 못했습니다. 잠시 후 다시 시도해 주세요.";
	return "요청을 처리하지 못했습니다. 다시 시도해 주세요.";
}

export async function loadContext(
	config: AppConfig,
	session: Session,
	signal: AbortSignal,
	selectedOrg?: string,
): Promise<Context> {
	if (session.expiresAt <= Date.now()) throw new SessionError("expired");
	const api = ky.create({
		prefixUrl: config.apiBaseUrl,
		headers: { Authorization: `Bearer ${session.accessToken}` },
		retry: 0,
		timeout: 10_000,
		signal,
		credentials: "omit",
	});
	const me = meSchema.parse(await api.get("admin/me").json<unknown>());
	const profile = { name: me.name, email: me.email };
	const organizations: Organization[] = [];
	let cursor: string | null = null;
	const seen = new Set<string>();
	do {
		const page = organizationsSchema.parse(
			await api
				.get("admin/organizations", { searchParams: cursor ? { cursor } : {} })
				.json<unknown>(),
		);
		organizations.push(
			...page.items.filter(
				(org) =>
					org.enabled &&
					me.memberships.some(
						(m) =>
							m.orgId === org.orgId && m.enabled && m.userSub === me.userSub,
					),
			),
		);
		cursor = page.nextCursor;
		if (cursor && seen.has(cursor)) throw new ApiError(502);
		if (cursor) seen.add(cursor);
	} while (cursor);
	const org = selectedOrg
		? organizations.find((item) => item.orgId === selectedOrg)
		: organizations[0];
	if (selectedOrg && !org) throw new ApiError(403);
	if (!org)
		return {
			profile,
			organizations,
			organization: null,
			membership: null,
			teams: [],
		};
	const member = me.memberships.find(
		(item) =>
			item.orgId === org.orgId && item.enabled && item.userSub === me.userSub,
	);
	if (!member) throw new ApiError(403);
	const teams: Team[] = [];
	cursor = null;
	seen.clear();
	do {
		const page = teamsSchema.parse(
			await api
				.get(`admin/organizations/${org.orgId}/teams`, {
					searchParams: cursor ? { cursor } : {},
				})
				.json<unknown>(),
		);
		if (page.items.some((item) => item.orgId !== org.orgId))
			throw new ApiError(502);
		teams.push(
			...page.items.filter(
				(item) =>
					item.enabled &&
					(member.role !== "member" ||
						member.teamMemberships.some(
							(m) => m.teamId === item.teamId && m.enabled,
						)),
			),
		);
		cursor = page.nextCursor;
		if (cursor && seen.has(cursor)) throw new ApiError(502);
		if (cursor) seen.add(cursor);
	} while (cursor);
	return {
		profile,
		organizations,
		organization: org,
		membership: member,
		teams,
	};
}
