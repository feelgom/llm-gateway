import { useEffect, useState } from "react";
import { loadAudit } from "../api/audit";
import type { Membership } from "../api/client";
import type { AppConfig } from "../api/config";
import { GatewayError, gatewayMessage } from "../api/playground";
import { kstTime, type UsagePeriod } from "../api/usage";
import { type Session, SessionError } from "../auth/session";
import { StatusPanel } from "../components/StatusPanel";

type Props = {
	readonly config: AppConfig;
	readonly session: Session;
	readonly member: Membership;
	readonly period: UsagePeriod;
	readonly onSessionExpired: () => void;
};
export function Audit(props: Props) {
	const [cursor, setCursor] = useState<string | null>(null);
	const [revision, setRevision] = useState(0);
	return (
		<AuditResults
			key={`${props.member.orgId}:${props.period.from}:${props.period.to}:${cursor}:${revision}`}
			{...props}
			cursor={cursor}
			next={setCursor}
			retry={() => setRevision((value) => value + 1)}
		/>
	);
}
function AuditResults({
	config,
	session,
	member,
	period,
	onSessionExpired,
	cursor,
	next,
	retry,
}: Props & {
	readonly cursor: string | null;
	readonly next: (cursor: string | null) => void;
	readonly retry: () => void;
}) {
	const [page, setPage] = useState<Awaited<
		ReturnType<typeof loadAudit>
	> | null>(null);
	const [error, setError] = useState("");
	useEffect(() => {
		const controller = new AbortController();
		void loadAudit(config, session, member, period, cursor, controller.signal)
			.then((value) => {
				if (!controller.signal.aborted) setPage(value);
			})
			.catch((failure: unknown) => {
				if (controller.signal.aborted) return;
				if (
					failure instanceof SessionError ||
					(failure instanceof GatewayError && failure.status === 401)
				)
					onSessionExpired();
				else setError(gatewayMessage(failure));
			});
		return () => controller.abort();
	}, [config, session, member, period, cursor, onSessionExpired]);
	if (error)
		return (
			<StatusPanel
				title="감사 기록을 불러오지 못했습니다"
				message={error}
				error
				retry={retry}
			/>
		);
	if (!page)
		return (
			<StatusPanel
				title="감사 기록 확인 중"
				message="조직 전체의 변경 기록을 불러오고 있습니다."
			/>
		);
	return (
		<section className="panel page-stack">
			<h2>조직 감사 기록</h2>
			<p className="muted">
				조직 전체 · 팀·키 필터는 적용하지 않습니다. 시각은 KST입니다. 변경 전후
				값은 버전·비용 메타데이터입니다.
			</p>
			{page.items.length === 0 ? (
				<p role="status">조회된 감사 기록이 없습니다.</p>
			) : (
				// biome-ignore lint/a11y/noNoninteractiveTabindex: Keyboard users must scroll the overflow table.
				<section className="table-wrap" tabIndex={0} aria-label="감사 기록 표">
					<table className="audit-table">
						<caption>최근순 · 최대 50건 · 비용 단위 microUSD</caption>
						<thead>
							<tr>
								{[
									"시각 (KST)",
									"작업 / 대상",
									"수행자",
									"변경 전 / 후",
									"사유 / 근거",
								].map((label) => (
									<th key={label} scope="col">
										{label}
									</th>
								))}
							</tr>
						</thead>
						<tbody>
							{page.items.map((item) => (
								<tr key={item.eventId}>
									<td>{kstTime(item.createdAt)}</td>
									<td>
										{auditActions[item.action] ?? item.action}
										<br />
										{item.targetId}
									</td>
									<td>{item.actorUserSub}</td>
									<td>
										<p>변경 전: {auditValues(item.before)}</p>
										<p>변경 후: {auditValues(item.after)}</p>
									</td>
									<td>
										{item.reason ?? "없음"}
										<br />
										{item.evidenceReference ?? "없음"}
									</td>
								</tr>
							))}
						</tbody>
					</table>
				</section>
			)}
			<div className="actions">
				{cursor && (
					<button type="button" onClick={() => next(null)}>
						첫 페이지
					</button>
				)}
				{page.nextCursor && (
					<button type="button" onClick={() => next(page.nextCursor)}>
						다음 페이지
					</button>
				)}
			</div>
		</section>
	);
}

function auditValues(
	value: Awaited<ReturnType<typeof loadAudit>>["items"][number]["before"],
): string {
	if (!value) return "없음";
	return (
		[
			value.version === undefined ? null : `버전 ${value.version}`,
			value.knownCost === undefined
				? null
				: `확정 비용 ${value.knownCost ?? "미확정"}`,
			value.reservedCost === undefined
				? null
				: `예약 비용 ${value.reservedCost}`,
		]
			.filter((item) => item !== null)
			.join(" · ") || "없음"
	);
}

const auditActions: Readonly<Record<string, string>> = {
	organization_created: "조직 생성",
	organization_updated: "조직 변경",
	organization_disabled: "조직 비활성화",
	team_created: "팀 생성",
	team_updated: "팀 변경",
	team_disabled: "팀 비활성화",
	membership_created: "구성원 추가",
	membership_updated: "구성원 변경",
	membership_disabled: "구성원 비활성화",
	key_created: "키 발급",
	key_updated: "키 변경",
	key_revoked: "키 폐기",
	model_created: "모델 등록",
	model_updated: "모델 변경",
	model_disabled: "모델 비활성화",
	policy_updated: "정책 변경",
	attempt_resolved: "미정산 시도 해결",
};
