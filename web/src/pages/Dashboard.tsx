import { useEffect, useState } from "react";
import type { Membership, Team } from "../api/client";
import type { AppConfig } from "../api/config";
import { loadDashboard } from "../api/dashboard";
import {
	GatewayError,
	gatewayMessage,
	microdollarsToDollars,
} from "../api/playground";
import { type Session, SessionError } from "../auth/session";
import { StatusPanel } from "../components/StatusPanel";
import { UsageAnalytics } from "../components/UsageSummary";

type Props = {
	readonly config: AppConfig;
	readonly session: Session;
	readonly member: Membership;
	readonly teams: readonly Team[];
	readonly teamId: string;
	readonly onSessionExpired: () => void;
};

export function Dashboard(props: Props) {
	const [revision, setRevision] = useState(0);
	return (
		<DashboardContent
			key={revision}
			{...props}
			retry={() => setRevision((value) => value + 1)}
		/>
	);
}

function DashboardContent({
	config,
	session,
	member,
	teams,
	teamId,
	retry,
	onSessionExpired,
}: Props & { readonly retry: () => void }) {
	const [data, setData] = useState<Awaited<
		ReturnType<typeof loadDashboard>
	> | null>(null);
	const [error, setError] = useState("");
	useEffect(() => {
		const controller = new AbortController();
		setData(null);
		setError("");
		void loadDashboard(config, session, member, teamId, controller.signal)
			.then((value) => {
				if (!controller.signal.aborted) setData(value);
			})
			.catch((failure) => {
				if (controller.signal.aborted) return;
				if (
					failure instanceof SessionError ||
					(failure instanceof GatewayError && failure.status === 401)
				)
					onSessionExpired();
				else setError(gatewayMessage(failure));
			});
		return () => controller.abort();
	}, [config, session, member, teamId, onSessionExpired]);
	if (error)
		return (
			<StatusPanel
				title="대시보드를 불러오지 못했습니다"
				message={error}
				error
				retry={retry}
			/>
		);
	if (!data)
		return (
			<StatusPanel
				title="대시보드 확인 중"
				message="예산과 자원 정보를 불러오고 있습니다."
			/>
		);
	const teamName = teams.find((team) => team.teamId === teamId)?.name ?? teamId;
	const scope = teamId ? "선택 팀" : "조직 전체";
	const keyScope =
		member.role === "member" ? (teamId ? "선택 팀의 내" : "내") : scope;
	return (
		<div className="page-stack">
			{data.balance && (
				<section
					className="panel dashboard-budget"
					aria-label="이번 UTC 월 조직 예산"
				>
					<h2>이번 UTC 월 조직 예산</h2>
					<p className="muted">
						{new Date().toISOString().slice(0, 7)} · 팀 선택과 관계없이 조직
						전체에 적용됩니다.
					</p>
					<dl className="balance budget-metrics">
						{(
							[
								["월 한도", data.balance.limit],
								["확정 사용액", data.balance.used],
								["미정산 예약", data.balance.reserved],
								["가용 금액", data.balance.available],
							] as const
						).map(([label, value]) => (
							<div key={label}>
								<dt>{label}</dt>
								<dd>
									{value === null
										? "제한 없음"
										: `USD ${microdollarsToDollars(value)}`}
								</dd>
							</div>
						))}
					</dl>
					<p className="muted">
						예약금은 확정 사용액과 다릅니다. 팀·계정·키의 한도도 별도로
						적용됩니다.
					</p>
				</section>
			)}
			{member.role !== "member" && (
				<UsageAnalytics
					config={config}
					session={session}
					member={member}
					teamId={teamId}
					onSessionExpired={onSessionExpired}
				/>
			)}
			<div className="metric-grid">
				<section className="panel metric-card">
					<h2>{keyScope} 발급 키</h2>
					<p className="metric-value">{data.keyCount}</p>
					<p className="muted">폐기·만료된 키 포함</p>
					{data.keyCount === 0 && <p>발급된 키가 없습니다.</p>}
				</section>
				{data.memberCount !== null && (
					<section className="panel metric-card">
						<h2>{scope} 구성원</h2>
						<p className="metric-value">{data.memberCount}</p>
						<p className="muted">
							비활성 계정 포함{teamId ? " · 활성 팀 소속 기준" : ""}
						</p>
						{data.memberCount === 0 && <p>구성원이 없습니다.</p>}
					</section>
				)}
				<section className="panel metric-card">
					<h2>접근 가능한 팀</h2>
					<p className="metric-value">{teams.length}</p>
					<p className="muted">현재 계정이 접근 가능한 활성 팀 전체</p>
					{teams.length === 0 && <p>접근 가능한 팀이 없습니다.</p>}
				</section>
				<section className="panel metric-card">
					<h2>조직의 활성 모델</h2>
					<p className="metric-value">{data.modelCount}</p>
					<p className="muted">
						조직에 등록된 모델 · 키별 허용 모델과 다릅니다.
					</p>
					{data.modelCount === 0 && <p>등록된 활성 모델이 없습니다.</p>}
				</section>
			</div>
			<section className="panel dashboard-context">
				<h2>조회 범위</h2>
				<dl>
					<dt>조직 식별자</dt>
					<dd>{member.orgId}</dd>
					<dt>선택 팀</dt>
					<dd>
						{teamId
							? teamName
							: member.role === "member"
								? "전체 소속 팀"
								: "조직 전체"}
					</dd>
					<dt>내 역할</dt>
					<dd>
						{
							{ owner: "소유자", admin: "관리자", member: "구성원" }[
								member.role
							]
						}
					</dd>
				</dl>
			</section>
		</div>
	);
}
