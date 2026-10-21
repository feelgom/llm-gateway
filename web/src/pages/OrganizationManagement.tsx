import { useEffect, useRef, useState } from "react";
import type { Membership, Organization, Team } from "../api/client";
import type { AppConfig } from "../api/config";
import {
	type MemberFields,
	managementApi,
	managementMessage,
} from "../api/management";
import { GatewayError } from "../api/playground";
import { type Session, SessionError } from "../auth/session";
import { roleLabels } from "../components/Header";

type Props = {
	readonly config: AppConfig;
	readonly session: Session;
	readonly member: Membership;
	readonly onReload: (orgId?: string) => Promise<void>;
	readonly onSessionExpired: () => void;
};
export function OrganizationManagement(props: Props) {
	const { config, session, member, onReload, onSessionExpired } = props;
	const [data, setData] = useState<{
		organization: Organization;
		teams: Team[];
		members: Membership[];
	} | null>(null);
	const [error, setError] = useState("");
	const [busy, setBusy] = useState(true);
	const controller = useRef<AbortController | null>(null);
	const owner = member.role === "owner";
	const manager = member.role !== "member";
	const allowedTeams = new Set(
		member.teamMemberships
			.filter((t) => t.enabled && t.isAdmin)
			.map((t) => t.teamId),
	);
	const permitted = member.enabled && (manager || allowedTeams.size > 0);
	function fail(failure: unknown) {
		if (
			failure instanceof SessionError ||
			(failure instanceof GatewayError && failure.status === 401)
		)
			onSessionExpired();
		else setError(managementMessage(failure));
	}
	useEffect(() => {
		const abort = new AbortController();
		controller.current = abort;
		setData(null);
		setError("");
		setBusy(true);
		if (!permitted) {
			setBusy(false);
			return () => abort.abort();
		}
		const api = managementApi(config, session, member.orgId, abort.signal);
		void Promise.all([api.organization(), api.teams(), api.members()])
			.then(([organization, teams, members]) => {
				if (!abort.signal.aborted) setData({ organization, teams, members });
			})
			.catch((failure) => {
				if (abort.signal.aborted) return;
				if (
					failure instanceof SessionError ||
					(failure instanceof GatewayError && failure.status === 401)
				)
					onSessionExpired();
				else setError(managementMessage(failure));
			})
			.finally(() => {
				if (!abort.signal.aborted) setBusy(false);
			});
		return () => abort.abort();
	}, [config, session, member, permitted, onSessionExpired]);
	async function mutate(
		action: (api: ReturnType<typeof managementApi>) => Promise<unknown>,
		nextOrg: string | undefined = member.orgId,
	) {
		const abort = controller.current;
		if (!abort || abort.signal.aborted || busy) return;
		setBusy(true);
		setError("");
		try {
			await action(managementApi(config, session, member.orgId, abort.signal));
			if (!abort.signal.aborted) await onReload(nextOrg);
		} catch (failure) {
			if (!abort.signal.aborted) fail(failure);
		} finally {
			if (!abort.signal.aborted) setBusy(false);
		}
	}
	if (!permitted) return <p role="alert">조직·팀 관리 권한이 없습니다.</p>;
	return (
		<div className="page-stack">
			{error && (
				<div className="panel" role="alert">
					<p>{error}</p>
					<button type="button" onClick={() => void onReload(member.orgId)}>
						최신 권한·정보 새로고침
					</button>
					<p>새로고침 후 변경 내용을 확인하고 직접 다시 저장해 주세요.</p>
				</div>
			)}
			{busy && <p role="status">관리 정보를 처리하고 있습니다.</p>}
			{data && (
				<fieldset
					disabled={busy || Boolean(error)}
					className="management-fields"
				>
					{owner && (
						<section className="panel">
							<h2>조직 설정</h2>
							<NamedForm
								label="조직 이름"
								initial={data.organization.name}
								submit="조직 이름 저장"
								onSave={(name) =>
									void mutate((api) =>
										api.saveOrganization({
											name,
											expectedVersion: data.organization.version,
										}),
									)
								}
							/>
							<button
								type="button"
								onClick={() => {
									if (
										window.confirm(
											"조직을 비활성화하면 모든 구성원의 접근이 중단됩니다. 계속할까요?",
										)
									)
										void mutate(
											(api) =>
												api.saveOrganization({
													enabled: false,
													expectedVersion: data.organization.version,
												}),
											"",
										);
								}}
							>
								조직 비활성화
							</button>
							<h3>새 조직</h3>
							<NamedForm
								label="새 조직 이름"
								submit="조직 생성"
								onSave={(name) =>
									void mutate(async (api) => {
										await api.createOrganization(name);
									})
								}
							/>
						</section>
					)}
					<section className="panel">
						<h2>팀 관리</h2>
						<p className="muted">
							비활성 팀을 포함합니다. 비활성 팀은 새 소속으로 지정할 수
							없습니다.
						</p>
						{manager && (
							<NamedForm
								label="새 팀 이름"
								submit="팀 생성"
								onSave={(name) =>
									void mutate((api) => api.saveTeam(null, { name }))
								}
							/>
						)}
						{data.teams.length === 0 && <p>등록된 팀이 없습니다.</p>}
						{data.teams.map((team) => (
							<div key={team.teamId} className="panel">
								<h3>
									{team.name} · {team.enabled ? "활성" : "비활성"}
								</h3>
								{team.enabled && (manager || allowedTeams.has(team.teamId)) && (
									<>
										<NamedForm
											label={`${team.name} 이름`}
											initial={team.name}
											submit="팀 이름 저장"
											onSave={(name) =>
												void mutate((api) =>
													api.saveTeam(team.teamId, {
														name,
														expectedVersion: team.version,
													}),
												)
											}
										/>
										<button
											type="button"
											onClick={() => {
												if (window.confirm(`${team.name} 팀을 비활성화할까요?`))
													void mutate((api) =>
														api.saveTeam(team.teamId, {
															enabled: false,
															expectedVersion: team.version,
														}),
													);
											}}
										>
											팀 비활성화
										</button>
									</>
								)}
							</div>
						))}
					</section>
					<section className="panel">
						<h2>구성원 소속·역할</h2>
						<p className="muted">
							이미 존재하는 Cognito 계정의 sub를 배정합니다. 계정 생성이나 초대
							메일은 전송하지 않습니다.
						</p>
						<MemberForm
							key="new"
							actor={member}
							teams={data.teams}
							onSave={(sub, fields) =>
								void mutate((api) => api.saveMember(sub, fields, true))
							}
						/>
						{data.members.map((target) => (
							<div
								className="panel"
								key={`${target.userSub}:${target.version}`}
							>
								<h3>
									{target.name || target.email || target.userSub} ·{" "}
									{target.enabled ? "활성" : "비활성"}
								</h3>
								{owner || target.role !== "owner" ? (
									<MemberForm
										actor={member}
										target={target}
										teams={data.teams}
										onSave={(sub, fields) =>
											void mutate(
												(api) => api.saveMember(sub, fields),
												sub === member.userSub && fields.enabled === false
													? ""
													: member.orgId,
											)
										}
									/>
								) : (
									<p>소유자는 조직 소유자만 변경할 수 있습니다.</p>
								)}
							</div>
						))}
					</section>
				</fieldset>
			)}
		</div>
	);
}
function NamedForm({
	label,
	initial = "",
	submit,
	onSave,
}: {
	readonly label: string;
	readonly initial?: string;
	readonly submit: string;
	readonly onSave: (name: string) => void;
}) {
	return (
		<form
			onSubmit={(event) => {
				event.preventDefault();
				const name = String(
					new FormData(event.currentTarget).get("name") ?? "",
				).trim();
				if (name) onSave(name);
			}}
		>
			<label>
				{label}
				<input
					name="name"
					defaultValue={initial}
					required
					maxLength={256}
					pattern={".*\\S.*"}
				/>
			</label>
			<button type="submit">{submit}</button>
		</form>
	);
}
function MemberForm({
	actor,
	target,
	teams,
	onSave,
}: {
	readonly actor: Membership;
	readonly target?: Membership;
	readonly teams: Team[];
	readonly onSave: (sub: string, fields: MemberFields) => void;
}) {
	const owner = actor.role === "owner";
	const manager = actor.role !== "member";
	const allowed = teams.filter(
		(t) =>
			manager ||
			actor.teamMemberships.some(
				(m) => m.teamId === t.teamId && m.enabled && m.isAdmin,
			),
	);
	return (
		<form
			aria-label={target ? `${target.userSub} 소속 수정` : "기존 계정 배정"}
			onSubmit={(event) => {
				event.preventDefault();
				const form = new FormData(event.currentTarget);
				const sub = target?.userSub ?? String(form.get("sub"));
				const selected = allowed.filter(
					(t) => form.get(`team-${t.teamId}`) === "on",
				);
				if (!target && !manager && selected.length === 0) return;
				const memberships = target
					? [
							...target.teamMemberships
								.filter((t) => !allowed.some((a) => a.teamId === t.teamId))
								.map((t) => ({
									teamId: t.teamId,
									enabled: t.enabled,
									isAdmin: t.isAdmin,
									expectedVersion: t.version,
								})),
							...allowed
								.filter(
									(t) =>
										selected.includes(t) ||
										target.teamMemberships.some((m) => m.teamId === t.teamId),
								)
								.map((t) => ({
									teamId: t.teamId,
									enabled: selected.includes(t),
									isAdmin: form.get(`admin-${t.teamId}`) === "on",
									expectedVersion:
										target.teamMemberships.find((m) => m.teamId === t.teamId)
											?.version ?? 1,
								})),
						]
					: selected.map((t) => ({
							teamId: t.teamId,
							isAdmin: form.get(`admin-${t.teamId}`) === "on",
						}));
				const role = form.get("role");
				onSave(sub, {
					teamMemberships: memberships,
					...(target
						? {
								expectedVersion: target.version,
								...(manager ? { enabled: form.get("enabled") === "on" } : {}),
							}
						: {}),
					...(owner &&
					(role === "owner" || role === "admin" || role === "member")
						? { role }
						: !target
							? { role: "member" }
							: {}),
				});
			}}
		>
			{!target && (
				<label>
					Cognito sub
					<input
						name="sub"
						required
						pattern="[A-Za-z0-9_-]{1,128}"
						maxLength={128}
					/>
				</label>
			)}
			{owner ? (
				<label>
					조직 역할
					<select name="role" defaultValue={target?.role ?? "member"}>
						{Object.entries(roleLabels).map(([role, label]) => (
							<option key={role} value={role}>
								{label}
							</option>
						))}
					</select>
				</label>
			) : (
				<p>조직 역할: {roleLabels[target?.role ?? "member"]}</p>
			)}
			{target && manager && (
				<label>
					<input
						type="checkbox"
						name="enabled"
						defaultChecked={target.enabled}
					/>
					조직 소속 활성
				</label>
			)}
			{allowed.map((t) => {
				const current = target?.teamMemberships.find(
					(m) => m.teamId === t.teamId,
				);
				return (
					<div key={t.teamId}>
						<label>
							<input
								type="checkbox"
								name={`team-${t.teamId}`}
								defaultChecked={t.enabled && current?.enabled}
								disabled={!t.enabled}
							/>
							{t.name}
							{!t.enabled && " (비활성)"}
						</label>
						<label>
							<input
								type="checkbox"
								name={`admin-${t.teamId}`}
								defaultChecked={current?.isAdmin}
								disabled={!t.enabled}
							/>
							{t.name} 팀 관리자
						</label>
					</div>
				);
			})}
			{!manager && !target && <p>관리하는 팀을 하나 이상 선택하세요.</p>}
			<button type="submit">
				{target ? "소속·역할 저장" : "기존 계정 배정"}
			</button>
		</form>
	);
}
